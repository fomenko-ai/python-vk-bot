"""Producer quiescence, repeatable lifecycle and complete cleanup on failure."""

import asyncio

import pytest

from python_vk_bot import Application, Bot, Context, TypeHandler
from python_vk_bot.errors import LifecycleError

from .test_update_processor import ImmediateProcessor, outcome, running, wait_until


async def test_restart_reuses_processor_and_shutdown_reinitializes_next_cycle(bot: Bot) -> None:
    calls: list[str] = []

    class Processor(ImmediateProcessor):
        async def initialize(self) -> None:
            await super().initialize()
            calls.append("processor_init")

        async def shutdown(self) -> None:
            assert application.processing_stats.in_flight == 0
            await super().shutdown()
            calls.append("processor_shutdown")

    async def pre_stop(application: Application) -> None:
        calls.append("pre_stop")

    async def post_stop(application: Application) -> None:
        calls.append("post_stop")

    async def post_shutdown(application: Application) -> None:
        calls.append("post_shutdown")

    processor = Processor()
    application = Application(
        bot,
        42,
        update_processor=processor,
        pre_stop=pre_stop,
        post_stop=post_stop,
        post_shutdown=post_shutdown,
    )
    async with asyncio.timeout(3), application:
        old_queue = application.update_queue
        assert await application.process_update("first")
        await application.stop()
        await application.stop()
        assert calls == ["processor_init", "pre_stop"]
        assert processor.closed == 0
        await application.start()
        assert application.update_queue is not old_queue
        with pytest.raises(LifecycleError):
            old_queue.put_nowait("stale")
        assert await application.process_update("second")
        await application.stop()
        assert calls == ["processor_init", "pre_stop", "pre_stop"]
    assert calls == [
        "processor_init",
        "pre_stop",
        "pre_stop",
        "processor_shutdown",
        "post_stop",
        "post_shutdown",
    ]
    async with asyncio.timeout(3), application:
        assert await application.process_update("third")
    assert processor.initialized == processor.closed == 2
    assert calls.count("pre_stop") == 3
    assert calls.count("post_stop") == 2


async def test_pre_stop_allows_existing_handler_and_managed_task_only(bot: Bot) -> None:
    hook_entered, release_hook, publish, release_handler = (asyncio.Event() for _ in range(4))
    handler_entered, handler_published, task_published = (asyncio.Event() for _ in range(3))
    seen: list[str] = []

    async def pre_stop(application: Application) -> None:
        with pytest.raises(LifecycleError):
            await application.update_queue.put("hook-is-not-a-producer")
        hook_entered.set()
        await release_hook.wait()

    application = Application(bot, 42, update_processor=ImmediateProcessor(), pre_stop=pre_stop)

    async def handler(value: str, context: Context) -> None:
        if value == "first":
            handler_entered.set()
            await publish.wait()
            await application.update_queue.put("handler-result")
            handler_published.set()
            await release_handler.wait()
        seen.append(value)

    async def producer() -> None:
        await publish.wait()
        await application.update_queue.put("managed-result")
        task_published.set()

    application.add_handler(TypeHandler(str, handler))
    async with running(application, release_hook, publish, release_handler) as tasks:
        first = tasks.create_task(application.process_update("first"))
        await handler_entered.wait()
        managed = application.create_task(producer())
        stop = tasks.create_task(application.stop())
        await hook_entered.wait()
        with pytest.raises(LifecycleError):
            await application.update_queue.put("external")
        publish.set()
        await handler_published.wait()
        await task_published.wait()
        release_hook.set()
        await wait_until(lambda: managed.done())
        # Admission closure is observable through rejected external submissions;
        # accepted handler completion must still precede stop completion.
        assert not stop.done()
        release_handler.set()
        assert await first
        await stop
    assert set(seen) == {"first", "handler-result", "managed-result"}


