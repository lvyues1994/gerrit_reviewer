"""Per-change scheduling: trailing debounce, one run at a time per change, global concurrency.

Each change has at most one task. Events postpone a pending run (so an upload followed by
replies becomes one review), but never beyond ``max_wait_s`` after the first of them; events
that arrive during a run mark the change dirty and cause one more run after it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

Handler = Callable[[int, list[str]], Awaitable[None]]


class RetryLater(Exception):
    """Raised by a handler when the change is busy elsewhere; the run is rescheduled."""


@dataclass
class _Slot:
    due: float
    # Latest start time regardless of further events.
    deadline: float
    reasons: list[str] = field(default_factory=list)
    running: bool = False
    dirty: bool = False
    task: asyncio.Task[None] | None = None


class Scheduler:
    def __init__(
        self,
        debounce_s: float,
        max_concurrency: int,
        handler: Handler,
        *,
        max_wait_s: float | None = None,
    ) -> None:
        self._debounce = debounce_s
        self._max_wait = max(max_wait_s if max_wait_s is not None else 4 * debounce_s, debounce_s)
        self._handler = handler
        self._capacity = asyncio.Semaphore(max_concurrency)
        self._slots: dict[int, _Slot] = {}

    @property
    def pending(self) -> int:
        return sum(1 for slot in self._slots.values() if not slot.running)

    @property
    def running(self) -> int:
        return sum(1 for slot in self._slots.values() if slot.running)

    def notify(self, change: int, reason: str) -> None:
        now = asyncio.get_running_loop().time()
        slot = self._slots.get(change)
        if slot is None:
            slot = self._slots[change] = _Slot(
                due=now + self._debounce, deadline=now + self._max_wait
            )
            slot.task = asyncio.create_task(self._run(change, slot), name=f"review-{change}")
        slot.reasons.append(reason)
        if slot.running:
            slot.dirty = True
        else:
            slot.due = min(now + self._debounce, slot.deadline)

    def cancel(self, change: int) -> None:
        """Drop a pending run (a running one finishes but is not repeated)."""
        slot = self._slots.get(change)
        if slot is None:
            return
        if slot.running:
            slot.dirty = False
            slot.reasons.clear()
        elif slot.task is not None:
            slot.task.cancel()
            self._slots.pop(change, None)

    async def close(self) -> None:
        tasks = [slot.task for slot in self._slots.values() if slot.task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._slots.clear()

    async def _run(self, change: int, slot: _Slot) -> None:
        loop = asyncio.get_running_loop()
        try:
            while True:
                while (delay := slot.due - loop.time()) > 0:
                    await asyncio.sleep(delay)
                async with self._capacity:
                    slot.running = True
                    reasons, slot.reasons = slot.reasons, []
                    try:
                        await self._handler(change, reasons)
                    except RetryLater as busy:
                        log.info("change %s is busy (%s); retrying later", change, busy)
                        slot.dirty = True
                        slot.reasons = reasons + slot.reasons
                    except Exception:
                        log.exception("review of change %s failed", change)
                    finally:
                        slot.running = False
                if not slot.dirty:
                    break
                slot.dirty = False
                now = loop.time()
                slot.due, slot.deadline = now + self._debounce, now + self._max_wait
        finally:
            if self._slots.get(change) is slot:
                del self._slots[change]
