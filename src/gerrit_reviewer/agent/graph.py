"""The review workflow as a LangGraph state graph.

``start -> load -> review -> publish``. ``load`` fetches Gerrit state and asks the planner whether
to review; ``review`` renders the change, runs the model <-> tools loop and maps the accepted
submission to a GerritReviewPlan; ``publish`` (only when requested) posts it idempotently.

State has two layers: ``ledger`` accumulates across runs on the same thread (one thread per
change on Aegra); every other key is reset by ``start`` so each run sees a fresh context.
"""

from __future__ import annotations

import contextlib
import operator
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from typing import Annotated, Any, Literal, TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from gerrit_reviewer.agent.context import build_context
from gerrit_reviewer.agent.llm import make_chat_model
from gerrit_reviewer.agent.loop import Tool, run_review_loop
from gerrit_reviewer.agent.prompts import system_prompt
from gerrit_reviewer.agent.repository import (
    RepositoryTools,
    list_files_schema,
    search_code_schema,
)
from gerrit_reviewer.agent.tools import (
    ChainedFileSource,
    FileSource,
    GerritFileSource,
    ReadFileTool,
    SnapshotFileSource,
    read_file_tool_schema,
)
from gerrit_reviewer.config import Settings, load_settings
from gerrit_reviewer.gerrit.client import GerritClient
from gerrit_reviewer.gerrit.snapshot import (
    ChangeSnapshot,
    ChangeState,
    fetch_change_state,
    fetch_snapshot,
)
from gerrit_reviewer.ledger import bot_messages, last_review
from gerrit_reviewer.planner import Decision, blocked_reason, decide
from gerrit_reviewer.publish.mapper import build_notice_plan, build_review_plan
from gerrit_reviewer.publish.publisher import publish_plan
from gerrit_reviewer.runtime import (
    detect_capabilities,
    make_gerrit_client,
    make_git_mirror,
    publish_allowed,
    resolve_bot_account_id,
)

RunStatus = Literal[
    "running",
    "skipped",
    "failed",
    "too_large",
    "reviewed",
    "published",
    "already_published",
    "stale",
]

TOO_LARGE_CHANGE_MESSAGE = (
    "This change is too large for an AI review: {reason}. Consider splitting it into smaller "
    "changes."
)
TOO_LARGE_MESSAGE = (
    "This change is too large for an AI review: the diff renders to {chars} characters and the "
    "limit is {limit}. Consider splitting it into smaller changes."
)


@dataclass
class Deps:
    settings: Settings
    # None when reviewing offline (snapshot replay without Gerrit access).
    gerrit: Callable[[], GerritClient] | None
    chat_model: Callable[[], BaseChatModel]
    callbacks: list[Any] = field(default_factory=list)


DepsProvider = Callable[[RunnableConfig], Deps]


class ReviewRequest(TypedDict, total=False):
    change: int | str
    publish: bool
    force: Literal["first_review", "follow_up"] | None
    anchor_patch_set: int | None
    # Review this snapshot instead of fetching the change (offline replay).
    snapshot_input: dict[str, Any] | None
    # Why the run was started, for the record (e.g. the dispatcher's event summary).
    trigger: str | None


class ReviewState(TypedDict, total=False):
    # Input. Every run sends a complete request, so nothing leaks from earlier runs on the
    # same thread (LangGraph keeps channel values a run does not send).
    request: ReviewRequest
    # Accumulates across runs on the same thread.
    ledger: Annotated[list[dict[str, Any]], operator.add]
    # Per run; reset by `start`.
    run_id: str
    status: RunStatus
    error: str | None
    decision: dict[str, Any] | None
    snapshot: dict[str, Any] | None
    rendered: dict[str, Any] | None
    loop: dict[str, Any] | None
    submission: dict[str, Any] | None
    plan: dict[str, Any] | None
    publish_result: dict[str, Any] | None


_SCRATCH_KEYS = (
    "error",
    "decision",
    "snapshot",
    "rendered",
    "loop",
    "submission",
    "plan",
    "publish_result",
)


