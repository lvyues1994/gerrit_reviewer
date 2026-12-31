"""The review graph served by Aegra, driven through the LangGraph SDK like the dispatcher does."""

from __future__ import annotations

import asyncio
import json
import os

import pytest

from gerrit_reviewer.config import TracingSettings
from gerrit_reviewer.dispatcher.aegra_client import AegraRunner, thread_id_for
from gerrit_reviewer.dispatcher.service import AegraReviewRunner
from gerrit_reviewer.planner import Decision
from gerrit_reviewer.tracing import flush
from tests.fake_langfuse import PUBLIC_KEY, SECRET_KEY
from tests.fake_openai import FakeOpenAI
from tests.integration.aegra_server import aegra_available, start_aegra
from tests.integration.test_review_flow import COMMENT_C, change_under_review
from tests.integration.world import all_comments, get_change, make_world

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not aegra_available(), reason="needs $AEGRA_VENV with aegra-cli and pgserver"
    ),
]


def please_fix(body):
    return {"tool_calls": [("submit_review", {"summary": "Please fix.", "comments": [COMMENT_C]})]}


def aegra_env(world, llm_url):
    return {
        "GERRIT_REVIEWER_GERRIT__URL": world.url,
        "GERRIT_REVIEWER_GERRIT__USERNAME": world.bot.username,
        "GERRIT_REVIEWER_GERRIT__HTTP_PASSWORD": world.bot.password,
        "GERRIT_REVIEWER_POLICY__PROJECTS": json.dumps([world.project]),
        "GERRIT_REVIEWER_LLM__BASE_URL": llm_url,
        "GERRIT_REVIEWER_LLM__MODEL": "fake-model",
        "GERRIT_REVIEWER_LLM__API_KEY": "test",
    }


async def test_runs_on_aegra_keep_a_ledger_per_change(gerrit_server):
    world = await make_world(gerrit_server.url)
    number = await change_under_review(world)
    fake = FakeOpenAI(please_fix)
    aegra = start_aegra(aegra_env(world, fake.start()))
    try:
        runner = AegraRunner(aegra.url, "gerrit_review")
        host = world.url.split("//", 1)[1]
        request = {"change": number, "publish": True, "trigger": "test"}
        thread_id, run_id = await runner.start(
            host=host, change_number=number, project=world.project, request=request
        )
        assert thread_id == thread_id_for(host, number)
        first = await runner.wait(thread_id, run_id)
        assert first["status"] == "published", (first.get("error"), aegra.log_tail())
        assert not await runner.is_busy(thread_id)
        assert [entry["patch_set"] for entry in first["ledger"]] == [2]

        (body,) = fake.requests
        assert {t["function"]["name"] for t in body["tools"]} == {"submit_review", "read_file"}
        assert 'Modifying "src/a.c"' in body["messages"][1]["content"]
        bot = [
            c
            for c in await all_comments(world.url, world.admin, number)
            if c.author.account_id == world.bot.account_id
        ]
        assert [(c.line, c.unresolved) for c in bot] == [(40, True)]

        _, second_run = await runner.start(
            host=host, change_number=number, project=world.project, request=request
        )
        second = await runner.wait(thread_id, second_run)
        assert second["status"] == "skipped"
        assert second["submission"] is None
        assert [entry["patch_set"] for entry in second["ledger"]] == [2]
        assert second["run_id"] != first["run_id"]
        assert len(fake.requests) == 1
    finally:
        aegra.stop()
        fake.stop()


async def test_aegra_runs_reach_langfuse_with_the_dispatchers_scores(gerrit_server, langfuse):
    world = await make_world(gerrit_server.url)
    number = await change_under_review(world)
    fake = FakeOpenAI(please_fix)
    aegra = start_aegra(
        {
            **aegra_env(world, fake.start()),
            "OTEL_TARGETS": "LANGFUSE",
            "LANGFUSE_BASE_URL": os.environ["LANGFUSE_BASE_URL"],
            "LANGFUSE_PUBLIC_KEY": PUBLIC_KEY,
            "LANGFUSE_SECRET_KEY": SECRET_KEY,
        }
    )
    try:
        host = world.url.split("//", 1)[1]
        settings = world.bot_settings().model_copy(
            update={"tracing": TracingSettings(langfuse=True)}
        )
        runner = AegraReviewRunner(AegraRunner(aegra.url, "gerrit_review"), host, settings=settings)
        change = await get_change(world.url, world.admin, number)
        decision = Decision(action="first_review", reason="new", patch_set=2)
        assert await runner.review(change, decision, ["stream:patchset-created"]) == "published"
        flush(settings)

        (trace_id,) = {s["traceId"] for s in langfuse.scores}
        assert ("review_status", "published") in {(s["name"], s["value"]) for s in langfuse.scores}
        for _ in range(60):
            spans = langfuse.traces().get(trace_id, [])
            if any(span["name"] == "ChatOpenAI" for span in spans):
                break
            await asyncio.sleep(0.5)
        root = next(span for span in spans if not span["parent_span_id"])
        attributes = root["attributes"]
        assert attributes["langfuse.session.id"] == thread_id_for(host, number)
        assert attributes["langfuse.trace.name"] == "gerrit_review"
        assert attributes["langfuse.trace.metadata.change"] == number
        assert attributes["langfuse.trace.metadata.review_kind"] == "first_review"
        assert attributes["langfuse.trace.metadata.patch_set"] == 2
        assert {span["name"] for span in spans} >= {"load", "review", "publish", "ChatOpenAI"}
        # The dispatcher's API calls are not traces of their own.
        assert not [s for s in langfuse.spans if "http.request.method" in s["attributes"]]
        assert not langfuse.rejected
    finally:
        aegra.stop()
        fake.stop()
