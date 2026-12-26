"""FIFO per peer with round-robin admission of ready dialogs; no SDK internals."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Optional

from typing_extensions import TypeAlias

from python_vk_bot import (
    Application,
    Bot,
    BotSettings,
    Context,
    MessageHandler,
    Update,
    UpdateDispatch,
)

DialogKey: TypeAlias = tuple[str, int]


@dataclass(eq=False)
class _Pending:
    dispatch: Callable[[], Awaitable[bool]]
    result: asyncio.Future[bool]
    task: Optional[asyncio.Task[bool]] = None


class DialogProcessor:
    """One active event per dialog; waiting events do not occupy execution slots.

    This key policy is an application decision. Shared user_data/bot_data still
    need application synchronization when different peers use the same state.
    """

    def __init__(self, max_active_dialogs: int = 8) -> None:
        if max_active_dialogs <= 0:
            raise ValueError("max_active_dialogs must be positive")
        self._limit = max_active_dialogs
        self._queues: dict[DialogKey, deque[_Pending]] = {}
        self._ready: deque[DialogKey] = deque()
        self._active: set[DialogKey] = set()

    async def initialize(self) -> None:
        if self._queues or self._active:
            raise RuntimeError("Previous events have not finished")

    async def shutdown(self) -> None:
        if self._queues or self._active:
            raise RuntimeError("Application must drain accepted events first")

    @staticmethod
    def _key(event: UpdateDispatch) -> DialogKey:
        if event.peer_id is not None:
            return ("peer", event.peer_id)
        if event.user_id is not None:
            return ("user", event.user_id)
        return ("event", id(event))

    async def process_update(
        self, event: UpdateDispatch, dispatch: Callable[[], Awaitable[bool]]
    ) -> bool:
        key = self._key(event)
        pending = _Pending(dispatch, asyncio.get_running_loop().create_future())
        queue = self._queues.setdefault(key, deque())
        queue.append(pending)
        if key not in self._active and key not in self._ready:
            self._ready.append(key)
        self._pump()
        try:
            return await asyncio.shield(pending.result)
        except asyncio.CancelledError:
            if pending.task is not None:
                pending.task.cancel()
                await asyncio.gather(pending.task, return_exceptions=True)
            else:
                queue.remove(pending)
                if not queue and key not in self._active:
                    self._queues.pop(key, None)
                    if key in self._ready:
                        self._ready.remove(key)
            if pending.result.done() and not pending.result.cancelled():
                pending.result.exception()
            pending.result.cancel()
            raise

    def _pump(self) -> None:
        while self._ready and len(self._active) < self._limit:
            key = self._ready.popleft()
            pending = self._queues[key].popleft()
            self._active.add(key)

            async def run(job: _Pending = pending) -> bool:
                return await job.dispatch()

            task = asyncio.create_task(run(), name="dialog-dispatch")
            pending.task = task

            def finished(
                done: asyncio.Task[bool],
                dialog: DialogKey = key,
                job: _Pending = pending,
            ) -> None:
                self._active.remove(dialog)
                if done.cancelled():
                    job.result.cancel()
                elif (error := done.exception()) is not None:
                    job.result.set_exception(error)
                else:
                    job.result.set_result(done.result())
                if self._queues[dialog]:
                    self._ready.append(dialog)
                else:
                    self._queues.pop(dialog)
                self._pump()

            task.add_done_callback(finished)


async def echo(update: Update, context: Context) -> None:
    if update.message is not None:
        await context.bot.send_message(update.message.peer_id, update.message.text)


async def main() -> None:
    settings = BotSettings()
    bot = Bot(settings.token, api_version=settings.api_version, timeout=settings.timeout)
    application = Application(bot, settings.group_id, update_processor=DialogProcessor())
    application.add_handler(MessageHandler(echo))
    await application.run_polling(wait=settings.polling_wait)


if __name__ == "__main__":
    asyncio.run(main())