@pytest.mark.parametrize("hook_fails", [False, True])
async def test_full_buffer_wakes_unaccepted_producers_and_drains_after_hook(
    bot: Bot, hook_fails: bool
) -> None:
    hook_entered, release_hook, release_handler, entered, producing = (
        asyncio.Event() for _ in range(5)
    )
    hook_error = ValueError("synthetic pre-stop failure")
    rejected: list[str] = []
    seen: list[str] = []

    async def pre_stop(application: Application) -> None:
        hook_entered.set()
        await release_hook.wait()
        if hook_fails:
            raise hook_error

    application = Application(
        bot,
        42,
        update_processor=ImmediateProcessor(),
        update_queue_size=1,
        max_in_flight_updates=2,
        pre_stop=pre_stop,
    )

    async def handler(value: str, context: Context) -> None:
        entered.set()
        await release_handler.wait()
        rejection = await outcome(application.update_queue.put("too-late"))
        if isinstance(rejection, LifecycleError):
            rejected.append(value)
        seen.append(value)

    async def producer() -> None:
        producing.set()
        rejection = await outcome(application.update_queue.put("managed-unaccepted"))
        if isinstance(rejection, LifecycleError):
            rejected.append("managed")

    application.add_handler(TypeHandler(str, handler))
    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        await application.initialize()
        await application.start()
        try:
            await application.update_queue.put("first")
            await entered.wait()
            await application.update_queue.put("second")
            managed = application.create_task(producer())
            await producing.wait()
            external = tasks.create_task(
                outcome(application.update_queue.put("external-unaccepted"))
            )
            await asyncio.sleep(0)
            stop = tasks.create_task(outcome(application.stop()))
            await hook_entered.wait()
            assert isinstance(await external, LifecycleError)
            assert not managed.done()
            release_hook.set()
            await managed
            assert application.processing_stats.in_flight == 2
            assert not stop.done()
            release_handler.set()
            assert await stop is (hook_error if hook_fails else None)
            assert sorted(seen) == ["first", "second"]
            assert set(rejected) == {"managed", "first", "second"}
        finally:
            release_hook.set()
            release_handler.set()
            result = await outcome(application.shutdown())
            assert result is (hook_error if hook_fails else None)
    assert application.processing_stats.in_flight == 0


async def test_stop_from_parallel_dialog_workers_never_waits_for_itself(bot: Bot) -> None:
    from examples.dialog_processor import DialogProcessor

    both_entered, both_returned = asyncio.Event(), asyncio.Event()
    entered: list[str] = []
    returned: list[str] = []

    async def pre_stop(application: Application) -> None:
        await both_returned.wait()

    application = Application(bot, 42, update_processor=DialogProcessor(2), pre_stop=pre_stop)

    async def handler(value: str, context: Context) -> None:
        entered.append(value)
        if len(entered) == 2:
            both_entered.set()
        await both_entered.wait()
        await application.stop()
        returned.append(value)
        if len(returned) == 2:
            both_returned.set()

    application.add_handler(TypeHandler(str, handler))
    async with running(application, both_entered, both_returned) as tasks:
        first = tasks.create_task(application.process_update("first", peer_id=7))
        second = tasks.create_task(application.process_update("second", peer_id=8))
        await both_returned.wait()
        await application.stop()
        assert await first
        assert await second
    assert set(returned) == {"first", "second"}


async def test_stop_requested_by_managed_task_returns_before_coordinator_waits_for_it(
    bot: Bot,
) -> None:
    returned = asyncio.Event()

    async def pre_stop(application: Application) -> None:
        await returned.wait()

    application = Application(bot, 42, update_processor=ImmediateProcessor(), pre_stop=pre_stop)

    async def producer() -> None:
        await application.stop()
        returned.set()

    async with running(application, returned):
        managed = application.create_task(producer())
        await returned.wait()
        await application.stop()
        await managed


