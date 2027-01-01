import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from pydantic import SecretStr
from starlette.testclient import TestClient

from gerrit_reviewer.config import DispatcherSettings, Settings
from gerrit_reviewer.dispatcher.events import ChangeEvent, is_relevant, parse_gerrit_event
from gerrit_reviewer.dispatcher.scheduler import RetryLater, Scheduler
from gerrit_reviewer.dispatcher.sources import Poller, make_http_app
from gerrit_reviewer.gerrit.client import GerritClient

PATCHSET_CREATED = {
    "type": "patchset-created",
    "change": {"project": "platform/core", "branch": "main", "number": 77, "id": "I1"},
    "patchSet": {"number": 3},
    "uploader": {"name": "Owner", "username": "owner"},
    "eventCreatedOn": 1798700000,
}


def test_parse_events_and_relevance():
    event = parse_gerrit_event(PATCHSET_CREATED, "stream")
    assert event == ChangeEvent("patchset-created", 77, "platform/core", "owner", "stream")
    assert event.reason == "stream:patchset-created"
    assert is_relevant(event, bot_username="ai", projects=["platform/*"])
    assert not is_relevant(event, bot_username="owner", projects=[])  # its own activity
    assert not is_relevant(event, bot_username="ai", projects=["other/*"])
    ref_updated = {"type": "ref-updated", "refUpdate": {"project": "p"}}
    assert parse_gerrit_event(ref_updated, "stream") is None
    merged = parse_gerrit_event(
        {**PATCHSET_CREATED, "type": "change-merged", "submitter": {"username": "x"}}, "stream"
    )
    assert merged.closes_change and is_relevant(merged, bot_username="ai", projects=[])
    topic = parse_gerrit_event({**PATCHSET_CREATED, "type": "topic-changed"}, "stream")
    assert not is_relevant(topic, bot_username="ai", projects=[])


async def test_debounce_coalesces_bursts():
    calls = []

    async def handler(change, reasons):
        calls.append((change, reasons))

    scheduler = Scheduler(debounce_s=0.05, max_concurrency=2, handler=handler)
    scheduler.notify(1, "a")
    await asyncio.sleep(0.02)
    scheduler.notify(1, "b")  # postpones the pending run
    scheduler.notify(2, "c")
    await asyncio.sleep(0.04)
    assert calls == []
    await asyncio.sleep(0.05)
    assert sorted(calls) == [(1, ["a", "b"]), (2, ["c"])]
    assert scheduler.pending == scheduler.running == 0


async def test_events_during_a_run_cause_exactly_one_more_run():
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def handler(change, reasons):
        calls.append(reasons)
        if len(calls) == 1:
            started.set()
            await release.wait()

    scheduler = Scheduler(debounce_s=0.01, max_concurrency=1, handler=handler)
    scheduler.notify(5, "first")
    await started.wait()
    assert scheduler.running == 1
    scheduler.notify(5, "during-1")
    scheduler.notify(5, "during-2")
    release.set()
    await asyncio.sleep(0.1)
    assert calls == [["first"], ["during-1", "during-2"]]


async def test_retry_later_keeps_reasons_and_cancel_drops_pending():
    attempts = []

    async def handler(change, reasons):
        attempts.append(list(reasons))
        if len(attempts) == 1:
            raise RetryLater("busy")

    scheduler = Scheduler(debounce_s=0.01, max_concurrency=1, handler=handler)
    scheduler.notify(9, "x")
    await asyncio.sleep(0.1)
    assert attempts == [["x"], ["x"]]

    scheduler.notify(10, "y")
    scheduler.cancel(10)
    await asyncio.sleep(0.05)
    assert len(attempts) == 2
    await scheduler.close()


async def test_concurrency_limit():
    active = 0
    peak = 0

    async def handler(change, reasons):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.03)
        active -= 1

    scheduler = Scheduler(debounce_s=0.0, max_concurrency=2, handler=handler)
    for change in range(6):
        scheduler.notify(change, "x")
    await asyncio.sleep(0.2)
    assert peak == 2


def http_settings(**dispatcher):
    return Settings(dispatcher=DispatcherSettings(http_secret=SecretStr("s3cret"), **dispatcher))


def test_http_receiver_accepts_webhooks_and_ci_triggers():
    received = []
    app = make_http_app(http_settings(), received.append, lambda: {"pending": 0, "running": 0})
    client = TestClient(app)
    assert client.post("/hooks/wrong/gerrit", json=PATCHSET_CREATED).status_code == 403
    assert client.post("/hooks/s3cret/gerrit", json=PATCHSET_CREATED).json() == {"accepted": True}
    assert client.post("/hooks/s3cret/gerrit", json={"type": "ref-updated"}).json() == {
        "accepted": False
    }
    assert client.post("/hooks/s3cret/trigger", json={"change": "12"}).json() == {
        "accepted": True,
        "change": 12,
    }
    assert client.post("/hooks/s3cret/trigger", json={"nope": 1}).status_code == 400
    huge = {"change": 5, "pad": "x" * 2_000_000}
    assert client.post("/hooks/s3cret/trigger", json=huge).status_code == 400
    assert client.get("/healthz").json() == {"status": "ok", "pending": 0, "running": 0}
    assert [(e.kind, e.change_number, e.source) for e in received] == [
        ("patchset-created", 77, "webhook"),
        ("trigger", 12, "ci"),
    ]


