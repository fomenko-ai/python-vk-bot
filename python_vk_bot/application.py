"""Bounded event dispatch, managed tasks, and explicit resource ownership."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from contextvars import ContextVar
from functools import cached_property
from types import TracebackType
from typing import Optional, TypeVar, Union

from typing_extensions import Self, TypeAlias

if sys.version_info < (3, 11):
    from exceptiongroup import BaseExceptionGroup

from .bot import Bot
from .context import Context
from .errors import ApplicationHandlerStop, LifecycleError
from .handlers import Handler, TypeHandler, _DispatchHandler
from .long_poll import LongPoll
from .models import Update
from .queues import UpdateQueue, _QueueClosed, _QueueItem
from .update_processor import ProcessingStats, UpdateDispatch, UpdateProcessor

ErrorCallback: TypeAlias = Callable[[Optional[Update], Context], Awaitable[None]]
LifecycleHook: TypeAlias = Callable[["Application"], Awaitable[None]]

T = TypeVar("T")

logger = logging.getLogger(__name__)
_execution: ContextVar[Optional[tuple[Application, _QueueItem]]] = ContextVar(
    "vk_execution", default=None
)
_hook_context: ContextVar[Optional[Application]] = ContextVar("vk_lifecycle_hook", default=None)


def _failure(errors: list[BaseException]) -> Optional[BaseException]:
    unique: list[BaseException] = []

    def collect(error: BaseException) -> None:
        if isinstance(error, BaseExceptionGroup):
            for child in error.exceptions:
                collect(child)
        elif not any(error is previous for previous in unique):
            unique.append(error)

    for error in errors:
        collect(error)
    if len(unique) == 1:
        return unique[0]
    return BaseExceptionGroup("Application cleanup failed", unique) if unique else None


async def _await_owned(task: asyncio.Future[T]) -> T:
    """Finish owned cleanup even on repeated caller cancellation, then propagate it."""
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
        except BaseException:
            break
    if interrupted:
        cause = None if task.cancelled() else task.exception()
        raise asyncio.CancelledError from cause
    return task.result()


class Application:
    def __init__(
        self,
        bot: Bot,
        group_id: int,
        *,
        deduplication_size: int = 4096,
        update_queue_size: int = 256,
        max_in_flight_updates: int = 256,
        update_processor: Optional[UpdateProcessor] = None,
        pre_stop: Optional[LifecycleHook] = None,
        post_init: Optional[LifecycleHook] = None,
        post_stop: Optional[LifecycleHook] = None,
        post_shutdown: Optional[LifecycleHook] = None,
    ) -> None:
        if group_id <= 0 or deduplication_size < 0:
            raise ValueError("group_id must be positive and deduplication_size nonnegative")
        if type(max_in_flight_updates) is not int or max_in_flight_updates <= 0:
            raise ValueError("max_in_flight_updates must be a positive finite integer")
        self._max_in_flight_updates = max_in_flight_updates
        self._update_processor = update_processor
        self._processor_initialized = False
        self._pre_stop = pre_stop
        self.bot = bot
        self.group_id = group_id
        self.bot_data: dict[str, object] = {}
        self.user_data: dict[int, dict[str, object]] = {}
        self.peer_data: dict[int, dict[str, object]] = {}
        self._handlers: dict[int, list[_DispatchHandler]] = {}
        self._error_handlers: list[ErrorCallback] = []
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._deduplication_size = deduplication_size
        self._post_init = post_init
        self._post_stop = post_stop
        self._post_shutdown = post_shutdown
        self._initialized = False
        self._context_active = False
        self._running = False
        self._started = False
        self._queue_open = False
        self._post_stop_pending = False
        self._update_queue = UpdateQueue(self, update_queue_size)
        self._tasks: dict[asyncio.Task[object], bool] = {}
        self._polling_task: Optional[asyncio.Task[None]] = None
        self._polling_waiting = False
        self._polling_cancel_requested = False
        self._consumer_task: Optional[asyncio.Task[None]] = None
        self._processing: set[asyncio.Task[bool]] = set()
        self._stopping_items: set[_QueueItem] = set()
        self._accepted_items: set[_QueueItem] = set()
        self._in_progress: dict[str, asyncio.Future[bool]] = {}
        self._hook_task: Optional[asyncio.Task[object]] = None
        self._stop_task: Optional[asyncio.Task[None]] = None
        self._shutdown_task: Optional[asyncio.Task[None]] = None

    @cached_property
    def _lifecycle_lock(self) -> asyncio.Lock:
        """Bind the lock on first async use, including on Python 3.9."""
        return asyncio.Lock()

    @property
    def running(self) -> bool:
        return self._running

    @property
    def update_queue(self) -> UpdateQueue:
        """The current run's producer interface; only Application consumes events."""
        return self._update_queue

    @property
    def max_in_flight_updates(self) -> int:
        return self._max_in_flight_updates

    @property
    def update_processor(self) -> Optional[UpdateProcessor]:
        return self._update_processor

    @property
    def processing_stats(self) -> ProcessingStats:
        """Return an immutable, consistent snapshot of accepted event counts."""
        return self._update_queue._stats()

    def _in_processing(self) -> bool:
        if asyncio.current_task() in self._tasks:
            return False
        execution = _execution.get()
        return execution is not None and execution[0] is self and not execution[1].finished

    def _check_lifecycle(self, *, stopping: bool = False) -> None:
        current = asyncio.current_task()
        if current is self._hook_task or _hook_context.get() is self:
            raise LifecycleError("Lifecycle hooks cannot recursively invoke lifecycle methods")
        if not stopping and (self._in_processing() or current in self._tasks):
            raise LifecycleError(
                "Use stop() inside a handler or task; shutdown belongs to the owner"
            )

    def add_handler(self, handler: Union[Handler, TypeHandler[T]], *, group: int = 0) -> None:
        if self._started:
            raise LifecycleError("Register handlers before starting the application")
        self._handlers.setdefault(group, []).append(handler)

    def add_error_handler(self, callback: ErrorCallback) -> None:
        if self._started:
            raise LifecycleError("Register error handlers before starting the application")
        self._error_handlers.append(callback)

    async def _call_hook(self, hook: Optional[LifecycleHook]) -> None:
        if hook is None:
            return
        self._hook_task = asyncio.current_task()
        token = _hook_context.set(self)
        try:
            await hook(self)
        finally:
            _hook_context.reset(token)
            self._hook_task = None

    async def initialize(self) -> None:
        self._check_lifecycle()
        if self._shutdown_task is not None and not self._shutdown_task.done():
            raise LifecycleError("Application shutdown is in progress")
        self._shutdown_task = None
        async with self._lifecycle_lock:
            if self._initialized:
                return
            try:
                await self.bot.initialize()
                if self.update_processor is not None:
                    self._processor_initialized = True
                    await self.update_processor.initialize()
                await self._call_hook(self._post_init)
            except BaseException as original:
                cleanup = asyncio.create_task(self._startup_cleanup(), name="vk-startup-cleanup")
                try:
                    await _await_owned(cleanup)
                except asyncio.CancelledError as cancellation:
                    raise cancellation from _failure(
                        [original, cancellation.__cause__]
                        if cancellation.__cause__ is not None
                        else [original]
                    )
                except BaseException as error:
                    if isinstance(original, asyncio.CancelledError):
                        raise original from error
                    raise BaseExceptionGroup(
                        "Application initialization failed", [original, error]
                    ) from None
                raise
            self._initialized = True

    async def _startup_cleanup(self) -> None:
        errors: list[BaseException] = []
        if self._processor_initialized and self.update_processor is not None:
            self._processor_initialized = False
            try:
                await self.update_processor.shutdown()
            except BaseException as error:
                errors.append(error)
        try:
            await self.bot.shutdown()
        except BaseException as error:
            errors.append(error)
        failure = _failure(errors)
        if failure is not None:
            raise failure

    async def start(self) -> None:
        self._check_lifecycle()
        if not self._initialized:
            raise LifecycleError("Initialize the application before starting it")
        if self._shutdown_task is not None:
            raise LifecycleError("Application shutdown is in progress")
        if self._running:
            return
        if self._stop_task is not None:
            if not self._stop_task.done():
                raise LifecycleError("Previous stop is still in progress")
            if self._stop_task.cancelled() or self._stop_task.exception() is not None:
                raise LifecycleError("Shutdown is required after a failed stop")
        if self._update_queue._closed:
            self._update_queue = UpdateQueue(self, self._update_queue.maxsize)
        self._stop_task = None
        self._stopping_items.clear()
        self._queue_open = True
        self._running = True
        self._started = True
        self._post_stop_pending = True
        self._consumer_task = asyncio.create_task(self._consume(), name="vk-update-consumer")

    async def stop(self) -> None:
        """Stop intake and drain accepted work. Does not invoke post_stop or close Bot.

        Inside a handler or managed task this requests stopping without awaiting
        that same task. An external owner can await stop/shutdown for completion.
        """
        self._check_lifecycle(stopping=True)
        if not self._started:
            return
        if self._stop_task is None:
            self._running = False
            self._stopping_items = {
                item for item in self._accepted_items if item.active and not item.finished
            }
            self._update_queue._space.set()
            self._stop_task = asyncio.create_task(self._stop(), name="vk-application-stop")
            self._stop_task.add_done_callback(
                lambda done: None if done.cancelled() else done.exception()
            )
        current = asyncio.current_task()
        if self._in_processing() or current in self._tasks:
            return
        await _await_owned(self._stop_task)

    async def _stop(self) -> None:
        errors: list[BaseException] = []
        # Stop acquisition first. In serial mode an already submitted event still
        # owns its receipt; cancelling polling must not cancel that accepted event.
        polling = self._polling_task
        if polling is not None and not self._polling_waiting:
            self._cancel_polling(polling)
        try:
            await self._call_hook(self._pre_stop)
        except BaseException as error:
            errors.append(error)
        finally:
            self._queue_open = False
            self._update_queue._close()
        tasks = tuple(self._tasks)
        for task in tasks:
            if self._tasks.get(task):
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if polling is not None:
            await asyncio.gather(polling, return_exceptions=True)
        if self._consumer_task is not None:
            try:
                await self._consumer_task
            except BaseException as error:
                errors.append(error)
        if self._processing:
            await asyncio.gather(*tuple(self._processing), return_exceptions=True)
        self._stopping_items.clear()
        failure = _failure(errors)
        if failure is not None:
            raise failure

    async def shutdown(self) -> None:
        """Drain, invoke post_stop once, close Bot, then invoke post_shutdown."""
        self._check_lifecycle()
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(
                self._shutdown(), name="vk-application-shutdown"
            )
        await _await_owned(self._shutdown_task)

    async def _shutdown(self) -> None:
        # Wait for initialization, but never retain this lock while waiting for
        # handlers/tasks: their lifecycle requests are rejected or request stop.
        async with self._lifecycle_lock:
            initialized = self._initialized
        if not initialized:
            return
        errors: list[BaseException] = []
        try:
            await self.stop()
        except BaseException as error:
            errors.append(error)
        if self._processor_initialized and self.update_processor is not None:
            self._processor_initialized = False
            try:
                await self.update_processor.shutdown()
            except BaseException as error:
                errors.append(error)
        if self._post_stop_pending:
            self._post_stop_pending = False
            try:
                await self._call_hook(self._post_stop)
            except BaseException as error:
                errors.append(error)
        try:
            await self.bot.shutdown()
        except BaseException as error:
            errors.append(error)
        finally:
            self._initialized = False
        try:
            await self._call_hook(self._post_shutdown)
        except BaseException as error:
            errors.append(error)
        finally:
            self._started = False
        failure = _failure(errors)
        if failure is not None:
            raise failure

    async def __aenter__(self) -> Self:
        if self._initialized or self._context_active:
            raise LifecycleError("Application context managers cannot be nested")
        self._context_active = True
        try:
            await self.initialize()
            await self.start()
        except BaseException:
            try:
                await self.shutdown()
            except BaseException as error:
                logger.error("Application startup cleanup failed (%s)", type(error).__name__)
            finally:
                self._context_active = False
            raise
        return self

    async def __aexit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        try:
            await self.shutdown()
        except BaseException as error:
            if exc is None:
                raise
            if isinstance(exc, asyncio.CancelledError):
                exc.__cause__ = error
            logger.error("Application cleanup failed (%s)", type(error).__name__)
        finally:
            self._context_active = False

    def _check_enqueue(self, queue: UpdateQueue, item: _QueueItem) -> None:
        current = asyncio.current_task()
        execution = _execution.get()
        finishing = current in self._tasks or (
            execution is not None
            and execution[0] is self
            and execution[1] in self._stopping_items
            and not execution[1].finished
            and current is execution[1].dispatch_task
        )
        if (
            queue is not self._update_queue
            or not self._queue_open
            or not (self._running or finishing)
        ):
            raise LifecycleError("Application is not running or accepting events")
        if isinstance(item.event, Update):
            if item.event.group_id != self.group_id:
                raise ValueError("Update belongs to another community")
            if item.user_id is not None or item.peer_id is not None:
                raise ValueError("VK update state scopes are supplied by the update")

    def _context(self, item: _QueueItem, error: Optional[Exception] = None) -> Context:
        event = item.event
        user_id = event.user_id if isinstance(event, Update) else item.user_id
        peer_id = event.peer_id if isinstance(event, Update) else item.peer_id
        return Context(
            application=self,
            bot=self.bot,
            user_data=self.user_data.setdefault(user_id, {}) if user_id is not None else {},
            peer_data=self.peer_data.setdefault(peer_id, {}) if peer_id is not None else {},
            bot_data=self.bot_data,
            error=error,
            event=event,
        )

    async def _report_error(self, item: _QueueItem, error: Exception) -> None:
        context = self._context(item, error)
        update = item.event if isinstance(item.event, Update) else None
        logger.error("Event processing failed (%s)", type(error).__name__)
        for callback in self._error_handlers:
            try:
                await callback(update, context)
            except ApplicationHandlerStop:
                break
            except Exception as callback_error:
                logger.error("Error handler failed (%s)", type(callback_error).__name__)

    async def process_update(
        self, update: object, *, user_id: Optional[int] = None, peer_id: Optional[int] = None
    ) -> bool:
        """Queue and await dispatch; False for a duplicate, otherwise True.

        Cancellation skips queued work or cancels/awaits the active handler.
        Internal objects can explicitly select user/peer state scopes.
        """
        if self._in_processing():
            raise LifecycleError("Recursive update dispatch is not supported")
        return await self._submit(_QueueItem(update, user_id, peer_id))

    async def _submit(self, item: _QueueItem) -> bool:
        receipt = asyncio.get_running_loop().create_future()
        item.receipt = receipt
        try:
            await self._update_queue._put(item)
            return await asyncio.shield(receipt)
        except asyncio.CancelledError:
            item.cancelled = True
            if receipt.done() and not receipt.cancelled():
                receipt.exception()
            receipt.cancel()
            if item.task is not None and not item.task.done():
                item.task.cancel()
                with suppress(BaseException):
                    await _await_owned(item.task)
            elif item.completion is not None and not item.finished:
                if self._update_queue._remove(item):
                    self._complete(item, cancelled=True)
            raise

    def _accepted(self, item: _QueueItem) -> None:
        loop = asyncio.get_running_loop()
        item.received_at = loop.time()
        item.completion = loop.create_future()
        # Admission-only events also retain observed completion for duplicate waiters.
        item.completion.add_done_callback(
            lambda done: None if done.cancelled() else done.exception()
        )
        self._accepted_items.add(item)
        if isinstance(item.event, Update) and item.error is None:
            item.original = self._in_progress.get(item.event.event_id)
            if item.original is None:
                self._in_progress[item.event.event_id] = item.completion

    def _complete(
        self,
        item: _QueueItem,
        *,
        result: bool = False,
        error: Optional[BaseException] = None,
        cancelled: bool = False,
    ) -> None:
        if item.finished:
            return
        if (
            result
            and error is None
            and not cancelled
            and item.error is None
            and isinstance(item.event, Update)
            and self._deduplication_size
        ):
            self._seen[item.event.event_id] = None
            if len(self._seen) > self._deduplication_size:
                self._seen.popitem(last=False)
        for future in (item.receipt, item.completion):
            if future is None or future.done():
                continue
            if cancelled:
                future.cancel()
            elif error is not None:
                future.set_exception(error)
            else:
                future.set_result(result)
        if (
            isinstance(item.event, Update)
            and self._in_progress.get(item.event.event_id) is item.completion
        ):
            self._in_progress.pop(item.event.event_id)
        self._accepted_items.discard(item)
        self._update_queue._finish(item)

    async def _consume(self) -> None:
        while True:
            try:
                item = await self._update_queue._get()
            except _QueueClosed:
                return
            if item.cancelled:
                self._complete(item, cancelled=True)
                continue
            task = asyncio.create_task(self._process(item), name="vk-event-processing")
            item.task = task
            self._processing.add(task)

            def finished(done: asyncio.Task[bool], accepted: _QueueItem = item) -> None:
                self._processing.discard(done)
                if done.cancelled():
                    self._complete(accepted, cancelled=True)
                elif (error := done.exception()) is not None:
                    self._complete(accepted, error=error)
                else:
                    self._complete(accepted, result=done.result())

            task.add_done_callback(finished)
            if self.update_processor is None:
                await asyncio.gather(task, return_exceptions=True)

    async def _process(self, item: _QueueItem) -> bool:
        token = _execution.set((self, item))
        try:
            if item.original is not None:
                await asyncio.shield(item.original)
                return False
            called = False
            dispatch_open = True

            async def dispatch() -> bool:
                nonlocal called
                if called or not dispatch_open or item.finished or item.cancelled:
                    raise LifecycleError("Dispatch must be called once for a live event")
                called = True
                self._update_queue._activate(item)
                dispatch_token = _execution.set((self, item))
                try:
                    item.dispatch_task = asyncio.create_task(
                        self._dispatch(item), name="vk-dispatch"
                    )
                    try:
                        return await asyncio.shield(item.dispatch_task)
                    except asyncio.CancelledError:
                        with suppress(BaseException):
                            await self._cancel_dispatch(item)
                        raise
                finally:
                    _execution.reset(dispatch_token)

            try:
                if self.update_processor is None:
                    return await dispatch()
                event = item.event
                description = UpdateDispatch(
                    event=event,
                    group_id=self.group_id,
                    user_id=event.user_id if isinstance(event, Update) else item.user_id,
                    peer_id=event.peer_id if isinstance(event, Update) else item.peer_id,
                    event_id=event.event_id if isinstance(event, Update) else None,
                    received_at=item.received_at,
                )
                await self.update_processor.process_update(description, dispatch)
                dispatch_open = False
                if not called or item.dispatch_task is None or not item.dispatch_task.done():
                    raise LifecycleError("Processor must await dispatch completion")
                # Processor cannot acknowledge a failed/cancelled dispatch as success.
                return item.dispatch_task.result()
            except Exception as error:
                task = item.dispatch_task
                if task is not None and not task.done():
                    with suppress(BaseException):
                        await self._cancel_dispatch(item)
                reported = (
                    task is not None
                    and task.done()
                    and not task.cancelled()
                    and task.exception() is error
                )
                if not reported:
                    await self._report_error(item, error)
                raise
            finally:
                dispatch_open = False
                if item.dispatch_task is not None and not item.dispatch_task.done():
                    with suppress(BaseException):
                        await self._cancel_dispatch(item)
        finally:
            _execution.reset(token)

    async def _cancel_dispatch(self, item: _QueueItem) -> None:
        task = item.dispatch_task
        if task is None:
            return
        if not task.done() and not item.dispatch_cancel_requested:
            item.dispatch_cancel_requested = True
            task.cancel()
        await _await_owned(task)

    async def _dispatch(self, item: _QueueItem) -> bool:
        if item.error is not None:
            await self._report_error(item, item.error)
            return True
        event = item.event
        if isinstance(event, Update):
            if event.group_id != self.group_id:
                raise ValueError("Update belongs to another community")
            if event.event_id in self._seen:
                return False
        try:
            context = self._context(item)
            for group in sorted(self._handlers):
                for handler in self._handlers[group]:
                    if await handler._dispatch(event, context):
                        break
        except ApplicationHandlerStop:
            pass
        except Exception as error:
            await self._report_error(item, error)
            raise
        return True

    def create_task(
        self,
        coroutine: Coroutine[object, object, T],
        *,
        update: object = None,
        name: Optional[str] = None,
        cancel_on_stop: bool = False,
    ) -> asyncio.Task[T]:
        """Own a running coroutine, report failures serially, and await it on stop.

        Use cancel_on_stop for long-lived workers. Tasks must not directly mutate
        Context state or be awaited by a handler if they depend on the consumer.
        """
        if not self._running:
            coroutine.close()
            raise LifecycleError("Create tasks only while the application is running")
        if isinstance(update, Update) and update.group_id != self.group_id:
            coroutine.close()
            raise ValueError("Update belongs to another community")

        async def run() -> T:
            try:
                return await coroutine
            except Exception as error:
                try:
                    await self._submit(_QueueItem(update, error=error))
                except Exception as reporting_error:
                    logger.error("Task error reporting failed (%s)", type(reporting_error).__name__)
                raise

        task = asyncio.create_task(run(), name=name)
        self._tasks[task] = cancel_on_stop

        def finished(done: asyncio.Task[T]) -> None:
            self._tasks.pop(done, None)
            # Also close a coroutine cancelled before the wrapper's first step.
            coroutine.close()
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)
        return task

    async def _poll(self, long_poll: LongPoll) -> None:
        updates = long_poll.listen()
        try:
            async for update in updates:
                if not self._running:
                    break
                self._polling_waiting = True
                try:
                    if self.update_processor is None:
                        await self.process_update(update)
                    else:
                        await self.update_queue.put(update)
                except Exception:
                    logger.warning("Skipping failed update in polling mode")
                finally:
                    self._polling_waiting = False
                if not self._running:
                    break

        finally:
            await updates.aclose()

    def _cancel_polling(self, task: asyncio.Task[None]) -> None:
        """Request cancellation once; another owner must await the same cleanup."""
        if not self._polling_cancel_requested and not task.done():
            self._polling_cancel_requested = True
            task.cancel()

    async def run_polling(self, *, wait: int = 25) -> None:
        """Run until stop/cancellation; own lifecycle, not the caller's event loop."""
        if self._polling_task is not None:
            raise LifecycleError("Polling is already running")
        long_poll = LongPoll(self.bot, self.group_id, wait=wait)
        async with self:
            task = asyncio.create_task(self._poll(long_poll), name="vk-long-poll")
            self._polling_task = task
            self._polling_cancel_requested = False
            try:
                await asyncio.wait({task})
                if not task.cancelled():
                    task.result()
            except Exception as error:
                await self._submit(_QueueItem(None, error=error))
                raise
            finally:
                try:
                    self._cancel_polling(task)
                    await _await_owned(asyncio.gather(task, return_exceptions=True))
                finally:
                    self._polling_task = None