async def test_stop_failure_requires_shutdown_and_all_errors_are_collected_once(
    bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    stop_error = ValueError("synthetic stop")
    post_error = LookupError("synthetic post-stop")
    bot_error = RuntimeError("synthetic bot close")
    final_error = OSError("synthetic post-shutdown")
    original_shutdown = bot.shutdown

    class Processor(ImmediateProcessor):
        async def shutdown(self) -> None:
            calls.append("processor")
            await super().shutdown()
            raise stop_error

    async def pre_stop(application: Application) -> None:
        calls.append("pre_stop")
        raise stop_error

    async def post_stop(application: Application) -> None:
        calls.append("post_stop")
        raise post_error

    async def close_bot() -> None:
        calls.append("bot")
        await original_shutdown()
        raise bot_error

    async def post_shutdown(application: Application) -> None:
        calls.append("post_shutdown")
        raise final_error

    monkeypatch.setattr(bot, "shutdown", close_bot)
    processor = Processor()
    application = Application(
        bot,
        42,
        update_processor=processor,
        pre_stop=pre_stop,
        post_stop=post_stop,
        post_shutdown=post_shutdown,
    )
    async with asyncio.timeout(3):
        await application.initialize()
        await application.start()
        assert await outcome(application.stop()) is stop_error
        with pytest.raises(LifecycleError, match="failed stop"):
            await application.start()
        result = await outcome(application.shutdown())
        assert isinstance(result, BaseExceptionGroup)
        assert result.exceptions == (stop_error, post_error, bot_error, final_error)
        assert await outcome(application.shutdown()) is result
    assert calls == ["pre_stop", "processor", "post_stop", "bot", "post_shutdown"]
    assert processor.closed == 1
    with pytest.raises(LifecycleError, match="Initialize"):
        await bot.send_message(7, "closed")


@pytest.mark.parametrize("shutdown", [False, True])
async def test_owner_repeated_cancellation_waits_for_cleanup_and_chains_failures(
    bot: Bot, shutdown: bool
) -> None:
    hook_entered, release_hook, handler_entered, release_handler = (
        asyncio.Event() for _ in range(4)
    )
    hook_error = ValueError("synthetic pre-stop")
    post_error = RuntimeError("synthetic post-stop")
    processor = ImmediateProcessor()

    async def pre_stop(application: Application) -> None:
        hook_entered.set()
        await release_hook.wait()
        raise hook_error

    async def post_stop(application: Application) -> None:
        raise post_error

    application = Application(
        bot, 42, update_processor=processor, pre_stop=pre_stop, post_stop=post_stop
    )

    async def handler(value: str, context: Context) -> None:
        handler_entered.set()
        await release_handler.wait()

    application.add_handler(TypeHandler(str, handler))
    before = asyncio.all_tasks()
    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        await application.initialize()
        await application.start()
        try:
            await application.update_queue.put("accepted")
            await handler_entered.wait()
            owner = tasks.create_task(
                outcome(application.shutdown() if shutdown else application.stop())
            )
            await hook_entered.wait()
            observer = tasks.create_task(
                outcome(application.shutdown() if shutdown else application.stop())
            )
            owner.cancel()
            await asyncio.sleep(0)
            owner.cancel()
            release_hook.set()
            await asyncio.sleep(0)
            assert not owner.done()
            assert not observer.done()
            assert application.processing_stats.active == 1
            release_handler.set()
            cancelled = await owner
            assert isinstance(cancelled, asyncio.CancelledError)
            failure = await observer
            assert cancelled.__cause__ is failure
            if shutdown:
                assert isinstance(failure, BaseExceptionGroup)
                assert failure.exceptions == (hook_error, post_error)
                assert processor.closed == 1
            else:
                assert failure is hook_error
                assert processor.closed == 0
        finally:
            release_hook.set()
            release_handler.set()
            await outcome(application.shutdown())
    assert processor.closed == 1
    assert asyncio.all_tasks() == before


async def test_body_cancellation_retains_cleanup_failure_as_cause(bot: Bot) -> None:
    cancellation = asyncio.CancelledError()
    error = ValueError("synthetic pre-stop failure")

    async def pre_stop(application: Application) -> None:
        raise error

    application = Application(bot, 42, update_processor=ImmediateProcessor(), pre_stop=pre_stop)
    async with asyncio.timeout(3):
        with pytest.raises(asyncio.CancelledError) as caught:
            async with application:
                raise cancellation
    assert caught.value is cancellation
    assert cancellation.__cause__ is error


@pytest.mark.parametrize("phase", ["processor", "post_init"])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_initialization_failure_cleans_attempted_processor_and_bot(
    bot: Bot, phase: str, cancelled: bool
) -> None:
    problem = asyncio.CancelledError() if cancelled else ValueError("synthetic initialize")
    calls: list[str] = []

    class Processor(ImmediateProcessor):
        async def initialize(self) -> None:
            await super().initialize()
            calls.append("processor_init")
            if phase == "processor":
                raise problem

        async def shutdown(self) -> None:
            calls.append("processor_shutdown")
            await super().shutdown()

    async def post_init(application: Application) -> None:
        calls.append("post_init")
        raise problem

    async def unexpected(application: Application) -> None:
        pytest.fail("No stop/shutdown hooks for a failed initialization")

    processor = Processor()
    application = Application(
        bot,
        42,
        update_processor=processor,
        post_init=post_init,
        pre_stop=unexpected,
        post_stop=unexpected,
        post_shutdown=unexpected,
    )
    before = asyncio.all_tasks()
    async with asyncio.timeout(3):
        assert await outcome(application.initialize()) is problem
        await application.shutdown()
    assert calls == (
        ["processor_init", "post_init", "processor_shutdown"]
        if phase == "post_init"
        else ["processor_init", "processor_shutdown"]
    )
    assert processor.closed == 1
    with pytest.raises(LifecycleError, match="Initialize"):
        await bot.send_message(7, "closed")
    assert asyncio.all_tasks() == before


async def test_pre_stop_child_task_lifecycle_recursion_is_rejected(bot: Bot) -> None:
    calls: list[str] = []

    async def pre_stop(application: Application) -> None:
        async def child() -> None:
            for method in (
                application.initialize,
                application.start,
                application.stop,
                application.shutdown,
            ):
                with pytest.raises(LifecycleError, match="recursively"):
                    await method()
                calls.append(method.__name__)

        await asyncio.create_task(child())

    application = Application(bot, 42, update_processor=ImmediateProcessor(), pre_stop=pre_stop)
    async with asyncio.timeout(3), application:
        pass
    assert calls == ["initialize", "start", "stop", "shutdown"]


async def test_cancellation_during_failed_initialization_waits_for_processor_cleanup(
    bot: Bot,
) -> None:
    cleaning, release = asyncio.Event(), asyncio.Event()
    problem = ValueError("synthetic initialize failure")

    class Processor(ImmediateProcessor):
        async def initialize(self) -> None:
            raise problem

        async def shutdown(self) -> None:
            cleaning.set()
            await release.wait()
            await super().shutdown()

    processor = Processor()
    application = Application(bot, 42, update_processor=processor)
    before = asyncio.all_tasks()
    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        owner = tasks.create_task(outcome(application.initialize()))
        try:
            await cleaning.wait()
            owner.cancel()
            await asyncio.sleep(0)
            owner.cancel()
            await asyncio.sleep(0)
            assert not owner.done()
            assert processor.closed == 0
        finally:
            release.set()
        cancellation = await owner
        assert isinstance(cancellation, asyncio.CancelledError)
        assert cancellation.__cause__ is problem
        await application.shutdown()
    assert processor.closed == 1
    assert asyncio.all_tasks() == before


async def test_producer_resources_remain_open_through_drain_and_close_in_post_stop(
    bot: Bot,
) -> None:
    from examples.dialog_processor import DialogProcessor

    producer_stop, producer_stopped, entered, release, hook_finished = (
        asyncio.Event() for _ in range(5)
    )
    resource_open = True
    seen: list[str] = []
    calls: list[str] = []

    class Processor(DialogProcessor):
        async def shutdown(self) -> None:
            assert resource_open
            assert seen == ["active", "pending"]
            calls.append("processor_shutdown")
            await super().shutdown()

    async def pre_stop(application: Application) -> None:
        producer_stop.set()
        await producer_stopped.wait()
        calls.append("pre_stop")
        hook_finished.set()

    async def post_stop(application: Application) -> None:
        nonlocal resource_open
        assert application.processing_stats.in_flight == 0
        assert seen == ["active", "pending"]
        resource_open = False
        calls.append("post_stop")

    application = Application(
        bot, 42, update_processor=Processor(1), pre_stop=pre_stop, post_stop=post_stop
    )

    async def producer() -> None:
        await producer_stop.wait()
        producer_stopped.set()

    async def handler(value: str, context: Context) -> None:
        if value == "active":
            entered.set()
            await release.wait()
        if resource_open:
            seen.append(value)

    application.add_handler(TypeHandler(str, handler))
    async with running(application, producer_stop, release) as tasks:
        application.create_task(producer())
        await application.update_queue.put("active", peer_id=7)
        await entered.wait()
        await application.update_queue.put("pending", peer_id=7)
        stop = tasks.create_task(application.stop())
        await hook_finished.wait()
        assert resource_open
        assert not stop.done()
        release.set()
        await stop
        assert resource_open
        assert calls == ["pre_stop"]
    assert not resource_open
    assert calls == ["pre_stop", "processor_shutdown", "post_stop"]