def run_id_of(config: RunnableConfig) -> str:
    for source in (config.get("metadata") or {}, config.get("configurable") or {}):
        value = source.get("run_id")
        if value:
            return str(value).replace("-", "")
    value = config.get("run_id")
    return str(value).replace("-", "") if value else uuid.uuid4().hex


@lru_cache(maxsize=1)
def _env_settings() -> Settings:
    return load_settings()


def settings_with_overrides(settings: Settings, configurable: dict[str, Any]) -> Settings:
    """Per-run overrides, e.g. from an Aegra assistant's configurable."""
    updates: dict[str, Any] = {}
    if configurable.get("model"):
        updates["llm"] = settings.llm.model_copy(update={"model": configurable["model"]})
    if configurable.get("prompt_version"):
        updates["prompt_version"] = configurable["prompt_version"]
    if configurable.get("language"):
        updates["policy"] = settings.policy.model_copy(
            update={"language": configurable["language"]}
        )
    return settings.model_copy(update=updates) if updates else settings


def deps_from_settings(settings: Settings, *, offline: bool = False) -> Deps:
    callbacks: list[Any] = []
    if settings.tracing.langfuse:
        from langfuse.langchain import (  # pyright: ignore[reportMissingImports]
            CallbackHandler,
        )

        callbacks.append(CallbackHandler())
    return Deps(
        settings=settings,
        gerrit=None if offline else (lambda: make_gerrit_client(settings)),
        chat_model=lambda: make_chat_model(settings.llm),
        callbacks=callbacks,
    )


def default_deps(config: RunnableConfig) -> Deps:
    """Settings from the environment ($GERRIT_REVIEWER_CONFIG), as on Aegra."""
    return deps_from_settings(
        settings_with_overrides(_env_settings(), config.get("configurable") or {})
    )


