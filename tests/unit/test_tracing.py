from gerrit_reviewer.agent.graph import Deps, build_graph
from gerrit_reviewer.config import Settings, TracingSettings
from gerrit_reviewer.dispatcher.aegra_client import thread_id_for
from gerrit_reviewer.evaluation import EvalCase, Expectations, ExpectedFinding, run_eval
from gerrit_reviewer.tracing import flush, record_outcome, review_run
from tests.factories import ScriptedChatModel, tool_call
from tests.unit.test_graph import SNAP, replay_input, submit

TRACED = Settings(tracing=TracingSettings(langfuse=True))


def script():
    read = tool_call("read_file", {"path": "src/a.c", "start_line": 1, "end_line": 2}, "r")
    return ScriptedChatModel(responses=[read, tool_call("submit_review", submit(20), "s")])


async def test_a_review_is_one_trace_in_the_session_of_its_change(langfuse):
    deps = Deps(settings=TRACED, gerrit=None, chat_model=script)
    run = review_run(TRACED, host="gerrit.test", change=42, project="proj", trigger="poll:poll")
    state = await build_graph(lambda _cfg: deps).ainvoke(replay_input(), run.config)
    record_outcome(TRACED, run.run_id, state)
    flush(TRACED)

    (trace_id,) = langfuse.traces()
    assert trace_id == run.run_id
    spans = {span["span_id"]: span for span in langfuse.spans}
    named = {span["name"]: span for span in spans.values()}
    review = named["review"]["span_id"]
    assert spans[named["read_file"]["parent_span_id"]]["span_id"] == review
    assert sum(span["name"] == "ScriptedChatModel" for span in spans.values()) == 2
    root = named["gerrit_review"]["attributes"]
    assert root["session.id"] == thread_id_for("gerrit.test", 42)
    assert root["langfuse.trace.name"] == "gerrit_review"
    assert root["langfuse.trace.metadata.change"] == "42"
    assert root["langfuse.trace.metadata.trigger"] == '"poll:poll"'
    scores = {(s["name"], s["value"]) for s in langfuse.scores if s["traceId"] == run.run_id}
    assert scores == {
        ("review_status", "reviewed"),
        ("review_vote", -1.0),
        ("submit_attempts", 1.0),
        ("tool_calls", 1.0),
        ("new_comments", 1.0),
        ("thread_actions", 0.0),
    }


async def test_an_evaluation_is_a_langfuse_experiment(langfuse):
    case = EvalCase(
        name="null-check",
        split="eval",
        snapshot=SNAP,
        expect=Expectations(findings=[ExpectedFinding(path="src/a.c", lines=(20, 20))], vote=-1),
    )
    report = await run_eval([case], TRACED, split="eval", chat_model=script)

    assert report.experiment and report.cases[0].found_findings == 1
    (trace_id,) = langfuse.traces()
    names = {span["name"] for span in langfuse.spans}
    assert {"experiment-item-run", "gerrit_review", "read_file"} <= names
    case_scores = {(s["name"], s["value"]) for s in langfuse.scores if s.get("traceId") == trace_id}
    assert {("finding_recall", 1.0), ("vote_match", 1.0), ("valid", 1.0)} <= case_scores
    run_scores = {s["name"] for s in langfuse.scores if not s.get("traceId")}
    assert {"finding_recall", "valid_rate", "vote_accuracy"} <= run_scores
