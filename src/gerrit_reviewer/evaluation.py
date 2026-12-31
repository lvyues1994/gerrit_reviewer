"""Offline evaluation: replay labeled snapshots with a model and prompt version, then score.

Each case file holds a snapshot and what a good review contains. Tune prompts only on the
``eval`` split; the ``test`` split stays held out as an honest measure. Keep near-identical
changes in the same split so tuning on one cannot leak into the other.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from langchain_core.language_models import BaseChatModel
from pydantic import BaseModel, Field

from gerrit_reviewer.config import Settings
from gerrit_reviewer.gerrit.snapshot import ChangeSnapshot
from gerrit_reviewer.planner import ReviewKind

Split = Literal["eval", "test"]
LINE_TOLERANCE = 2


class ExpectedFinding(BaseModel):
    path: str
    # Inclusive range in which a comment about this problem may be anchored.
    lines: tuple[int, int]
    requires_action: bool | None = None
    note: str = ""


class Expectations(BaseModel):
    findings: list[ExpectedFinding] = Field(default_factory=list)
    # Expected final state of the bot's own discussions (follow-up cases).
    thread_states: dict[str, Literal["resolved", "unresolved"]] = Field(default_factory=dict)
    vote: int | None = None


class EvalCase(BaseModel):
    name: str
    split: Split
    snapshot: ChangeSnapshot
    expect: Expectations = Field(default_factory=Expectations)
    force: ReviewKind | None = None


class CaseResult(BaseModel):
    name: str
    split: Split
    status: str | None
    error: str | None = None
    valid: bool
    first_try: bool
    submit_attempts: int = 0
    tool_calls: int = 0
    turns: int = 0
    expected_findings: int = 0
    found_findings: int = 0
    reported_comments: int = 0
    unexpected_comments: int = 0
    thread_checks: int = 0
    thread_matches: int = 0
    vote: int | None = None
    vote_match: bool | None = None


class Report(BaseModel):
    model: str
    prompt_version: str
    split: str
    cases: list[CaseResult]
    summary: dict[str, float | int | None]


def load_cases(directory: Path, split: Split | Literal["all"]) -> list[EvalCase]:
    cases = []
    for path in sorted(directory.glob("*.json")):
        case = EvalCase.model_validate(json.loads(path.read_text(encoding="utf-8")))
        if split == "all" or case.split == split:
            cases.append(case)
    return cases


def _matches(comment: dict[str, Any], finding: ExpectedFinding) -> bool:
    if comment.get("path") != finding.path or comment.get("line") is None:
        return False
    first, last = finding.lines
    start = comment.get("start_line") or comment["line"]
    return start <= last + LINE_TOLERANCE and comment["line"] >= first - LINE_TOLERANCE


def score(case: EvalCase, state: dict[str, Any]) -> CaseResult:
    loop = state.get("loop") or {}
    submission = state.get("submission") or {}
    comments = submission.get("comments", [])
    findings = case.expect.findings
    found = sum(1 for f in findings if any(_matches(c, f) for c in comments))
    unexpected = sum(
        1
        for c in comments
        if c.get("path") != "/PATCHSET_LEVEL" and not any(_matches(c, f) for f in findings)
    )
    actions = {a["thread_id"]: a["state"] for a in submission.get("thread_actions", [])}
    thread_matches = sum(
        1
        for thread_id, expected in case.expect.thread_states.items()
        if actions.get(thread_id) == expected
    )
    vote = (state.get("plan") or {}).get("vote")
    return CaseResult(
        name=case.name,
        split=case.split,
        status=state.get("status"),
        error=state.get("error"),
        valid=bool(submission),
        first_try=bool(submission) and loop.get("submit_attempts") == 1,
        submit_attempts=loop.get("submit_attempts", 0),
        tool_calls=loop.get("tool_calls", 0),
        turns=loop.get("turns", 0),
        expected_findings=len(findings),
        found_findings=found,
        reported_comments=len(comments),
        unexpected_comments=unexpected,
        thread_checks=len(case.expect.thread_states),
        thread_matches=thread_matches,
        vote=vote,
        vote_match=None if case.expect.vote is None else vote == case.expect.vote,
    )


def _ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 3) if denominator else None


def summarize(results: list[CaseResult]) -> dict[str, float | int | None]:
    votes = [r.vote_match for r in results if r.vote_match is not None]
    return {
        "cases": len(results),
        "valid_rate": _ratio(sum(r.valid for r in results), len(results)),
        "first_try_rate": _ratio(sum(r.first_try for r in results), len(results)),
        "finding_recall": _ratio(
            sum(r.found_findings for r in results), sum(r.expected_findings for r in results)
        ),
        "unexpected_comment_rate": _ratio(
            sum(r.unexpected_comments for r in results), sum(r.reported_comments for r in results)
        ),
        "thread_accuracy": _ratio(
            sum(r.thread_matches for r in results), sum(r.thread_checks for r in results)
        ),
        "vote_accuracy": _ratio(sum(votes), len(votes)),
        "mean_tool_calls": _ratio(sum(r.tool_calls for r in results), len(results)),
    }


async def run_eval(
    cases: list[EvalCase],
    settings: Settings,
    *,
    split: str,
    chat_model: Callable[[], BaseChatModel] | None = None,
) -> Report:
    """Review every case offline (no Gerrit access, nothing is published)."""
    from gerrit_reviewer.agent.graph import build_graph, deps_from_settings

    deps = deps_from_settings(settings, offline=True)
    if chat_model is not None:
        deps.chat_model = chat_model
    graph = build_graph(lambda _cfg: deps)
    results = []
    for case in cases:
        request = {
            "change": case.snapshot.change.number,
            "snapshot_input": case.snapshot.model_dump(mode="json", by_alias=True),
            "force": case.force,
            "trigger": f"eval:{case.name}",
        }
        state = await graph.ainvoke({"request": request})
        results.append(score(case, state))
    return Report(
        model=settings.llm.model,
        prompt_version=settings.prompt_version,
        split=split,
        cases=results,
        summary=summarize(results),
    )
