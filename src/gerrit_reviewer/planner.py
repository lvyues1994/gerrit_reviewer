"""Decide what (if anything) to do for a change, from Gerrit state alone.

The decision is level-triggered: events only cause it to be evaluated, so missing or
duplicated events cannot cause missed or repeated reviews.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from fnmatch import fnmatch
from typing import Literal

from pydantic import BaseModel

from gerrit_reviewer.config import BudgetSettings, PolicySettings
from gerrit_reviewer.diffmodel.threads import AuthorKind, Thread, author_kind, build_threads
from gerrit_reviewer.gerrit.models import parse_timestamp
from gerrit_reviewer.gerrit.snapshot import ChangeState
from gerrit_reviewer.ledger import (
    MessageKind,
    Watermark,
    bot_messages,
    last_review,
    message_positions,
    watermark,
)

ReviewKind = Literal["first_review", "follow_up"]

# Patch set kinds that do not change the code under review.
NO_CODE_CHANGE_KINDS = frozenset({"TRIVIAL_REBASE", "NO_CODE_CHANGE", "NO_CHANGE"})


class Decision(BaseModel):
    action: Literal["skip", "first_review", "follow_up"]
    reason: str
    patch_set: int | None = None
    anchor_patch_set: int | None = None

    @property
    def is_review(self) -> bool:
        return self.action != "skip"


def _skip(reason: str) -> Decision:
    return Decision(action="skip", reason=reason)


def project_allowed(project: str, patterns: list[str]) -> bool:
    return not patterns or any(fnmatch(project, pattern) for pattern in patterns)


def blocked_reason(
    state: ChangeState,
    policy: PolicySettings,
    budget: BudgetSettings,
    *,
    now: datetime | None = None,
) -> str | None:
    """Why the change must not be reviewed even when a review is requested explicitly."""
    change = state.change
    if change.status != "NEW":
        return f"change is {change.status.lower()}"
    if change.is_private and not policy.review_private:
        return "change is private"
    if not project_allowed(change.project, policy.projects):
        return f"project {change.project} is not configured for review"
    if policy.opt_out_hashtag and policy.opt_out_hashtag in change.hashtags:
        return f"change has the {policy.opt_out_hashtag} hashtag"
    messages = bot_messages(change, state.bot_account_id, policy.tag)
    now = now or datetime.now(UTC)
    recent = [m for m in messages if parse_timestamp(m.date) > now - timedelta(days=1)]
    if len(recent) >= budget.max_runs_per_change_per_day:
        return "daily review budget for this change is exhausted"
    return None


def decide(
    state: ChangeState,
    policy: PolicySettings,
    budget: BudgetSettings,
    *,
    now: datetime | None = None,
) -> Decision:
    change = state.change
    bot = state.bot_account_id
    if (blocked := blocked_reason(state, policy, budget, now=now)) is not None:
        return _skip(blocked)
    if change.work_in_progress and not policy.review_wip:
        return _skip("change is work in progress")

    messages = bot_messages(change, bot, policy.tag)

    current = change.current_patch_set
    latest = messages[-1] if messages else None
    reviewed = last_review(messages)

    # Activity after the latest bot message (review or notice) is what can warrant a new run.
    since_latest = watermark(change, latest)
    threads = build_threads(state.comments, bot, message_positions(change))
    explicit = _trigger_requested(state, threads, policy.trigger_phrase, since_latest)
    replied_since_latest = any(t.own and t.human_comments_after(since_latest) for t in threads)
    if (
        latest is not None
        and latest.kind == MessageKind.NOTICE
        and latest.patch_set == current
        and not (explicit or replied_since_latest)
    ):
        return _skip("a notice was already posted for this patch set")

    if reviewed is None or reviewed.patch_set is None:
        return Decision(action="first_review", reason="not reviewed yet", patch_set=current)

    anchor = reviewed.patch_set
    code_changed = any(
        rev.number > anchor and (rev.kind or "REWORK") not in NO_CODE_CHANGE_KINDS
        for rev in change.revisions.values()
    )
    since_review = Watermark.at(change, reviewed)
    replies = any(thread.own and thread.human_comments_after(since_review) for thread in threads)
    if code_changed or replies or explicit:
        reasons = [
            text
            for flag, text in (
                (code_changed, "new code"),
                (replies, "new replies"),
                (explicit, "review requested"),
            )
            if flag
        ]
        return Decision(
            action="follow_up",
            reason=", ".join(reasons),
            patch_set=current,
            anchor_patch_set=anchor,
        )
    if current > anchor:
        return _skip("only rebases without code changes since the last review")
    return _skip("nothing new since the last review")


def _trigger_requested(
    state: ChangeState, threads: list[Thread], phrase: str, since: Watermark | None
) -> bool:
    if not phrase:
        return False
    bot = state.bot_account_id
    for message in state.change.messages:
        if (message.tag or "").startswith("autogenerated:"):
            continue
        if author_kind(message.author, bot) != AuthorKind.HUMAN:
            continue
        if since is not None and not since.message_after(message):
            continue
        if phrase in message.message:
            return True
    for thread in threads:
        if any(phrase in (c.message or "") for c in thread.human_comments_after(since)):
            return True
    return False
