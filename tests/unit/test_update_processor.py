"""Public scheduling, bounded admission, delivery and cancellation regressions."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import FrozenInstanceError, dataclass
from typing import cast

import httpx2
import pytest

from examples.dialog_processor import DialogProcessor
from python_vk_bot import (
    Application,
    ApplicationHandlerStop,
    Bot,
    Callback,
    Context,
    Handler,
    ProcessingStats,
    TypeHandler,
    Update,
    UpdateDispatch,
)
from python_vk_bot.errors import LifecycleError

from .helpers import connection, event


class ImmediateProcessor:
    def __init__(self) -> None:
        self.events: list[UpdateDispatch] = []
        self.initialized = 0
        self.closed = 0

    async def initialize(self) -> None:
        self.initialized += 1

    async def shutdown(self) -> None:
        self.closed += 1

    async def process_update(
        self, event: UpdateDispatch, dispatch: Callable[[], Awaitable[bool]]
    ) -> bool:
        self.events.append(event)
        return await dispatch()


class WaitingProcessor(ImmediateProcessor):
    def __init__(self, release: asyncio.Event) -> None:
        super().__init__()
        self.release = release

    async def process_update(
        self, event: UpdateDispatch, dispatch: Callable[[], Awaitable[bool]]
    ) -> bool:
        self.events.append(event)
        await self.release.wait()
        return await dispatch()


async def wait_until(predicate: Callable[[], bool]) -> None:
    """Yield until an observable condition holds; enclosing contexts impose deadlines."""
    while not predicate():
        await asyncio.sleep(0)


async def outcome[T](operation: Awaitable[T]) -> T | BaseException:
    try:
        return await operation
    except BaseException as error:
        return error


@asynccontextmanager
async def running(
    application: Application, *release: asyncio.Event
) -> AsyncGenerator[asyncio.TaskGroup]:
    async with asyncio.timeout(3), application, asyncio.TaskGroup() as tasks:
        try:
            yield tasks
        finally:
            for gate in release:
                gate.set()


@dataclass(frozen=True)
class Work:
    name: str


@pytest.mark.parametrize("invalid", [0, -1, True, 1.5, float("inf"), float("nan")])
def test_total_capacity_requires_a_positive_finite_integer(bot: Bot, invalid: object) -> None:
    with pytest.raises(ValueError, match="positive finite integer"):
        Application(bot, 42, max_in_flight_updates=cast(int, invalid))


async def test_default_capacity_includes_active_and_preserves_serial_fifo(bot: Bot) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    seen: list[int] = []
    application = Application(bot, 42)

    async def handler(value: int, context: Context) -> None:
        seen.append(value)
        if value == 0:
            entered.set()
            await release.wait()

    application.add_handler(TypeHandler(int, handler))
    async with running(application, release):
        await application.update_queue.put(0)
        await entered.wait()
        for value in range(1, 256):
            application.update_queue.put_nowait(value)
        assert application.max_in_flight_updates == 256
        assert application.processing_stats == ProcessingStats(pending=255, active=1)
        assert application.update_queue.qsize() == 255
        assert application.update_queue.full()
        with pytest.raises(asyncio.QueueFull):
            application.update_queue.put_nowait(256)
        assert seen == [0]
    assert seen == list(range(256))
    assert application.processing_stats.in_flight == 0


async def test_peer_fifo_allows_another_peer_and_internal_scopes(bot: Bot) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    seen: list[str] = []
    application = Application(bot, 42, update_processor=DialogProcessor(2))

    async def record(name: str, context: Context) -> None:
        if name == "A1":
            entered.set()
            await release.wait()
            context.peer_data["first"] = name
        if name == "A2":
            assert context.peer_data["first"] == "A1"
        seen.append(name)

    async def vk(update: Update, context: Context) -> None:
        await record(update.event_id, context)

    async def internal(work: Work, context: Context) -> None:
        await record(work.name, context)

    application.add_handler(Handler(vk))
    application.add_handler(TypeHandler(Work, internal))
    async with running(application, release) as tasks:
        original = tasks.create_task(
            application.process_update(Update.from_dict(event("A1", peer_id=7)))
        )
        await entered.wait()
        await application.update_queue.put(Work("A2"), peer_id=7)
        assert await application.process_update(Work("B1"), peer_id=8)
        assert seen == ["B1"]
        assert not original.done()
        assert application.processing_stats == ProcessingStats(pending=1, active=1)
        release.set()
        assert await original
    assert seen == ["B1", "A1", "A2"]


async def test_ready_dialogs_are_round_robin_and_execution_limit_is_respected(bot: Bot) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    seen: list[str] = []
    application = Application(bot, 42, update_processor=DialogProcessor(1))

    async def handler(value: str, context: Context) -> None:
        seen.append(value)
        if value == "A1":
            entered.set()
            await release.wait()

    application.add_handler(TypeHandler(str, handler))
    async with running(application, release):
        await application.update_queue.put("A1", peer_id=1)
        await entered.wait()
        for label, peer in (("A2", 1), ("B1", 2), ("C1", 3)):
            await application.update_queue.put(label, peer_id=peer)
        await wait_until(lambda: application.update_queue.qsize() == 3)
        # Give all accepted SDK tasks a scheduling turn before releasing A1.
        await asyncio.sleep(0)
        assert application.processing_stats == ProcessingStats(pending=3, active=1)
        assert seen == ["A1"]
    assert seen == ["A1", "B1", "C1", "A2"]


async def test_pending_limit_survives_transfer_and_received_at_excludes_capacity_wait(
    bot: Bot,
) -> None:
    release = asyncio.Event()
    processor = WaitingProcessor(release)
    application = Application(bot, 42, update_processor=processor, update_queue_size=1)
    async with running(application, release) as tasks:
        first = tasks.create_task(
            outcome(application.process_update("first", user_id=7, peer_id=8))
        )
        await wait_until(lambda: len(processor.events) == 1)
        snapshot = application.processing_stats
        assert snapshot == ProcessingStats(pending=1, active=0)
        assert application.update_queue.full()
        with pytest.raises(asyncio.QueueFull):
            application.update_queue.put_nowait("full")
        second = tasks.create_task(application.update_queue.put("second"))
        await asyncio.sleep(0)
        assert not second.done()
        acceptance_boundary = asyncio.get_running_loop().time()
        first.cancel()
        assert isinstance(await first, asyncio.CancelledError)
        await second
        await wait_until(lambda: len(processor.events) == 2)
        assert processor.events[1].received_at >= acceptance_boundary
        description = processor.events[0]
        assert (
            description.event,
            description.group_id,
            description.user_id,
            description.peer_id,
        ) == ("first", 42, 7, 8)
        assert description.event_id is None
        assert snapshot.in_flight == 1
    assert processor.initialized == processor.closed == 1
    assert application.processing_stats.in_flight == 0


async def test_eager_processor_is_bounded_and_handler_submission_cannot_deadlock(bot: Bot) -> None:
    release = asyncio.Event()
    started: set[str] = set()
    completed: set[str] = set()
    checks_done = asyncio.Event()
    checks = 0
    processor = ImmediateProcessor()
    application = Application(bot, 42, update_processor=processor, max_in_flight_updates=2)

    async def handler(value: str, context: Context) -> None:
        nonlocal checks
        started.add(value)
        if value != "third":
            await release.wait()
            with pytest.raises(asyncio.QueueFull):
                await application.update_queue.put("recursive-producer")
            checks += 1
            if checks == 2:
                checks_done.set()
            await checks_done.wait()
        with pytest.raises(LifecycleError, match="Recursive"):
            await application.process_update("recursive")
        completed.add(value)

    application.add_handler(TypeHandler(str, handler))
    async with running(application, release, checks_done) as tasks:
        await application.update_queue.put("first")
        await application.update_queue.put("second")
        await wait_until(lambda: len(started) == 2)
        assert application.processing_stats == ProcessingStats(pending=0, active=2)
        assert len(processor.events) == 2
        third = tasks.create_task(application.update_queue.put("third"))
        await asyncio.sleep(0)
        assert not third.done()
        # Check overload while both original handlers remain active.
        with pytest.raises(asyncio.QueueFull):
            application.update_queue.put_nowait("overflow")
        # Both handlers must observe the full limit before either can finish.
        release.set()
        await third
    assert started == {"first", "second", "third"}
    assert completed == started


@pytest.mark.parametrize("failure", [False, True])
async def test_in_flight_duplicate_waits_for_outcome_and_failed_original_can_retry(
    bot: Bot, failure: bool
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    calls: list[str] = []
    errors: list[Exception | None] = []
    problem = ValueError("synthetic handler failure")
    processor = ImmediateProcessor()
    application = Application(bot, 42, update_processor=processor)

    async def handler(update: Update, context: Context) -> None:
        calls.append(update.event_id)
        if len(calls) == 1:
            entered.set()
            await release.wait()
            if failure:
                raise problem

    async def report(update: Update | None, context: Context) -> None:
        errors.append(context.error)

    application.add_handler(Handler(handler))
    application.add_error_handler(report)
    update = Update.from_dict(event())
    async with running(application, release) as tasks:
        original = tasks.create_task(outcome(application.process_update(update)))
        await entered.wait()
        duplicate = tasks.create_task(outcome(application.process_update(update)))
        await wait_until(lambda: application.processing_stats.in_flight == 2)
        assert not duplicate.done()
        release.set()
        if failure:
            assert await original is problem
            assert await duplicate is problem
            assert errors == [problem]
            assert await application.process_update(update)
            assert calls == [update.event_id, update.event_id]
        else:
            assert await original is True
            assert await duplicate is False
            assert not await application.process_update(update)
            assert calls == [update.event_id]
    assert application.processing_stats.in_flight == 0


async def test_cancelling_duplicate_does_not_cancel_original_or_other_dialog(bot: Bot) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    application = Application(bot, 42, update_processor=ImmediateProcessor())

    async def handler(update: Update, context: Context) -> None:
        if update.event_id == "original":
            entered.set()
            await release.wait()

    application.add_handler(Handler(handler))
    update = Update.from_dict(event("original"))
    async with running(application, release) as tasks:
        original = tasks.create_task(application.process_update(update))
        await entered.wait()
        duplicate = tasks.create_task(outcome(application.process_update(update)))
        await wait_until(lambda: application.processing_stats.in_flight == 2)
        duplicate.cancel()
        assert isinstance(await duplicate, asyncio.CancelledError)
        assert not original.done()
        assert await application.process_update(Update.from_dict(event("other", peer_id=8)))
        release.set()
        assert await original


async def test_repeated_cancellation_holds_capacity_until_dispatch_cleanup_finishes(
    bot: Bot,
) -> None:
    entered, cleanup, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    processed = asyncio.Event()
    application = Application(
        bot, 42, update_processor=ImmediateProcessor(), max_in_flight_updates=1
    )

    async def handler(value: str, context: Context) -> None:
        if value == "first":
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleanup.set()
                await release.wait()
        else:
            processed.set()

    application.add_handler(TypeHandler(str, handler))
    before = asyncio.all_tasks()
    async with running(application, release) as tasks:
        first = tasks.create_task(outcome(application.process_update("first")))
        await entered.wait()
        first.cancel()
        await cleanup.wait()
        first.cancel()
        await asyncio.sleep(0)
        assert not first.done()
        assert application.processing_stats == ProcessingStats(pending=0, active=1)
        second = tasks.create_task(application.update_queue.put("second"))
        await asyncio.sleep(0)
        assert not second.done()
        release.set()
        assert isinstance(await first, asyncio.CancelledError)
        await second
        await processed.wait()
    assert application.processing_stats.in_flight == 0
    assert asyncio.all_tasks() == before


async def test_cancelling_waiting_dialog_event_skips_dispatch_and_preserves_next(bot: Bot) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    seen: list[str] = []
    application = Application(bot, 42, update_processor=DialogProcessor(1))

    async def handler(value: str, context: Context) -> None:
        seen.append(value)
        if value == "first":
            entered.set()
            await release.wait()

    application.add_handler(TypeHandler(str, handler))
    async with running(application, release) as tasks:
        first = tasks.create_task(application.process_update("first", peer_id=7))
        await entered.wait()
        skipped = tasks.create_task(outcome(application.process_update("skip", peer_id=7)))
        await wait_until(lambda: application.processing_stats.pending == 1)
        await asyncio.sleep(0)
        skipped.cancel()
        assert isinstance(await skipped, asyncio.CancelledError)
        await application.update_queue.put("last", peer_id=7)
        release.set()
        assert await first
    assert seen == ["first", "last"]


async def test_contextvars_and_error_handlers_are_isolated_between_dialogs(bot: Bot) -> None:
    scope: ContextVar[str] = ContextVar("test_processor_scope", default="owner")
    entered, release = asyncio.Event(), asyncio.Event()
    observed: list[tuple[str, str]] = []
    expected = ValueError("synthetic")

    class ScopedProcessor(ImmediateProcessor):
        async def process_update(
            self, event: UpdateDispatch, dispatch: Callable[[], Awaitable[bool]]
        ) -> bool:
            token = scope.set(str(event.peer_id))
            try:
                return await dispatch()
            finally:
                scope.reset(token)

    application = Application(bot, 42, update_processor=ScopedProcessor())

    async def handler(value: str, context: Context) -> None:
        observed.append((value, scope.get()))
        if value == "first":
            entered.set()
            await release.wait()
            raise expected
        raise ApplicationHandlerStop

    async def broken_error_handler(update: Update | None, context: Context) -> None:
        observed.append(("error", scope.get()))
        assert context.error is expected
        raise RuntimeError("synthetic error callback failure")

    application.add_handler(TypeHandler(str, handler))
    application.add_error_handler(broken_error_handler)
    async with running(application, release) as tasks:
        first = tasks.create_task(outcome(application.process_update("first", peer_id=7)))
        await entered.wait()
        assert await application.process_update("second", peer_id=8)
        assert scope.get() == "owner"
        release.set()
        assert await first is expected
    assert observed == [("first", "7"), ("second", "8"), ("error", "7")]


async def test_custom_processor_callback_acknowledgement_waits_for_dispatch(bot: Bot) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    application = Application(bot, 42, update_processor=ImmediateProcessor())
    callback = Callback(application, secret="synthetic", confirmation_code="confirmation")  # noqa: S106

    async def handler(update: Update, context: Context) -> None:
        entered.set()
        await release.wait()

    application.add_handler(Handler(handler))
    async with running(application, release) as tasks:
        response = tasks.create_task(callback.handle({**event(), "secret": "synthetic"}))
        await entered.wait()
        assert not response.done()
        release.set()
        assert await response == "ok"


async def test_custom_polling_continues_before_previous_dispatch_finishes_and_after_error() -> None:
    entered, release, second_done, idle, cleaned = (asyncio.Event() for _ in range(5))
    polls = 0
    seen: list[str] = []
    errors: list[Exception | None] = []

    async def respond(request: httpx2.Request) -> httpx2.Response:
        nonlocal polls
        if request.url.path == "/method/groups.getLongPollServer":
            return httpx2.Response(200, json=connection())
        polls += 1
        if polls == 1:
            return httpx2.Response(200, json={"ts": "11", "updates": [event("first")]})
        if polls == 2:
            # Yield to the dispatcher before delivering the independent next event.
            await entered.wait()
            return httpx2.Response(
                200,
                json={"ts": "12", "updates": [event("bad", peer_id=8), event("second", peer_id=9)]},
            )
        idle.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()
        raise AssertionError("Polling must be cancelled")

    async def handler(update: Update, context: Context) -> None:
        seen.append(update.event_id)
        if update.event_id == "first":
            entered.set()
            await release.wait()
        elif update.event_id == "bad":
            raise ValueError("synthetic polling handler failure")
        else:
            second_done.set()

    async def report(update: Update | None, context: Context) -> None:
        errors.append(context.error)

    async with (
        asyncio.timeout(3),
        httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client,
    ):
        application = Application(
            Bot("synthetic", client=client), 42, update_processor=ImmediateProcessor()
        )
        application.add_handler(Handler(handler))
        application.add_error_handler(report)
        runner = asyncio.create_task(application.run_polling())
        try:
            await second_done.wait()
            await idle.wait()
            assert not release.is_set()
            assert seen == ["first", "bad", "second"]
            await wait_until(lambda: len(errors) == 1)
            assert application.processing_stats.in_flight <= 256
        finally:
            release.set()
            await application.stop()
            await runner
        assert cleaned.is_set()
        assert not client.is_closed


@pytest.mark.parametrize(
    ("snapshot", "field"),
    [(ProcessingStats(1, 2), "pending"), (UpdateDispatch("event", 42, 7, 8, None, 1.0), "peer_id")],
)
def test_public_descriptions_and_statistics_are_immutable(snapshot: object, field: str) -> None:
    with pytest.raises(FrozenInstanceError):
        setattr(snapshot, field, 0)


@pytest.mark.parametrize("fault", ["skip", "twice", "swallow", "raise"])
async def test_invalid_processor_never_acknowledges_failure_and_does_not_cache_success(
    bot: Bot, fault: str
) -> None:
    problem = ValueError("synthetic processor failure")
    seen: list[str] = []
    errors: list[Exception | None] = []

    class FaultyProcessor(ImmediateProcessor):
        def __init__(self) -> None:
            super().__init__()
            self.mode = fault
            self.saved: Callable[[], Awaitable[bool]] | None = None

        async def process_update(
            self, event: UpdateDispatch, dispatch: Callable[[], Awaitable[bool]]
        ) -> bool:
            self.saved = dispatch
            if self.mode == "skip":
                return True
            if self.mode == "raise":
                raise problem
            try:
                result = await dispatch()
            except ValueError:
                if self.mode == "swallow":
                    return True
                raise
            if self.mode == "twice":
                return await dispatch()
            return result

    processor = FaultyProcessor()
    application = Application(bot, 42, update_processor=processor)

    async def handler(update: Update, context: Context) -> None:
        seen.append(update.event_id)
        if processor.mode == "swallow":
            raise problem

    async def report(update: Update | None, context: Context) -> None:
        errors.append(context.error)

    application.add_handler(Handler(handler))
    application.add_error_handler(report)
    update = Update.from_dict(event())
    async with running(application):
        result = await outcome(application.process_update(update))
        if fault in {"skip", "twice"}:
            assert isinstance(result, LifecycleError)
        else:
            assert result is problem
        assert errors == [result]
        if fault == "skip":
            assert processor.saved is not None
            with pytest.raises(LifecycleError):
                await processor.saved()
            assert seen == []
        processor.mode = "valid"
        assert await application.process_update(update)
        assert not await application.process_update(update)
    assert len(seen) == (2 if fault in {"twice", "swallow"} else 1)


async def test_premature_processor_return_cancels_dispatch_and_awaits_cleanup(bot: Bot) -> None:
    entered, cleanup, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    errors: list[Exception | None] = []

    class PrematureProcessor(ImmediateProcessor):
        def __init__(self) -> None:
            super().__init__()
            self.worker: asyncio.Task[bool] | None = None

        async def process_update(
            self, event: UpdateDispatch, dispatch: Callable[[], Awaitable[bool]]
        ) -> bool:
            async def run() -> bool:
                return await dispatch()

            self.worker = asyncio.create_task(run())
            await entered.wait()
            return True

        async def shutdown(self) -> None:
            if self.worker is not None:
                await asyncio.gather(self.worker, return_exceptions=True)
            await super().shutdown()

    processor = PrematureProcessor()
    application = Application(bot, 42, update_processor=processor, max_in_flight_updates=1)

    async def handler(value: str, context: Context) -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup.set()
            await release.wait()

    async def report(update: Update | None, context: Context) -> None:
        errors.append(context.error)

    application.add_handler(TypeHandler(str, handler))
    application.add_error_handler(report)
    before = asyncio.all_tasks()
    async with running(application, release) as tasks:
        submitted = tasks.create_task(outcome(application.process_update("first")))
        await cleanup.wait()
        assert not submitted.done()
        assert application.processing_stats == ProcessingStats(0, 1)
        with pytest.raises(asyncio.QueueFull):
            application.update_queue.put_nowait("overflow")
        release.set()
        error = await submitted
        assert isinstance(error, LifecycleError)
        assert errors == [error]
    assert asyncio.all_tasks() == before


@pytest.mark.parametrize("phase", ["error_handler", "processor_cleanup"])
async def test_capacity_and_receipt_are_held_through_error_or_processor_cleanup(
    bot: Bot, phase: str
) -> None:
    cleaning, release = asyncio.Event(), asyncio.Event()
    problem = ValueError("synthetic")

    class CleanupProcessor(ImmediateProcessor):
        async def process_update(
            self, event: UpdateDispatch, dispatch: Callable[[], Awaitable[bool]]
        ) -> bool:
            result = await dispatch()
            if event.event == "first" and phase == "processor_cleanup":
                cleaning.set()
                await release.wait()
            return result

    application = Application(bot, 42, update_processor=CleanupProcessor(), max_in_flight_updates=1)

    async def handler(value: str, context: Context) -> None:
        if value == "first" and phase == "error_handler":
            raise problem

    async def report(update: Update | None, context: Context) -> None:
        cleaning.set()
        await release.wait()

    application.add_handler(TypeHandler(str, handler))
    application.add_error_handler(report)
    async with running(application, release) as tasks:
        first = tasks.create_task(outcome(application.process_update("first")))
        await cleaning.wait()
        second = tasks.create_task(application.process_update("second"))
        await asyncio.sleep(0)
        assert not first.done()
        assert not second.done()
        assert application.processing_stats == ProcessingStats(0, 1)
        release.set()
        assert await first is (problem if phase == "error_handler" else True)
        assert await second


async def test_managed_failure_uses_processor_and_preserves_origin_scope(bot: Bot) -> None:
    reported = asyncio.Event()
    processor = ImmediateProcessor()
    application = Application(bot, 42, update_processor=processor)
    problem = ValueError("synthetic background failure")
    callbacks: list[tuple[Update | None, object, object]] = []
    managed: asyncio.Task[None] | None = None
    calls: list[str] = []

    async def fail() -> None:
        raise problem

    async def handler(update: Update, context: Context) -> None:
        nonlocal managed
        calls.append(update.event_id)
        context.peer_data["marker"] = "same-peer"
        managed = application.create_task(fail(), update=update)
        raise ApplicationHandlerStop

    async def report(update: Update | None, context: Context) -> None:
        callbacks.append((update, context.event, context.peer_data.get("marker")))
        reported.set()
        raise ApplicationHandlerStop

    async def unreachable(update: Update | None, context: Context) -> None:
        pytest.fail("ApplicationHandlerStop must skip later error callbacks")

    application.add_handler(Handler(handler))
    application.add_error_handler(report)
    application.add_error_handler(unreachable)
    update = Update.from_dict(event())
    async with running(application):
        assert await application.process_update(update)
        await reported.wait()
        assert managed is not None
        assert await outcome(managed) is problem
        assert callbacks == [(update, update, "same-peer")]
        assert len(processor.events) == 2
        assert all(description.peer_id == update.peer_id for description in processor.events)
    assert calls == [update.event_id]


async def test_polling_admission_limits_accepted_tasks_and_closes_blocked_source(
    bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    from python_vk_bot import LongPoll

    release, closed = asyncio.Event(), asyncio.Event()
    acquired: list[int] = []
    seen: list[str] = []
    processor = ImmediateProcessor()

    async def listen(self: LongPoll) -> AsyncGenerator[Update]:
        try:
            for index in range(20):
                acquired.append(index)
                yield Update.from_dict(event(f"event-{index}"))
        finally:
            closed.set()

    monkeypatch.setattr(LongPoll, "listen", listen)
    application = Application(bot, 42, update_processor=processor, max_in_flight_updates=2)

    async def handler(update: Update, context: Context) -> None:
        seen.append(update.event_id)
        await release.wait()

    application.add_handler(Handler(handler))
    before = asyncio.all_tasks()
    async with asyncio.timeout(3):
        runner = asyncio.create_task(application.run_polling())
        try:
            await wait_until(lambda: len(acquired) == 3 and len(seen) == 2)
            assert application.processing_stats == ProcessingStats(0, 2)
            assert len(processor.events) == 2
            assert not closed.is_set()
        finally:
            release.set()
            await application.stop()
            await runner
    assert acquired == [0, 1, 2]
    assert seen == ["event-0", "event-1"]
    assert closed.is_set()
    assert asyncio.all_tasks() == before
