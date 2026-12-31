import json

import httpx
import respx

from gerrit_reviewer.gerrit.client import GerritClient
from gerrit_reviewer.gerrit.models import CommentInput, ReviewInput
from gerrit_reviewer.publish.mapper import DraftOp, GerritReviewPlan
from gerrit_reviewer.publish.publisher import publish_plan

BASE = "https://gerrit.example.com/a"
TAG = "ai-review~review~r1"


def change_json(current_ps: int, messages: list[dict]) -> str:
    body = {
        "id": "p~main~I1",
        "project": "p",
        "branch": "main",
        "change_id": "I1",
        "status": "NEW",
        "_number": 42,
        "owner": {"_account_id": 7},
        "current_revision": f"sha{current_ps}",
        "revisions": {f"sha{current_ps}": {"_number": current_ps}},
        "messages": messages,
    }
    return ")]}'\n" + json.dumps(body)


def plan(**extra) -> GerritReviewPlan:
    return GerritReviewPlan(
        change_number=42,
        patch_set=2,
        run_id="r1",
        kind="review",
        review=ReviewInput(message="m", tag=TAG, drafts="PUBLISH_ALL_REVISIONS"),
        drafts=[
            DraftOp(
                patch_set=1,
                comment=CommentInput(path="a.c", line=3, in_reply_to="c1", message="Done"),
            )
        ],
        **extra,
    )


@respx.mock
async def test_publishes_once_and_cleans_leftover_drafts():
    respx.get(f"{BASE}/changes/42").mock(
        side_effect=[
            httpx.Response(200, text=change_json(2, [])),
            httpx.Response(
                200,
                text=change_json(2, [{"id": "m9", "date": "2026-12-01 10:00:00.0", "tag": TAG}]),
            ),
        ]
    )
    respx.get(f"{BASE}/changes/42/drafts").mock(
        return_value=httpx.Response(
            200, text=')]}\'\n{"a.c":[{"id":"old","patch_set":1,"line":1,"updated":"t"}]}'
        )
    )
    delete = respx.delete(f"{BASE}/changes/42/revisions/1/drafts/old").mock(
        return_value=httpx.Response(204)
    )
    create = respx.put(f"{BASE}/changes/42/revisions/1/drafts").mock(
        return_value=httpx.Response(200, text=')]}\'\n{"id":"d1","updated":"t"}')
    )
    review = respx.post(f"{BASE}/changes/42/revisions/2/review").mock(
        return_value=httpx.Response(200, text=")]}'\n{}")
    )
    respx.get(f"{BASE}/changes/42/comments").mock(
        return_value=httpx.Response(
            200,
            text=')]}\'\n{"a.c":[{"id":"n1","updated":"t","change_message_id":"m9"},'
            '{"id":"x","updated":"t","change_message_id":"m1"}]}',
        )
    )
    async with GerritClient("https://gerrit.example.com", "bot", "pw") as client:
        result = await publish_plan(client, plan())
    assert (result.status, result.message_id, result.comment_ids) == ("published", "m9", ["n1"])
    assert delete.called and create.called and review.called
    assert json.loads(review.calls.last.request.content) == {
        "message": "m",
        "tag": TAG,
        "drafts": "PUBLISH_ALL_REVISIONS",
    }


@respx.mock
async def test_already_published_run_is_not_posted_again():
    respx.get(f"{BASE}/changes/42").mock(
        return_value=httpx.Response(
            200, text=change_json(2, [{"id": "m9", "date": "2026-12-01 10:00:00.0", "tag": TAG}])
        )
    )
    respx.get(f"{BASE}/changes/42/comments").mock(return_value=httpx.Response(200, text=")]}'\n{}"))
    review = respx.post(f"{BASE}/changes/42/revisions/2/review")
    async with GerritClient("https://gerrit.example.com", "bot", "pw") as client:
        result = await publish_plan(client, plan())
    assert result.status == "already_published" and result.message_id == "m9"
    assert not review.called


@respx.mock
async def test_stale_patch_set_is_not_published():
    respx.get(f"{BASE}/changes/42").mock(return_value=httpx.Response(200, text=change_json(3, [])))
    review = respx.post(f"{BASE}/changes/42/revisions/2/review")
    async with GerritClient("https://gerrit.example.com", "bot", "pw") as client:
        result = await publish_plan(client, plan())
    assert result.status == "stale" and "patch set 3" in result.detail
    assert not review.called
