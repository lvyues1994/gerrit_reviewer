"""End-to-end review flows against a private Gerrit (run with ``pytest -m integration``)."""

from __future__ import annotations

import pytest

from gerrit_reviewer.agent.graph import Deps, build_graph
from gerrit_reviewer.diffmodel.threads import build_threads
from gerrit_reviewer.gerrit.models import comments_by_path
from gerrit_reviewer.publish.mapper import GerritReviewPlan
from gerrit_reviewer.publish.publisher import publish_plan
from gerrit_reviewer.runtime import make_gerrit_client
from tests.factories import ScriptedChatModel, tool_call
from tests.integration.world import (
    all_comments,
    apply_fix_and_read,
    change_detail,
    create_change,
    edit_and_publish,
    make_world,
    merge,
    owner_reply,
    vote_of,
)

pytestmark = pytest.mark.integration

BASE_LINES = [f"int v{i} = {i};" for i in range(1, 61)]
BASE_LINES[19] = 'const char *s = "中文😀";'
PS2_LINES = list(BASE_LINES)
PS2_LINES[19] = 'const char *s = "中文😀!";'
PS2_LINES[40] = "int v41 = 41 + 1;"
PS2_LINES[58] = "int v59 = 59 * 2;"
# Neither version ends with a newline.
BASE = "\n".join(BASE_LINES)
PS2 = "\n".join(PS2_LINES)

FIX_A = 'int v19 = safe(19);\nconst char *s = "✓ ok";'
COMMENT_A = {
    "path": "src/a.c",
    "start_line": 19,
    "line": 20,
    "message": "Unsafe string handling.",
    "requires_action": True,
    "suggestion": FIX_A,
}
COMMENT_B = {
    "path": "src/a.c",
    "line": 60,
    "message": "Prefer last().",
    "requires_action": False,
    "suggestion": "int v60 = last();",
}
COMMENT_C = {
    "path": "src/a.c",
    "line": 40,
    "message": "v40 looks unused.",
    "requires_action": True,
    "suggestion": "",
}
PATCHSET_COMMENT = {
    "path": "/PATCHSET_LEVEL",
    "message": "Please add tests.",
    "requires_action": False,
}


def graph_for(world, model, **settings_args):
    settings = world.bot_settings(**settings_args)
    deps = Deps(
        settings=settings, gerrit=lambda: make_gerrit_client(settings), chat_model=lambda: model
    )
    return build_graph(lambda _cfg: deps)


async def change_under_review(world) -> int:
    base = await create_change(world.url, world.admin, world.project, "Add base", {"src/a.c": BASE})
    await merge(world.url, world.admin, base)
    return await create_change(
        world.url, world.owner, world.project, "Tweak values", {"src/a.c": PS2}
    )


async def bot_comments(world, number):
    return [
        c
        for c in await all_comments(world.url, world.admin, number)
        if c.author and c.author.account_id == world.bot.account_id
    ]


async def test_first_review_lands_on_exact_lines_with_applicable_fixes(gerrit_server):
    world = await make_world(gerrit_server.url)
    number = await change_under_review(world)
    submission = {
        "summary": "Two problems need a fix.",
        "comments": [COMMENT_A, COMMENT_B, COMMENT_C, PATCHSET_COMMENT],
    }
    model = ScriptedChatModel(responses=[tool_call("submit_review", submission, "t1")])
    # The bot cannot read server experiments; the admin confirmed the fix-suggestion one.
    graph = graph_for(world, model, fix_suggestions=True)
    state = await graph.ainvoke({"request": {"change": number, "publish": True}})
    assert state["status"] == "published", state.get("error")
    assert (state["decision"]["action"], state["decision"]["patch_set"]) == ("first_review", 2)

    comments = {(c.path, c.line): c for c in await bot_comments(world, number)}
    a = comments[("src/a.c", 20)]
    assert a.range is not None and (a.range.start_line, a.range.end_line) == (19, 20)
    assert a.unresolved and comments[("src/a.c", 40)].unresolved
    assert comments[("src/a.c", 60)].unresolved is False
    assert comments[("/PATCHSET_LEVEL", None)].message == "Please add tests."

    async def applied(comment):
        assert comment.fix_suggestions, "fix suggestion missing"
        fix_id = comment.fix_suggestions[0].fix_id
        return await apply_fix_and_read(world.url, world.owner, number, 2, fix_id, "src/a.c")

    lines = PS2_LINES
    assert await applied(a) == "\n".join(lines[:18] + FIX_A.split("\n") + lines[20:])
    assert await applied(comments[("src/a.c", 60)]) == "\n".join([*lines[:59], "int v60 = last();"])
    assert await applied(comments[("src/a.c", 40)]) == "\n".join(lines[:39] + lines[40:])

    detail = await change_detail(world.url, world.admin, number)
    assert vote_of(detail, world.bot.account_id) == -1
    assert str(world.owner.account_id) in detail.get("attention_set", {})
    tags = [m.get("tag") or "" for m in detail["messages"]]
    assert sum(t.startswith("ai-review~review~") for t in tags) == 1

    count = len(await all_comments(world.url, world.admin, number))
    async with world.bot.client(world.url) as client:
        again = await publish_plan(client, GerritReviewPlan.model_validate(state["plan"]))
    assert again.status == "already_published"
    assert len(await all_comments(world.url, world.admin, number)) == count


