"""Langfuse tracing: one trace per review, one session per change.

Reviews that run in this process (the CLI, the in-process dispatcher, evaluation) are traced
through Langfuse's LangChain callback; reviews on Aegra are traced by Aegra itself
(``OTEL_TARGETS=LANGFUSE``). Either way the trace id is the review's run id, which is also in the
tag of its Gerrit message; the session is the change's Aegra thread id; and the metadata uses the
keys the dispatcher gives Aegra runs (change, project, patch_set, review_kind, trigger).

Credentials come from ``LANGFUSE_PUBLIC_KEY``, ``LANGFUSE_SECRET_KEY`` and ``LANGFUSE_BASE_URL``.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from langchain_core.runnables import RunnableConfig

from gerrit_reviewer.config import Settings
from gerrit_reviewer.dispatcher.aegra_client import thread_id_for

log = logging.getLogger(__name__)

# Aegra names traces after the graph.
TRACE_NAME = "gerrit_review"
# Langfuse drops metadata values whose JSON encoding exceeds 200 characters.
MAX_METADATA_CHARS = 150


def trace_id_of_run(run_id: str) -> str:
    """The trace id of a run; Aegra derives it the same way (OTEL_TRACE_ID_FROM_RUN_ID)."""
    return uuid.UUID(run_id).hex


@dataclass(frozen=True)
class ReviewRun:
    config: RunnableConfig
    # Also the trace id.
    run_id: str


def review_run(
    settings: Settings,
    *,
    host: str,
    change: int | str,
    experiment: bool = False,
    **metadata: Any,
) -> ReviewRun:
    """How to run one review in this process: run id, metadata and the Langfuse callback.

    ``experiment`` puts the review into the current Langfuse span (an experiment item) instead
    of a trace of its own, and leaves it out of the change's session.
    """
    run_id = uuid.uuid4()
    meta: dict[str, Any] = {"run_id": run_id.hex, "change": change}
    for key, value in metadata.items():
        if isinstance(value, str) and len(value) > MAX_METADATA_CHARS:
            value = value[: MAX_METADATA_CHARS - 3] + "..."
        if value is not None:
            meta[key] = value
    config = RunnableConfig(run_id=run_id, run_name=TRACE_NAME, metadata=meta)
    run = ReviewRun(config, run_id.hex)
    if not settings.tracing.langfuse:
        return run
    from langfuse.langchain import CallbackHandler

    if experiment:
        config["callbacks"] = [CallbackHandler()]
        return run
    meta["langfuse_trace_name"] = TRACE_NAME
    if str(change).isdigit():
        meta["langfuse_session_id"] = thread_id_for(host, int(change))
    config["callbacks"] = [CallbackHandler(trace_context={"trace_id": run_id.hex})]
    return run


def outcome_scores(state: Mapping[str, Any]) -> dict[str, float | str]:
    """What a finished review did, as Langfuse scores."""
    scores: dict[str, float | str] = {"review_status": str(state.get("status") or "unknown")}
    vote = (state.get("plan") or {}).get("vote")
    if vote is not None:
        scores["review_vote"] = float(vote)
    loop = state.get("loop") or {}
    if loop:
        scores["submit_attempts"] = float(loop.get("submit_attempts", 0))
        scores["tool_calls"] = float(loop.get("tool_calls", 0))
    submission = state.get("submission")
    if submission:
        scores["new_comments"] = float(len(submission.get("comments") or []))
        scores["thread_actions"] = float(len(submission.get("thread_actions") or []))
    return scores


def record_outcome(settings: Settings, trace_id: str, state: Mapping[str, Any]) -> None:
    """Attach a finished review's outcome to its trace; nothing unless tracing is on.

    The review is done by then, so a failure here is logged rather than failing the run.
    """
    if not settings.tracing.langfuse:
        return
    try:
        from langfuse import get_client

        client = get_client()
        for name, value in outcome_scores(state).items():
            if isinstance(value, str):
                client.create_score(name=name, value=value, trace_id=trace_id)
            else:
                client.create_score(name=name, value=value, trace_id=trace_id)
    except Exception:
        log.warning("could not send the outcome scores of trace %s", trace_id, exc_info=True)


def flush(settings: Settings) -> None:
    """Send what is buffered; commands that exit right after a review call this."""
    if settings.tracing.langfuse:
        from langfuse import get_client

        get_client().flush()
