"""The dispatcher service: events -> scheduler -> planner -> review run."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from collections import Counter, deque
from datetime import timedelta
from typing import Any, Protocol

from gerrit_reviewer.config import Settings
from gerrit_reviewer.dispatcher.aegra_client import AegraRunner, thread_id_for
from gerrit_reviewer.dispatcher.events import ChangeEvent, is_relevant
from gerrit_reviewer.dispatcher.scheduler import RetryLater, Scheduler
from gerrit_reviewer.dispatcher.sources import Poller, StreamEventsSource, make_http_app
from gerrit_reviewer.gerrit.client import GerritError
from gerrit_reviewer.gerrit.models import ChangeInfo
from gerrit_reviewer.gerrit.snapshot import fetch_change_state, host_of
from gerrit_reviewer.planner import Decision, decide
from gerrit_reviewer.runtime import make_gerrit_client, resolve_bot_account_id
from gerrit_reviewer.tracing import record_outcome, review_run, trace_id_of_run

log = logging.getLogger(__name__)


class ReviewRunner(Protocol):
    async def review(self, change: ChangeInfo, decision: Decision, reasons: list[str]) -> str:
        """Run one review and return the run status."""
        ...


class ReviewTimeout(Exception):
    pass


class AegraReviewRunner:
    def __init__(
        self,
        runner: AegraRunner,
        host: str,
        *,
        run_timeout_s: float = 1800.0,
        settings: Settings | None = None,
    ) -> None:
        self._runner = runner
        self._host = host
        self._timeout = run_timeout_s
        # Gives the outcome scores of runs; Aegra traces the runs themselves.
        self._settings = settings

    async def review(self, change: ChangeInfo, decision: Decision, reasons: list[str]) -> str:
        thread_id = thread_id_for(self._host, change.number)
        if await self._runner.is_busy(thread_id):
            raise RetryLater("a run is already active on the change's thread")
        trigger = ", ".join(sorted(set(reasons)))
        _, run_id = await self._runner.start(
            host=self._host,
            change_number=change.number,
            project=change.project,
            request={"change": change.number, "publish": True, "trigger": trigger},
            metadata={
                "patch_set": decision.patch_set,
                "review_kind": decision.action,
                "trigger": trigger,
            },
        )
        try:
            async with asyncio.timeout(self._timeout):
                values = await self._runner.wait(thread_id, run_id)
        except TimeoutError:
            # A cancelled run may have left drafts; the next run's publisher removes them.
            await self._runner.cancel(thread_id, run_id)
            raise ReviewTimeout(
                f"run {run_id} did not finish within {self._timeout:.0f}s"
            ) from None
        if self._settings is not None:
            record_outcome(self._settings, trace_id_of_run(run_id), values)
        return str(values.get("status"))


class InProcessReviewRunner:
    """Runs the graph in this process (no Aegra), e.g. for small setups or CI."""

    def __init__(self, settings: Settings) -> None:
        from gerrit_reviewer.agent.graph import build_graph, deps_from_settings

        deps = deps_from_settings(settings)
        self._graph = build_graph(lambda _cfg: deps)
        self._settings = settings
        self._timeout = settings.dispatcher.run_timeout_s

    async def review(self, change: ChangeInfo, decision: Decision, reasons: list[str]) -> str:
        trigger = ", ".join(sorted(set(reasons)))
        request = {"change": change.number, "publish": True, "trigger": trigger}
        run = review_run(
            self._settings,
            host=host_of(self._settings.gerrit.url),
            change=change.number,
            project=change.project,
            patch_set=decision.patch_set,
            review_kind=decision.action,
            trigger=trigger,
        )
        try:
            async with asyncio.timeout(self._timeout):
                state = await self._graph.ainvoke({"request": request}, run.config)
        except TimeoutError:
            raise ReviewTimeout(f"the review did not finish within {self._timeout:.0f}s") from None
        record_outcome(self._settings, run.run_id, state)
        return str(state.get("status"))


class Dispatcher:
    def __init__(self, settings: Settings, runner: ReviewRunner) -> None:
        self.settings = settings
        self.runner = runner
        self.bot_account_id = settings.gerrit.bot_account_id
        d = settings.dispatcher
        self.scheduler = Scheduler(
            d.debounce_s,
            d.max_concurrency,
            self._handle,
            max_wait_s=d.max_debounce_s,
            max_retries=d.max_retries,
            retry_backoff_s=d.retry_backoff_s,
        )
        # Most recent (change, status) pairs and totals per status.
        self.outcomes: deque[tuple[int, str]] = deque(maxlen=100)
        self.totals: Counter[str] = Counter()

    def gerrit(self) -> Any:
        return make_gerrit_client(self.settings)

    async def start(self) -> None:
        if self.bot_account_id is None:
            async with self.gerrit() as client:
                self.bot_account_id = await resolve_bot_account_id(client, self.settings)

    def notify(self, event: ChangeEvent) -> None:
        if not is_relevant(
            event,
            bot_username=self.settings.gerrit.ssh_username or self.settings.gerrit.username,
            projects=self.settings.policy.projects,
        ):
            return
        if event.closes_change:
            self.scheduler.cancel(event.change_number)
            return
        self.scheduler.notify(event.change_number, event.reason)

    def status(self) -> dict[str, Any]:
        return {
            "pending": self.scheduler.pending,
            "running": self.scheduler.running,
            "runs": dict(self.totals),
            "gave_up": self.scheduler.failed,
        }

    async def _handle(self, change_number: int, reasons: list[str]) -> None:
        try:
            async with self.gerrit() as client:
                state = await fetch_change_state(
                    client, change_number, bot_account_id=self.bot_account_id
                )
        except GerritError as err:
            # Missing or invisible changes stay that way; retrying cannot help.
            if err.status in (400, 403, 404):
                log.warning("change %s cannot be loaded: %s", change_number, err)
                return
            raise
        decision = decide(state, self.settings.policy, self.settings.budget)
        if not decision.is_review:
            log.debug("change %s: %s", change_number, decision.reason)
            return
        log.info("change %s: %s (%s)", change_number, decision.action, decision.reason)
        status = await self.runner.review(state.change, decision, reasons)
        self.outcomes.append((change_number, status))
        self.totals[status] += 1
        log.info("change %s: run finished with status %s", change_number, status)


def make_runner(settings: Settings) -> ReviewRunner:
    d = settings.dispatcher
    if d.in_process:
        return InProcessReviewRunner(settings)
    api_key = d.aegra_api_key.get_secret_value() if d.aegra_api_key else None
    return AegraReviewRunner(
        AegraRunner(d.aegra_url, d.assistant_id, api_key),
        host_of(settings.gerrit.url),
        run_timeout_s=d.run_timeout_s,
        settings=settings,
    )


async def run_service(settings: Settings, runner: ReviewRunner | None = None) -> None:
    """Run every configured source until SIGINT/SIGTERM."""
    dispatcher = Dispatcher(settings, runner or make_runner(settings))
    await dispatcher.start()
    d = settings.dispatcher
    poller = Poller(
        dispatcher.gerrit, dispatcher.notify, lookback=timedelta(seconds=d.poll_lookback_s)
    )
    tasks = [asyncio.create_task(poller.run(d.poll_interval_s), name="poller")]
    stream = None
    if d.use_stream_events:
        stream = StreamEventsSource(settings, dispatcher.notify, poller.poll_once)
        tasks.append(asyncio.create_task(stream.run(), name="stream-events"))

    def status() -> dict[str, Any]:
        result = {**dispatcher.status(), "poll": poller.status()}
        if stream is not None:
            result["stream_events_connected"] = stream.connected.is_set()
        return result

    if d.http_enabled:
        import uvicorn

        app = make_http_app(settings, dispatcher.notify, status)
        server = uvicorn.Server(
            # No access log: the webhook secret is part of the URL.
            uvicorn.Config(
                app, host=d.http_host, port=d.http_port, log_level="warning", access_log=False
            )
        )
        tasks.append(asyncio.create_task(server.serve(), name="http"))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    log.info("dispatcher started with %s", ", ".join(t.get_name() for t in tasks))
    stopping = asyncio.create_task(stop.wait(), name="stop")
    try:
        done, _ = await asyncio.wait([stopping, *tasks], return_when=asyncio.FIRST_COMPLETED)
        # Sources run until cancelled. One that fails stops the service so that a supervisor
        # restarts it; one that returns (uvicorn after a signal) is a shutdown.
        for task in done:
            if task is not stopping and not task.cancelled() and task.exception() is not None:
                raise RuntimeError(f"{task.get_name()} failed") from task.exception()
    finally:
        stopping.cancel()
        for task in tasks:
            task.cancel()
        await asyncio.gather(stopping, *tasks, return_exceptions=True)
        await dispatcher.scheduler.close()
