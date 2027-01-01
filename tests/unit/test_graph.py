from gerrit_reviewer.agent.graph import Deps, build_graph
from gerrit_reviewer.config import BudgetSettings, Settings
from tests.factories import ScriptedChatModel, patch_set, snapshot, tool_call
from tests.unit.test_agent import NEW, OLD

SNAP = snapshot(patch_set(1, {"src/a.c": (OLD, NEW)}))


def offline_graph(model, settings=None):
    deps = Deps(settings=settings or Settings(), gerrit=None, chat_model=lambda: model)
    return build_graph(lambda _cfg: deps)


def replay_input(snap=SNAP):
    return {
        "request": {"change": 42, "snapshot_input": snap.model_dump(mode="json", by_alias=True)}
    }


def submit(line: int, **extra):
    comment = {"path": "src/a.c", "line": line, "message": "m", "requires_action": True, **extra}
    return {"summary": "Needs a fix", "comments": [comment]}


async def test_loop_recovers_from_an_invalid_submission():
    model = ScriptedChatModel(
        responses=[
            tool_call("read_file", {"path": "src/a.c", "start_line": 1, "end_line": 5}, "t1"),
            tool_call("submit_review", submit(30), "t2"),
            tool_call("submit_review", submit(3), "t3"),
        ]
    )
    state = await offline_graph(model).ainvoke(replay_input())
    assert state["status"] == "reviewed"
    assert {k: state["loop"][k] for k in ("turns", "submit_attempts", "tool_calls")} == {
        "turns": 3,
        "submit_attempts": 2,
        "tool_calls": 1,
    }
    # Line 3 became commentable because read_file showed it.
    assert state["plan"]["review"]["comments"]["src/a.c"][0]["line"] == 3
    feedback = [m for m in model.received[-1] if m.type == "tool"][-1].content
    assert feedback.startswith("The review was not accepted.")
    assert "line 30 is not shown with a number" in feedback
    system, user = model.received[0][0], model.received[0][1]
    assert "Write the summary, comments and replies in 中文." in system.content
    assert user.content.startswith("Change 42 in project proj, branch main, owned by Owner.")
    assert '\nModifying "src/a.c"\n@@ int v16 = 16;\n17 |int v17 = 17;' in user.content


async def test_text_reply_gets_a_nudge():
    model = ScriptedChatModel(
        responses=[
            tool_call("submit_review", submit(20), "t1").model_copy(update={"tool_calls": []}),
            tool_call("submit_review", submit(20), "t2"),
        ]
    )
    state = await offline_graph(model).ainvoke(replay_input())
    assert state["status"] == "reviewed"
    assert model.received[1][-1].content == "Deliver the review by calling submit_review."


async def test_attempt_budget_fails_the_run_without_a_plan():
    model = ScriptedChatModel(
        responses=[tool_call("submit_review", submit(99), f"t{i}") for i in range(3)]
    )
    state = await offline_graph(model).ainvoke(replay_input())
    assert state["status"] == "failed"
    assert state["error"] == "no valid submission after 3 attempts"
    assert state["plan"] is None


async def test_oversized_change_posts_a_notice_without_calling_the_model():
    model = ScriptedChatModel(responses=[])
    settings = Settings(budget=BudgetSettings(max_rendered_chars=100))
    state = await offline_graph(model, settings).ainvoke(replay_input())
    assert state["status"] == "too_large"
    assert state["plan"]["kind"] == "notice"
    assert state["plan"]["review"]["tag"].startswith("ai-review~notice~")
    assert "too large for an AI review" in state["plan"]["review"]["message"]
    assert model.received == []


async def test_follow_up_of_a_change_that_grew_too_large_posts_a_notice():
    model = ScriptedChatModel(responses=[])
    current = SNAP.current.model_copy(update={"diffs": {}, "too_large": "the change is huge"})
    snap = SNAP.model_copy(update={"current": current, "anchor": None})
    request = {**replay_input(snap)["request"], "force": "follow_up"}
    state = await offline_graph(model).ainvoke({"request": request})
    assert state["status"] == "too_large"
    assert "the change is huge" in state["plan"]["review"]["message"]
    assert model.received == []


async def test_per_run_state_is_reset_on_a_persistent_thread():
    from langgraph.checkpoint.memory import InMemorySaver

    model = ScriptedChatModel(responses=[tool_call("submit_review", submit(20), "t1")])
    graph = build_graph(
        lambda _cfg: Deps(settings=Settings(), gerrit=None, chat_model=lambda: model),
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "change-42"}}
    first = await graph.ainvoke(replay_input(), config)
    assert first["submission"] is not None
    # A second run that fails early must not expose the first run's results.
    second = await graph.ainvoke({"request": {"change": 42}}, config)
    assert second["status"] == "failed"
    assert second["submission"] is None and second["plan"] is None
    assert second["run_id"] != first["run_id"]


async def test_tool_budget_is_shared_and_reported_to_the_model():
    reads = [
        tool_call("read_file", {"path": "src/a.c", "start_line": n, "end_line": n}, f"r{n}")
        for n in (1, 2, 3)
    ]
    model = ScriptedChatModel(responses=[*reads, tool_call("submit_review", submit(20), "s")])
    settings = Settings(budget=BudgetSettings(max_tool_calls=2))
    state = await offline_graph(model, settings).ainvoke(replay_input())
    assert state["status"] == "reviewed" and state["loop"]["tool_calls"] == 2
    last_tool_reply = [m for m in model.received[-1] if m.type == "tool"][-1].content
    assert last_tool_reply.startswith("The tool budget of 2 calls is used up.")


async def test_repository_guidelines_reach_the_system_prompt():
    snap = SNAP.model_copy(update={"guidelines": "Every new function needs a unit test."})
    model = ScriptedChatModel(responses=[tool_call("submit_review", submit(20), "s")])
    await offline_graph(model).ainvoke(replay_input(snap))
    system = model.received[0][0].content
    assert "<guidelines>\nEvery new function needs a unit test.\n</guidelines>" in system


async def test_replayed_snapshot_is_never_published_or_sent_to_gerrit():
    from gerrit_reviewer.config import GerritSettings

    def no_gerrit():
        raise AssertionError("a replay must not reach Gerrit")

    model = ScriptedChatModel(
        responses=[
            tool_call("read_file", {"path": "src/a.c", "start_line": 1, "end_line": 2}, "r"),
            tool_call("submit_review", submit(20), "s"),
        ]
    )
    deps = Deps(
        settings=Settings(gerrit=GerritSettings(url="https://g.test")),
        gerrit=no_gerrit,
        chat_model=lambda: model,
    )
    request = {**replay_input()["request"], "publish": True}
    state = await build_graph(lambda _cfg: deps).ainvoke({"request": request})
    assert state["status"] == "reviewed"
    assert state["publish_result"] is None