def build_graph(
    deps_provider: DepsProvider = default_deps, checkpointer: Any = None
) -> CompiledStateGraph:
    async def start(state: ReviewState, config: RunnableConfig) -> dict[str, Any]:
        update: dict[str, Any] = {key: None for key in _SCRATCH_KEYS}
        update.update(run_id=run_id_of(config), status="running")
        return update

    async def load(state: ReviewState, config: RunnableConfig) -> dict[str, Any]:
        deps = deps_provider(config)
        request = state.get("request") or {}
        if request.get("snapshot_input"):
            snapshot = ChangeSnapshot.model_validate(request.get("snapshot_input"))
            kind = request.get("force") or ("follow_up" if snapshot.anchor else "first_review")
            decision = Decision(
                action=kind,
                reason="snapshot replay",
                patch_set=snapshot.current.patch_set,
                anchor_patch_set=snapshot.anchor.patch_set if snapshot.anchor else None,
            )
            return {"decision": decision.model_dump(), "snapshot": request.get("snapshot_input")}
        if deps.gerrit is None:
            return {"status": "failed", "error": "no Gerrit access and no snapshot_input"}
        settings = deps.settings
        async with deps.gerrit() as client:
            bot_id = await resolve_bot_account_id(client, settings)
            caps = await detect_capabilities(client, settings)
            change_ref = request.get("change")
            if change_ref is None:
                return {"status": "failed", "error": "the request names no change"}
            change_state = await fetch_change_state(client, change_ref, bot_account_id=bot_id)
            decision = decide(change_state, settings.policy, settings.budget)
            forced = _forced_decision(
                request, change_state.change.current_patch_set, decision, settings, change_state
            )
            if isinstance(forced, str):
                return {"decision": decision.model_dump(), "status": "failed", "error": forced}
            decision = forced or decision
            if not decision.is_review:
                return {"decision": decision.model_dump(), "status": "skipped"}
            snapshot = await fetch_snapshot(
                client,
                change_state,
                caps,
                anchor_patch_set=decision.anchor_patch_set,
                guideline_files=settings.policy.guideline_files,
                # UTF-8 takes at most 4 bytes per character.
                max_guideline_bytes=4 * settings.policy.max_guideline_chars,
                limits={
                    "max_files": settings.budget.max_files,
                    "max_changed_lines": settings.budget.max_changed_lines,
                    "max_file_bytes": settings.budget.max_file_bytes,
                    "max_total_bytes": settings.budget.max_total_bytes,
                    "max_diff_bytes": settings.budget.max_diff_bytes,
                    "keep_common_lines": max(
                        settings.budget.keep_common_lines, settings.budget.context_lines + 1
                    ),
                },
            )
        return {
            "decision": decision.model_dump(),
            "snapshot": snapshot.model_dump(mode="json", by_alias=True),
        }

    async def review(state: ReviewState, config: RunnableConfig) -> dict[str, Any]:
        deps = deps_provider(config)
        settings = deps.settings
        snapshot = ChangeSnapshot.model_validate(state.get("snapshot"))
        decision = Decision.model_validate(state.get("decision"))
        assert decision.action != "skip"
        run_id = state.get("run_id") or ""
        # Checked first: the anchor patch set of a follow-up is not fetched in this case.
        if snapshot.current.too_large:
            plan = build_notice_plan(
                change_number=snapshot.change.number,
                patch_set=snapshot.current.patch_set,
                message=TOO_LARGE_CHANGE_MESSAGE.format(reason=snapshot.current.too_large),
                policy=settings.policy,
                caps=snapshot.capabilities,
                run_id=run_id,
            )
            return {"plan": plan.model_dump(mode="json"), "status": "too_large"}
        ctx = build_context(
            snapshot,
            decision.action,
            context_lines=settings.budget.context_lines,
            tag_prefix=settings.policy.tag,
        )
        rendered = {
            "chars": ctx.view.chars,
            "files": ctx.view.file_count,
            "hunks": ctx.view.hunk_count,
            "user_message": ctx.user_message,
        }
        if ctx.view.chars > settings.budget.max_rendered_chars:
            plan = build_notice_plan(
                change_number=ctx.change_number,
                patch_set=ctx.current_patch_set,
                message=TOO_LARGE_MESSAGE.format(
                    chars=ctx.view.chars, limit=settings.budget.max_rendered_chars
                ),
                policy=settings.policy,
                caps=snapshot.capabilities,
                run_id=run_id,
            )
            return {
                "rendered": rendered,
                "plan": plan.model_dump(mode="json"),
                "status": "too_large",
            }

        prompt = system_prompt(
            settings.prompt_version,
            follow_up=ctx.follow_up,
            language=settings.policy.language,
            guidelines=snapshot.guidelines,
            max_guideline_chars=settings.policy.max_guideline_chars,
        )
        model = deps.chat_model()
        # A replayed snapshot is untrusted input: it never reaches Gerrit.
        offline = deps.gerrit is None or bool(_request(state).get("snapshot_input"))
        async with contextlib.AsyncExitStack() as stack:
            source: FileSource = SnapshotFileSource(ctx.current_files)
            if not offline and deps.gerrit is not None:
                client = await stack.enter_async_context(deps.gerrit())
                source = ChainedFileSource(
                    source,
                    GerritFileSource(
                        client,
                        ctx.change_number,
                        ctx.current_patch_set,
                        settings.budget.max_file_bytes,
                    ),
                )
            read_file = ReadFileTool(ctx, source, settings.budget, offline=offline)
            tools = [Tool(read_file_tool_schema(), read_file)]
            if settings.mirror.enabled and not offline:
                tools += _repository_tools(settings, snapshot, ctx.current_patch_set)
            result = await run_review_loop(
                model, ctx, tools, settings.budget, prompt, callbacks=deps.callbacks
            )
        loop_record = {
            "turns": result.turns,
            "submit_attempts": result.submit_attempts,
            "tool_calls": result.tool_calls,
            "events": result.events,
            "prompt_version": settings.prompt_version,
            "model": settings.llm.model,
        }
        if result.submission is None:
            return {
                "rendered": rendered,
                "loop": loop_record,
                "status": "failed",
                "error": result.error,
            }
        plan = build_review_plan(
            result.submission,
            ctx,
            policy=settings.policy,
            caps=snapshot.capabilities,
            run_id=run_id,
        )
        return {
            "rendered": rendered,
            "loop": loop_record,
            "submission": result.submission.model_dump(mode="json"),
            "plan": plan.model_dump(mode="json"),
            "status": "reviewed",
        }

    async def publish(state: ReviewState, config: RunnableConfig) -> dict[str, Any]:
        from gerrit_reviewer.publish.mapper import GerritReviewPlan

        deps = deps_provider(config)
        if _request(state).get("snapshot_input"):
            return {"status": "failed", "error": "a replayed snapshot is never published"}
        if deps.gerrit is None:
            return {"status": "failed", "error": "publishing needs Gerrit access"}
        if not publish_allowed(deps.settings):
            return {
                "status": "failed",
                "error": "publishing to this host is not allowed by gerrit.publish_hosts",
            }
        plan = GerritReviewPlan.model_validate(state.get("plan"))
        async with deps.gerrit() as client:
            result = await publish_plan(client, plan)
        update: dict[str, Any] = {
            "publish_result": result.model_dump(mode="json"),
            "status": result.status,
        }
        if result.status in ("published", "already_published"):
            update["ledger"] = [
                {
                    "run_id": plan.run_id,
                    "kind": plan.kind.value,
                    "patch_set": plan.patch_set,
                    "vote": plan.vote,
                    "message_id": result.message_id,
                    "comment_ids": result.comment_ids,
                    "published_at": datetime.now(UTC).isoformat(),
                }
            ]
        return update

    def after_load(state: ReviewState) -> str:
        return END if state.get("status") in ("skipped", "failed") else "review"

    def after_review(state: ReviewState) -> str:
        request = _request(state)
        if state.get("plan") and request.get("publish") and not request.get("snapshot_input"):
            return "publish"
        return END

    builder = StateGraph(ReviewState)
    builder.add_node("start", start)
    builder.add_node("load", load)
    builder.add_node("review", review)
    builder.add_node("publish", publish)
    builder.add_edge(START, "start")
    builder.add_edge("start", "load")
    builder.add_conditional_edges("load", after_load, ["review", END])
    builder.add_conditional_edges("review", after_review, ["publish", END])
    builder.add_edge("publish", END)
    return builder.compile(checkpointer=checkpointer)