def test_http_receiver_requires_a_secret_and_honours_the_allow_list():
    with pytest.raises(ValueError):
        make_http_app(Settings(), lambda e: None, dict)
    app = make_http_app(http_settings(allowed_ips=["10.1.1.1"]), lambda e: None, dict)
    assert TestClient(app).post("/hooks/s3cret/trigger", json={"change": 1}).status_code == 403


@respx.mock
async def test_poller_pages_and_advances_the_watermark():
    def change(number, updated, more=False):
        data = {
            "id": f"p~main~I{number}",
            "project": "p",
            "branch": "main",
            "change_id": f"I{number}",
            "status": "NEW",
            "_number": number,
            "owner": {"_account_id": 1},
            "updated": updated,
        }
        if more:
            data["_more_changes"] = True
        return data

    import json

    pages = [
        [
            change(1, "2026-12-01 10:00:05.000000000"),
            change(2, "2026-12-01 10:00:09.000000000", more=True),
        ],
        [change(3, "2026-12-01 10:00:07.000000000")],
    ]
    route = respx.get("https://g.test/changes/").mock(
        side_effect=[httpx.Response(200, text=")]}'\n" + json.dumps(p)) for p in pages]
    )
    seen = []
    start = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
    poller = Poller(
        lambda: GerritClient("https://g.test"),
        seen.append,
        lookback=timedelta(0),
        now=lambda: start,
    )
    assert await poller.poll_once() == 3
    assert [e.change_number for e in seen] == [1, 2, 3]
    first_query = route.calls[0].request.url.params
    assert first_query["q"] == 'status:open after:"2026-12-01 09:59:55"'
    assert route.calls[1].request.url.params["S"] == "2"
    assert poller.watermark == datetime(2026, 12, 1, 10, 0, 9, tzinfo=UTC)


async def test_continuous_events_cannot_postpone_a_run_forever():
    calls = []

    async def handler(change, reasons):
        calls.append(len(reasons))

    scheduler = Scheduler(debounce_s=0.05, max_concurrency=1, handler=handler, max_wait_s=0.15)
    for _ in range(12):  # an event every 20 ms, each inside the debounce window
        scheduler.notify(3, "poll")
        await asyncio.sleep(0.02)
    assert calls and calls[0] >= 6
    await scheduler.close()


@respx.mock
async def test_poller_reports_a_change_again_only_after_it_changed():
    import json

    def page(updated):
        change = {
            "id": "p~main~I1",
            "project": "p",
            "branch": "main",
            "change_id": "I1",
            "status": "NEW",
            "_number": 1,
            "owner": {"_account_id": 1},
            "updated": updated,
        }
        return httpx.Response(200, text=")]}'\n" + json.dumps([change]))

    respx.get("https://g.test/changes/").mock(
        side_effect=[
            page("2026-12-01 10:00:05.0"),
            page("2026-12-01 10:00:05.0"),
            page("2026-12-01 10:00:08.0"),
        ]
    )
    seen = []
    poller = Poller(
        lambda: GerritClient("https://g.test"),
        seen.append,
        lookback=timedelta(0),
        now=lambda: datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC),
    )
    assert [await poller.poll_once() for _ in range(3)] == [1, 0, 1]
    assert len(seen) == 2


async def test_handler_failures_are_retried_a_bounded_number_of_times():
    calls = []

    async def handler(change, reasons):
        calls.append(list(reasons))
        raise RuntimeError("gerrit down")

    scheduler = Scheduler(
        debounce_s=0.01, max_concurrency=1, handler=handler, max_retries=2, retry_backoff_s=0.01
    )
    scheduler.notify(4, "x")
    await asyncio.sleep(0.3)
    assert calls == [["x"], ["x"], ["x"]]
    assert scheduler.pending == scheduler.running == 0


async def test_slow_aegra_runs_are_cancelled_and_count_as_failures():
    from gerrit_reviewer.dispatcher.service import AegraReviewRunner, ReviewTimeout
    from gerrit_reviewer.planner import Decision
    from tests.factories import change

    cancelled = []

    class SlowRunner:
        async def is_busy(self, thread_id):
            return False

        async def start(self, **kwargs):
            return "thread", "run"

        async def wait(self, thread_id, run_id):
            await asyncio.sleep(10)

        async def cancel(self, thread_id, run_id):
            cancelled.append(run_id)

    runner = AegraReviewRunner(SlowRunner(), "gerrit.test", run_timeout_s=0.05)
    decision = Decision(action="first_review", reason="r", patch_set=1)
    with pytest.raises(ReviewTimeout):
        await runner.review(change(), decision, ["x"])
    assert cancelled == ["run"]


async def test_failed_aegra_runs_raise():
    from gerrit_reviewer.dispatcher.aegra_client import AegraRunFailed, AegraRunner

    class Runs:
        async def join(self, thread_id, run_id):
            return {"__error__": {"error": "APIConnectionError", "message": "LLM unreachable"}}

    runner = AegraRunner.__new__(AegraRunner)
    runner._client = type("Client", (), {"runs": Runs()})()
    with pytest.raises(AegraRunFailed, match="LLM unreachable"):
        await runner.wait("thread", "run")
