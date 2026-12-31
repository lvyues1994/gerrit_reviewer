"""The review graph served by Aegra, driven through the LangGraph SDK like the dispatcher does."""

from __future__ import annotations

import json

import pytest

from gerrit_reviewer.dispatcher.aegra_client import AegraRunner, thread_id_for
from tests.fake_openai import FakeOpenAI
from tests.integration.aegra_server import aegra_available, start_aegra
from tests.integration.test_review_flow import COMMENT_C, change_under_review
from tests.integration.world import all_comments, make_world

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not aegra_available(), reason="needs $AEGRA_VENV with aegra-cli and pgserver"
    ),
]


async def test_runs_on_aegra_keep_a_ledger_per_change(gerrit_server):
    world = await make_world(gerrit_server.url)
    number = await change_under_review(world)
    fake = FakeOpenAI(
        lambda body: {
            "tool_calls": [("submit_review", {"summary": "Please fix.", "comments": [COMMENT_C]})]
        }
    )
    llm_url = fake.start()
    aegra = start_aegra(
        {
            "GERRIT_REVIEWER_GERRIT__URL": world.url,
            "GERRIT_REVIEWER_GERRIT__USERNAME": world.bot.username,
            "GERRIT_REVIEWER_GERRIT__HTTP_PASSWORD": world.bot.password,
            "GERRIT_REVIEWER_POLICY__PROJECTS": json.dumps([world.project]),
            "GERRIT_REVIEWER_LLM__BASE_URL": llm_url,
            "GERRIT_REVIEWER_LLM__MODEL": "fake-model",
            "GERRIT_REVIEWER_LLM__API_KEY": "test",
        }
    )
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