def _request(state: ReviewState) -> ReviewRequest:
    return state.get("request") or {}


def _repository_tools(settings: Settings, snapshot: ChangeSnapshot, patch_set: int) -> list[Tool]:
    change = snapshot.change
    revision = change.revision_by_number(patch_set)
    ref = (revision.ref if revision else None) or (
        f"refs/changes/{change.number % 100:02d}/{change.number}/{patch_set}"
    )
    repo = RepositoryTools(
        make_git_mirror(settings),
        change.project,
        ref,
        patch_set,
        max_results=settings.mirror.max_results,
    )
    return [
        Tool(search_code_schema(), repo.search_code),
        Tool(list_files_schema(), repo.list_files),
    ]


def _forced_decision(
    request: ReviewRequest,
    current_ps: int,
    planned: Decision,
    settings: Settings,
    change_state: ChangeState,
) -> Decision | str | None:
    force = request.get("force")
    if force is None:
        return None
    # Forcing overrides "nothing new to review" and work in progress, not policy or budget.
    blocked = blocked_reason(change_state, settings.policy, settings.budget)
    if blocked is not None:
        return Decision(action="skip", reason=blocked)
    if force == "first_review":
        return Decision(action="first_review", reason="requested", patch_set=current_ps)
    anchor = request.get("anchor_patch_set") or planned.anchor_patch_set
    if anchor is None:
        reviewed = last_review(
            bot_messages(change_state.change, change_state.bot_account_id, settings.policy.tag)
        )
        anchor = reviewed.patch_set if reviewed else None
    if anchor is None:
        return "no earlier review to follow up on; pass anchor_patch_set"
    return Decision(
        action="follow_up", reason="requested", patch_set=current_ps, anchor_patch_set=anchor
    )


# Entry point for Aegra (see aegra.json); the server attaches its own checkpointer.
graph = build_graph()
