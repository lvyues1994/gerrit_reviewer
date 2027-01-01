import json

from typer.testing import CliRunner

from gerrit_reviewer.cli import app
from gerrit_reviewer.config import Settings
from gerrit_reviewer.evaluation import EvalCase, Expectations, ExpectedFinding, load_cases, run_eval
from tests.factories import ScriptedChatModel, tool_call
from tests.unit.test_graph import SNAP


def case(name, split, findings, vote=None):
    return EvalCase(
        name=name,
        split=split,
        snapshot=SNAP,
        expect=Expectations(findings=[ExpectedFinding(**f) for f in findings], vote=vote),
    )


async def test_scores_findings_votes_and_validity():
    cases = [
        case(
            "hit",
            "eval",
            [{"path": "src/a.c", "lines": (20, 21)}, {"path": "src/a.c", "lines": (5, 5)}],
            vote=-1,
        ),
        case("miss", "eval", [], vote=1),
    ]
    responses = [
        tool_call(
            "submit_review",
            {
                "summary": "s",
                "comments": [
                    {"path": "src/a.c", "line": 21, "message": "m", "requires_action": True},
                    {"path": "src/a.c", "line": 24, "message": "extra", "requires_action": False},
                ],
            },
            "a",
        ),
        tool_call(
            "submit_review",
            {
                "summary": "s",
                "comments": [
                    {"path": "src/a.c", "line": 99, "message": "m", "requires_action": False}
                ],
            },
            "b",
        ),
        tool_call("submit_review", {"summary": "ok", "comments": []}, "c"),
    ]
    model = ScriptedChatModel(responses=responses)
    report = await run_eval(cases, Settings(), split="eval", chat_model=lambda: model)
    hit, miss = report.cases
    assert (hit.found_findings, hit.expected_findings, hit.unexpected_comments, hit.vote_match) == (
        1,
        2,
        1,
        True,
    )
    assert hit.first_try and not miss.first_try and miss.submit_attempts == 2
    assert miss.vote == 1 and miss.vote_match
    assert report.summary["finding_recall"] == 0.5
    assert report.summary["first_try_rate"] == 0.5
    assert report.summary["vote_accuracy"] == 1.0


def test_cases_are_filtered_by_split(tmp_path):
    runner = CliRunner()
    snapshot = tmp_path / "snap.json"
    snapshot.write_text(SNAP.model_dump_json(by_alias=True))
    for name, split in (("a", "eval"), ("b", "test")):
        result = runner.invoke(
            app,
            [
                "eval-case",
                str(snapshot),
                "--name",
                name,
                "--split",
                split,
                "--out",
                str(tmp_path / "cases" / f"{name}.json"),
            ],
        )
        assert result.exit_code == 0, result.output
    assert [c.name for c in load_cases(tmp_path / "cases", "eval")] == ["a"]
    assert [c.name for c in load_cases(tmp_path / "cases", "all")] == ["a", "b"]
    data = json.loads((tmp_path / "cases" / "b.json").read_text())
    assert data["expect"] == {"findings": [], "thread_states": {}, "vote": None}
