"""Offline evaluation: replay labeled snapshots with a model and prompt version, then score.

Each case file holds a snapshot and what a good review contains. Tune prompts only on the
``eval`` split; the ``test`` split stays held out as an honest measure. Keep near-identical
changes in the same split so tuning on one cannot leak into the other.

With tracing enabled, an evaluation is a Langfuse experiment: a trace per case with the case
metrics as scores, and the summary as scores of the run. Only case names and expectations go to
Langfuse as experiment items; the snapshots stay local (the traces show what the model saw).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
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
    # The Langfuse experiment run (URL, or id when the URL is unknown).
    experiment: str | None = None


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


def case_scores(result: CaseResult) -> dict[str, float]:
    """The metrics of one case, as Langfuse scores."""
    scores = {
        "valid": float(result.valid),
        "first_try": float(result.first_try),
        "unexpected_comments": float(result.unexpected_comments),
        "tool_calls": float(result.tool_calls),
    }
    if result.expected_findings:
        scores["finding_recall"] = result.found_findings / result.expected_findings
    if result.thread_checks:
        scores["thread_accuracy"] = result.thread_matches / result.thread_checks
    if result.vote_match is not None:
        scores["vote_match"] = float(result.vote_match)
    return scores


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


Reviewer = Callable[["EvalCase", bool], Awaitable[dict[str, Any]]]


async def run_eval(
    cases: list[EvalCase],
    settings: Settings,
    *,
    split: str,
    chat_model: Callable[[], BaseChatModel] | None = None,
) -> Report:
    """Review every case offline (no Gerrit access, nothing is published)."""
    from gerrit_reviewer.agent.graph import build_graph, deps_from_settings
    from gerrit_reviewer.tracing import review_run

    deps = deps_from_settings(settings, offline=True)
    if chat_model is not None:
        deps.chat_model = chat_model
    graph = build_graph(lambda _cfg: deps)

    async def review(case: EvalCase, in_experiment: bool) -> dict[str, Any]:
        snapshot = case.snapshot
        request = {
            "change": snapshot.change.number,
            "snapshot_input": snapshot.model_dump(mode="json", by_alias=True),
            "force": case.force,
            "trigger": f"eval:{case.name}",
        }
        run = review_run(
            settings,
            host=snapshot.state.host,
            change=snapshot.change.number,
            experiment=in_experiment,
            project=snapshot.change.project,
            trigger=f"eval:{case.name}",
        )
        return await graph.ainvoke({"request": request}, run.config)

    experiment = None
    if settings.tracing.langfuse:
        # run_experiment runs its own event loop, so it gets a thread of its own.
        results, experiment = await asyncio.to_thread(
            _langfuse_experiment, cases, settings, split, review
        )
    else:
        results = [score(case, await review(case, False)) for case in cases]
    return Report(
        model=settings.llm.model,
        prompt_version=settings.prompt_version,
        split=split,
        cases=results,
        summary=summarize(results),
        experiment=experiment,
    )


def _langfuse_experiment(
    cases: list[EvalCase], settings: Settings, split: str, review: Reviewer
) -> tuple[list[CaseResult], str | None]:
    from langfuse import Evaluation, get_client

    from gerrit_reviewer.tracing import TRACE_NAME

    by_name = {case.name: case for case in cases}
    results: dict[str, CaseResult] = {}

    async def task(*, item: Any, **_: Any) -> dict[str, Any]:
        case = by_name[item["input"]["case"]]
        try:
            state = await review(case, True)
        except Exception as err:
            results[case.name] = CaseResult(
                name=case.name,
                split=case.split,
                status="error",
                error=f"{type(err).__name__}: {err}",
                valid=False,
                first_try=False,
            )
            raise
        results[case.name] = score(case, state)
        submission = state.get("submission") or {}
        return {
            "status": state.get("status"),
            "comments": submission.get("comments", []),
            "thread_actions": submission.get("thread_actions", []),
            "vote": (state.get("plan") or {}).get("vote"),
        }

    def evaluate(*, input: Any, **_: Any) -> list[Evaluation]:
        result = results.get(input["case"])
        scores = case_scores(result) if result is not None else {}
        return [Evaluation(name=name, value=value) for name, value in scores.items()]

    def summary(**_: Any) -> list[Evaluation]:
        done = [results[case.name] for case in cases if case.name in results]
        return [
            Evaluation(name=name, value=value)
            for name, value in summarize(done).items()
            if value is not None
        ]

    client = get_client()
    started = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    outcome = client.run_experiment(
        name=f"{TRACE_NAME} {split}",
        run_name=f"{settings.llm.model} {settings.prompt_version} {started}",
        description="Offline replay of labeled Gerrit changes",
        data=[
            {
                "input": {"case": case.name},
                "expected_output": case.expect.model_dump(mode="json"),
                "metadata": {"split": case.split, "change": case.snapshot.change.number},
            }
            for case in cases
        ],
        task=task,
        evaluators=[evaluate],
        run_evaluators=[summary],
        max_concurrency=1,
        metadata={"model": settings.llm.model, "prompt_version": settings.prompt_version},
    )
    client.flush()
    ordered = [results[case.name] for case in cases if case.name in results]
    return ordered, outcome.experiment_url or outcome.experiment_id
