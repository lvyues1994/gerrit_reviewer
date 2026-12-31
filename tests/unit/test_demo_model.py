from gerrit_reviewer.agent.graph import Deps, build_graph
from gerrit_reviewer.agent.llm import make_chat_model
from gerrit_reviewer.agent.schema import FollowUpSubmission, submit_tool_schema
from gerrit_reviewer.agent.tools import read_file_tool_schema
from gerrit_reviewer.agent.validate import validate_submission
from gerrit_reviewer.config import BudgetSettings, LLMSettings, Settings
from tests.acceptance.demo_model import respond, start_demo_model
from tests.factories import patch_set, snapshot
from tests.unit.test_agent import follow_up_ctx

OLD = "int a = 1;\nint b = 2;\n"
NEW = "int a = 1;   \n// TODO: remove\nint b = 2;\n"


async def test_demo_model_reviews_through_the_agent_loop():
    server, url = start_demo_model()
    try:
        settings = Settings(llm=LLMSettings(base_url=url, model="demo", api_key="x"))
        deps = Deps(
            settings=settings, gerrit=None, chat_model=lambda: make_chat_model(settings.llm)
        )
        snap = snapshot(patch_set(1, {"src/a.c": (OLD, NEW)}))
        request = {"change": 42, "snapshot_input": snap.model_dump(mode="json", by_alias=True)}
        state = await build_graph(lambda _cfg: deps).ainvoke({"request": request})
    finally:
        server.stop()
    assert state["status"] == "reviewed"
    assert state["loop"]["tool_calls"] == 1
    comments = state["submission"]["comments"]
    assert [(c["line"], c["requires_action"], c.get("suggestion")) for c in comments] == [
        (1, True, "int a = 1;"),
        (2, True, None),
    ]
    assert state["plan"]["vote"] == -1


def test_demo_model_follow_ups_pass_validation():
    ctx = follow_up_ctx()
    body = {
        "messages": [{"role": "user", "content": ctx.user_message}],
        "tools": [read_file_tool_schema(), submit_tool_schema(follow_up=True)],
    }
    name, args = respond(body)["tool_calls"][0]
    assert name == "submit_review"
    submission = FollowUpSubmission.model_validate(args)
    assert validate_submission(submission, ctx, BudgetSettings()) == []
    assert [(a.thread_id, a.state) for a in submission.thread_actions] == [("b1", "resolved")]
