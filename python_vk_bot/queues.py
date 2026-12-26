"""Bounded, application-owned event admission; only Application consumes events."""

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .update_processor import ProcessingStats

if TYPE_CHECKING:
    from .application import Application


@dataclass(slots=True, eq=False)
class _QueueItem:
    event: object
    user_id: int | None = None
    peer_id: int | None = None
    error: Exception | None = field(default=None, repr=False)
    receipt: asyncio.Future[bool] | None = field(default=None, repr=False)
    task: asyncio.Task[bool] | None = field(default=None, repr=False)
    cancelled: bool = False
    received_at: float = 0.0
    active: bool = False
    finished: bool = False
    removed: bool = False
    dispatch_cancel_requested: bool = False
    completion: asyncio.Future[bool] | None = field(default=None, repr=False)
    original: asyncio.Future[bool] | None = field(default=None, repr=False)
    dispatch_task: asyncio.Task[bool] | None = field(default=None, repr=False)


class UpdateQueue:
    """Producer interface to Application's FIFO, not a standalone asyncio.Queue.

    put waits for capacity outside handlers. In a handler, a full queue raises
    QueueFull instead of waiting for the consumer that is awaiting that handler.
    Items and their state scopes are process-local; no durable acceptance is implied.
    """

    def __init__(self, application: Application, maxsize: int) -> None:
        if maxsize <= 0:
            raise ValueError("update_queue_size must be positive")
        self._application = application
        self._queue: asyncio.Queue[_QueueItem] = asyncio.Queue(maxsize)
        self._space = asyncio.Event()
        self._closed = False
        self._pending = 0
        self._active = 0

    @property
    def maxsize(self) -> int:
        return self._queue.maxsize

    def qsize(self) -> int:
        return self._pending

    def empty(self) -> bool:
        return self._pending == 0

    def full(self) -> bool:
        return (
            self._pending >= self.maxsize
            or self._pending + self._active >= self._application.max_in_flight_updates
        )

    def _stats(self) -> ProcessingStats:
        return ProcessingStats(self._pending, self._active)

    def _activate(self, item: _QueueItem) -> None:
        item.active = True
        self._pending -= 1
        self._active += 1
        self._space.set()

    def _finish(self, item: _QueueItem) -> None:
        if item.finished:
            return
        item.finished = True
        if item.active:
            self._active -= 1
        else:
            self._pending -= 1
        if not item.removed:
            self._queue.task_done()
        self._space.set()

    def _remove(self, item: _QueueItem) -> bool:
        # Only admission's bounded FIFO is scanned; no await can interleave here.
        retained: list[_QueueItem] = []
        found = False
        while not self._queue.empty():
            queued = self._queue.get_nowait()
            self._queue.task_done()
            if queued is item:
                found = True
            else:
                retained.append(queued)
        for queued in retained:
            self._queue.put_nowait(queued)
        item.removed = found
        return found

    async def put(
        self, update: object, *, user_id: int | None = None, peer_id: int | None = None
    ) -> None:
        """Enqueue an event, waiting for capacity; does not wait for dispatch."""
        await self._put(_QueueItem(update, user_id, peer_id))

    def put_nowait(
        self, update: object, *, user_id: int | None = None, peer_id: int | None = None
    ) -> None:
        """Enqueue an event or raise QueueFull/LifecycleError without waiting."""
        self._put_nowait(_QueueItem(update, user_id, peer_id))

    def _put_nowait(self, item: _QueueItem) -> None:
        self._application._check_enqueue(self, item)
        if self.full():
            raise asyncio.QueueFull
        self._application._accepted(item)
        self._queue.put_nowait(item)
        self._pending += 1

    async def _put(self, item: _QueueItem) -> None:
        while True:
            try:
                self._put_nowait(item)
                return
            except asyncio.QueueFull:
                if self._application._in_processing():
                    raise
                self._space.clear()
                await self._space.wait()

    async def _get(self) -> _QueueItem:
        return await self._queue.get()

    def _close(self) -> None:
        self._closed = True
        self._queue.shutdown()
        self._space.set()