async def test_plan_for_an_outdated_patch_set_is_not_published(gerrit_server):
    world = await make_world(gerrit_server.url)
    number = await change_under_review(world)
    model = ScriptedChatModel(
        responses=[tool_call("submit_review", {"summary": "s", "comments": [COMMENT_C]}, "t1")]
    )
    state = await graph_for(world, model).ainvoke({"request": {"change": number}})
    assert state["status"] == "reviewed"
    await edit_and_publish(world.url, world.owner, number, {"src/a.c": PS2 + "\nint more;"})
    async with world.bot.client(world.url) as client:
        result = await publish_plan(client, GerritReviewPlan.model_validate(state["plan"]))
    assert result.status == "stale"
    assert await bot_comments(world, number) == []


async def test_follow_up_conversation_converges_to_approval(gerrit_server):
    world = await make_world(gerrit_server.url)
    number = await change_under_review(world)
    first = {"summary": "Please fix.", "comments": [COMMENT_A, COMMENT_C]}
    graph = graph_for(world, ScriptedChatModel(responses=[tool_call("submit_review", first, "t1")]))
    assert (await graph.ainvoke({"request": {"change": number, "publish": True}}))[
        "status"
    ] == "published"
    by_line = {c.line: c for c in await bot_comments(world, number)}
    thread_a, thread_c = by_line[20], by_line[40]

    # The owner applies one suggestion in a new patch set and argues against the other.
    fixed = PS2_LINES[:18] + FIX_A.split("\n") + PS2_LINES[20:]
    await edit_and_publish(world.url, world.owner, number, {"src/a.c": "\n".join(fixed)})
    await owner_reply(
        world.url,
        world.owner,
        number,
        thread_c,
        thread_c,
        "v40 is still used by the tests.",
        unresolved=True,
    )

    seen: dict[str, str] = {}

    def follow_up(messages):
        seen["input"] = messages[1].content
        actions = [
            {"thread_id": thread_a.id, "state": "resolved", "reply": "Fixed, thanks."},
            {"thread_id": thread_c.id, "state": "resolved", "reply": "Fair enough."},
        ]
        return tool_call(
            "submit_review", {"summary": "Looks good now.", "thread_actions": actions}, "f1"
        )

    graph = graph_for(world, ScriptedChatModel(responses=[follow_up]))
    state = await graph.ainvoke({"request": {"change": number, "publish": True}})
    assert state["status"] == "published", state.get("error")
    assert (
        state["decision"]["action"],
        state["decision"]["anchor_patch_set"],
        state["decision"]["patch_set"],
    ) == ("follow_up", 2, 3)
    text = seen["input"]
    assert "Hunk (superseded)" in text and "Hunk (new)" in text
    assert f"-- from you (comment {thread_a.id}, line 20)" in text
    assert f"-- from {world.owner.name}\n    v40 is still used by the tests." in text

    async with world.admin.client(world.url) as client:
        raw = await client.list_comments(number)
    threads = {t.id: t for t in build_threads(raw, world.bot.account_id)}
    for root in (thread_a.id, thread_c.id):
        assert not threads[root].unresolved
        assert threads[root].last.author.account_id == world.bot.account_id
        assert threads[root].last.patch_set == 2
    assert threads[thread_a.id].last.in_reply_to == thread_a.id
    replies = [c for c in comments_by_path(raw) if c.in_reply_to == thread_c.id]
    assert threads[thread_c.id].last.in_reply_to == replies[0].id

    detail = await change_detail(world.url, world.admin, number)
    assert vote_of(detail, world.bot.account_id) == 1

    idle = await graph_for(world, ScriptedChatModel(responses=[])).ainvoke(
        {"request": {"change": number, "publish": True}}
    )
    assert (idle["status"], idle["decision"]["reason"]) == (
        "skipped",
        "nothing new since the last review",
    )


async def test_suggestions_default_to_text_when_the_experiment_is_unknown(gerrit_server):
    world = await make_world(gerrit_server.url)
    number = await change_under_review(world)
    model = ScriptedChatModel(
        responses=[tool_call("submit_review", {"summary": "s", "comments": [COMMENT_B]}, "t1")]
    )
    state = await graph_for(world, model).ainvoke({"request": {"change": number, "publish": True}})
    assert state["status"] == "published", state.get("error")
    (comment,) = await bot_comments(world, number)
    assert not comment.fix_suggestions
    assert (
        comment.message
        == "Prefer last().\n\nSuggested replacement for line 60:\n```\nint v60 = last();\n```"
    )
