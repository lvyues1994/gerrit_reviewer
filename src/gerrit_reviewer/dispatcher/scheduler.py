"""Per-change scheduling: trailing debounce, one run at a time per change, global concurrency.

Each change has at most one task. Events postpone a pending run (so an upload followed by
replies becomes one review), but never beyond ``max_wait_s`` after the first of them; events
that arrive during a run mark the change dirty and cause one more run after it. A failed run is
retried ``max_retries`` times with exponential backoff; the planner makes retries harmless.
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
    failures: int = 0
    task: asyncio.Task[None] | None = None


class Scheduler:
    def __init__(
        self,
        debounce_s: float,
        max_concurrency: int,
        handler: Handler,
        *,
        max_wait_s: float | None = None,
        max_retries: int = 3,
        retry_backoff_s: float = 60.0,
    ) -> None:
        self._debounce = debounce_s
        self._max_wait = max(max_wait_s if max_wait_s is not None else 4 * debounce_s, debounce_s)
        self._handler = handler
        self._capacity = asyncio.Semaphore(max_concurrency)
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff_s
        self._slots: dict[int, _Slot] = {}
        self.failed = 0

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
                delay = self._debounce
                async with self._capacity:
                    slot.running = True
                    reasons, slot.reasons = slot.reasons, []
                    try:
                        await self._handler(change, reasons)
                        slot.failures = 0
                    except RetryLater as busy:
                        log.info("change %s is busy (%s); retrying later", change, busy)
                        slot.dirty = True
                        slot.reasons = reasons + slot.reasons
                    except Exception as err:
                        slot.failures += 1
                        if slot.failures <= self._max_retries:
                            delay = max(delay, self._retry_backoff * 2 ** (slot.failures - 1))
                            log.warning(
                                "review of change %s failed (%s: %s); retry %d of %d in %.0fs",
                                change, type(err).__name__, err, slot.failures,
                                self._max_retries, delay, exc_info=slot.failures == 1,
                            )  # fmt: skip
                            slot.dirty = True
                            slot.reasons = reasons + slot.reasons
                        else:
                            self.failed += 1
                            log.error(
                                "review of change %s failed %d times; giving up until the "
                                "change is updated: %s", change, slot.failures, err,
                            )  # fmt: skip
                            slot.failures = 0
                    finally:
                        slot.running = False
                if not slot.dirty:
                    break
                slot.dirty = False
                now = loop.time()
                slot.due, slot.deadline = now + delay, now + max(self._max_wait, delay)
        finally:
            if self._slots.get(change) is slot:
                del self._slots[change]
