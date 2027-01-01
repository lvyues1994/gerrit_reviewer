"""Map a validated submission to the exact Gerrit requests that publish it."""

from __future__ import annotations

from collections import defaultdict

from pydantic import BaseModel, Field

from gerrit_reviewer.agent.context import ReviewContext
from gerrit_reviewer.agent.schema import FirstReviewSubmission, NewComment, thread_actions
from gerrit_reviewer.config import PolicySettings
from gerrit_reviewer.diffmodel.hunks import PATCHSET_LEVEL
from gerrit_reviewer.gerrit.capabilities import Capabilities
from gerrit_reviewer.gerrit.models import (
    AttentionSetInput,
    CommentInput,
    CommentRange,
    FixReplacementInfo,
    FixSuggestionInfo,
    ReviewInput,
)
from gerrit_reviewer.ledger import MessageKind, make_tag
from gerrit_reviewer.render.anchors import FileAnchors

FIX_DESCRIPTION = "Suggested change"
PUBLISH_ALL_REVISIONS = "PUBLISH_ALL_REVISIONS"

ATTENTION_CLEARED = "AI review has no unresolved comments"


class DraftOp(BaseModel):
    """A reply draft created on the patch set of the comment it answers."""

    patch_set: int
    comment: CommentInput


class GerritReviewPlan(BaseModel):
    change_number: int
    patch_set: int
    run_id: str
    kind: MessageKind
    vote: int | None = None
    review: ReviewInput
    drafts: list[DraftOp] = Field(default_factory=list)
    # Same comments with suggestions as text, for servers that reject fix_suggestions.
    text_comments: dict[str, list[CommentInput]] | None = None


def utf16_len(text: str) -> int:
    """Gerrit (Java) counts characters in UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def derive_vote(
    submission: FirstReviewSubmission, ctx: ReviewContext, policy: PolicySettings
) -> int | None:
    """-1 while anything of the bot's still needs action, +1 otherwise."""
    if policy.label is None:
        return None
    if any(c.requires_action for c in submission.comments):
        return policy.reject_value
    unresolved = {ref.root_id: ref.unresolved for ref in ctx.threads.threads.values() if ref.own}
    for action in thread_actions(submission):
        if action.thread_id in unresolved:
            unresolved[action.thread_id] = action.state == "unresolved"
    return policy.reject_value if any(unresolved.values()) else policy.approve_value


def fix_replacement(
    path: str, start: int, end: int, suggestion: str, file: FileAnchors
) -> FixReplacementInfo:
    lines = file.lines
    if suggestion == "":
        if end + 1 in lines or (file.line_count is not None and end < file.line_count):
            rng = CommentRange(
                start_line=start, start_character=0, end_line=end + 1, end_character=0
            )
        elif start - 1 in lines:
            rng = CommentRange(
                start_line=start - 1,
                start_character=utf16_len(lines[start - 1]),
                end_line=end,
                end_character=utf16_len(lines[end]),
            )
        else:
            rng = CommentRange(
                start_line=start,
                start_character=0,
                end_line=end,
                end_character=utf16_len(lines[end]),
            )
        return FixReplacementInfo(path=path, range=rng, replacement="")
    replacement = suggestion[:-1] if suggestion.endswith("\n") else suggestion
    rng = CommentRange(
        start_line=start, start_character=0, end_line=end, end_character=utf16_len(lines[end])
    )
    return FixReplacementInfo(path=path, range=rng, replacement=replacement)


def _fallback_suggestion(start: int, end: int, suggestion: str) -> str:
    span = f"line {start}" if start == end else f"lines {start}-{end}"
    if suggestion == "":
        return f"\n\nSuggested change: delete {span}."
    body = suggestion[:-1] if suggestion.endswith("\n") else suggestion
    return f"\n\nSuggested replacement for {span}:\n```\n{body}\n```"


