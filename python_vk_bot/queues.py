"""Bounded, application-owned event admission; only Application consumes events."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, Optional

from .update_processor import ProcessingStats

if TYPE_CHECKING:
    from .application import Application


class _QueueClosed(Exception):
    """Private signal: the closed queue has drained."""


@dataclass(eq=False)
class _QueueItem:
    event: object
    user_id: Optional[int] = None
    peer_id: Optional[int] = None
    error: Optional[Exception] = field(default=None, repr=False)
    receipt: Optional[asyncio.Future[bool]] = field(default=None, repr=False)
    task: Optional[asyncio.Task[bool]] = field(default=None, repr=False)
    cancelled: bool = False
    received_at: float = 0.0
    active: bool = False
    finished: bool = False
    removed: bool = False
    dispatch_cancel_requested: bool = False
    completion: Optional[asyncio.Future[bool]] = field(default=None, repr=False)
    original: Optional[asyncio.Future[bool]] = field(default=None, repr=False)
    dispatch_task: Optional[asyncio.Task[bool]] = field(default=None, repr=False)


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
        self._maxsize = maxsize
        self._closed = False
        self._pending = 0
        self._active = 0

    @cached_property
    def _queue(self) -> asyncio.Queue[_QueueItem]:
        return asyncio.Queue[_QueueItem](self._maxsize)

    @cached_property
    def _space(self) -> asyncio.Event:
        return asyncio.Event()

    @cached_property
    def _available(self) -> asyncio.Event:
        return asyncio.Event()

    @property
    def maxsize(self) -> int:
        return self._maxsize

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
        self, update: object, *, user_id: Optional[int] = None, peer_id: Optional[int] = None
    ) -> None:
        """Enqueue an event, waiting for capacity; does not wait for dispatch."""
        await self._put(_QueueItem(update, user_id, peer_id))

    def put_nowait(
        self, update: object, *, user_id: Optional[int] = None, peer_id: Optional[int] = None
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
        self._available.set()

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
        while True:
            self._available.clear()
            try:
                return self._queue.get_nowait()
            except asyncio.QueueEmpty:
                if self._closed:
                    raise _QueueClosed from None
                await self._available.wait()

    def _close(self) -> None:
        self._closed = True
        self._available.set()
        self._space.set()
