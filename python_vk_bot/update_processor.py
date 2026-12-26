"""Public scheduling contracts, independent of VK transport and queue internals."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Optional, Protocol


@dataclass(frozen=True)
class UpdateDispatch:
    """An accepted event; received_at uses the event loop's monotonic clock."""

    event: object
    group_id: int
    user_id: Optional[int]
    peer_id: Optional[int]
    event_id: Optional[str]
    received_at: float


@dataclass(frozen=True)
class ProcessingStats:
    """One consistent snapshot; active includes error handling and cleanup."""

    pending: int
    active: int

    @property
    def in_flight(self) -> int:
        return self.pending + self.active


class UpdateProcessor(Protocol):
    """Schedule dispatch once and await its result; owned by one Application.

    Cancellation must remove pending work or cancel and await active dispatch.
    Do not retain dispatch callbacks after process_update finishes.
    """

    async def initialize(self) -> None:
        """Allocate resources before application admission opens."""
        ...

    async def process_update(
        self, event: UpdateDispatch, dispatch: Callable[[], Awaitable[bool]]
    ) -> bool:
        """Choose when to invoke dispatch and await its actual completion."""
        ...

    async def shutdown(self) -> None:
        """Release resources after all accepted events finish."""
        ...