def comment_input(comment: NewComment, ctx: ReviewContext, use_fix: bool) -> CommentInput:
    if comment.path == PATCHSET_LEVEL:
        return CommentInput(message=comment.message, unresolved=comment.requires_action)
    assert comment.line is not None
    file = ctx.view.anchors.files[comment.path]
    start, end = comment.start_line or comment.line, comment.line
    message = comment.message
    result = CommentInput(line=end, unresolved=comment.requires_action)
    if start != end:
        result.range = CommentRange(
            start_line=start,
            start_character=0,
            end_line=end,
            end_character=utf16_len(file.lines[end]),
        )
    if comment.suggestion is not None:
        if use_fix:
            result.fix_suggestions = [
                FixSuggestionInfo(
                    description=FIX_DESCRIPTION,
                    replacements=[
                        fix_replacement(comment.path, start, end, comment.suggestion, file)
                    ],
                )
            ]
        else:
            message += _fallback_suggestion(start, end, comment.suggestion)
    result.message = message
    return result


def build_review_plan(
    submission: FirstReviewSubmission,
    ctx: ReviewContext,
    *,
    policy: PolicySettings,
    caps: Capabilities,
    run_id: str,
) -> GerritReviewPlan:
    comments: dict[str, list[CommentInput]] = defaultdict(list)
    text_comments: dict[str, list[CommentInput]] = defaultdict(list)
    for comment in submission.comments:
        comments[comment.path].append(comment_input(comment, ctx, caps.fix_suggestions))
        text_comments[comment.path].append(comment_input(comment, ctx, False))
    uses_fixes = any(c.fix_suggestions for items in comments.values() for c in items)

    drafts: list[DraftOp] = []
    for action in thread_actions(submission):
        ref = ctx.threads.get(action.thread_id)
        assert ref is not None
        reply = (action.reply or "").strip() or policy.resolve_reply
        drafts.append(
            DraftOp(
                patch_set=ref.patch_set,
                comment=CommentInput(
                    path=ref.path,
                    side="PARENT" if ref.side == "PARENT" else None,
                    line=ref.line,
                    range=CommentRange.model_validate(ref.range_) if ref.range_ else None,
                    in_reply_to=ref.last_comment_id,
                    message=reply,
                    unresolved=action.state == "unresolved",
                ),
            )
        )

    vote = derive_vote(submission, ctx, policy)
    change = ctx.snapshot.change
    owner_id = change.owner.account_id
    attention = cleared = None
    if vote is not None and vote < 0 and owner_id is not None:
        attention = [AttentionSetInput(user=str(owner_id), reason=policy.attention_reason)]
    # Take back an attention request of an earlier review once nothing is left to address.
    entry = change.attention_set.get(str(owner_id))
    if vote is not None and vote > 0 and entry and entry.reason == policy.attention_reason:
        cleared = [AttentionSetInput(user=str(owner_id), reason=ATTENTION_CLEARED)]
    review = ReviewInput(
        message=submission.summary,
        tag=make_tag(policy.tag, MessageKind.REVIEW, run_id),
        labels={policy.label: vote} if policy.label is not None and vote is not None else None,
        comments=dict(comments) or None,
        drafts=PUBLISH_ALL_REVISIONS if drafts else None,
        notify=policy.notify,
        omit_duplicate_comments=True,
        is_ai=True if caps.is_ai else None,
        add_to_attention_set=attention,
        remove_from_attention_set=cleared,
    )
    return GerritReviewPlan(
        change_number=ctx.change_number,
        patch_set=ctx.current_patch_set,
        run_id=run_id,
        kind=MessageKind.REVIEW,
        vote=vote,
        review=review,
        drafts=drafts,
        text_comments=dict(text_comments) if uses_fixes else None,
    )


def build_notice_plan(
    *,
    change_number: int,
    patch_set: int,
    message: str,
    policy: PolicySettings,
    caps: Capabilities,
    run_id: str,
) -> GerritReviewPlan:
    review = ReviewInput(
        message=message,
        tag=make_tag(policy.tag, MessageKind.NOTICE, run_id),
        notify=policy.notify,
        is_ai=True if caps.is_ai else None,
    )
    return GerritReviewPlan(
        change_number=change_number,
        patch_set=patch_set,
        run_id=run_id,
        kind=MessageKind.NOTICE,
        review=review,
    )
