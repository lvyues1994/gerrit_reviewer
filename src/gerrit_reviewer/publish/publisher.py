"""Execute a GerritReviewPlan idempotently."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from gerrit_reviewer.gerrit.client import GerritClient, GerritError
from gerrit_reviewer.gerrit.models import ChangeInfo, comments_by_path
from gerrit_reviewer.publish.mapper import GerritReviewPlan

PublishStatus = Literal["published", "already_published", "stale"]


class PublishResult(BaseModel):
    status: PublishStatus
    patch_set: int
    message_id: str | None = None
    comment_ids: list[str] = Field(default_factory=list)
    detail: str = ""


def _message_with_tag(change: ChangeInfo, tag: str | None) -> str | None:
    for message in change.messages:
        if tag and message.tag == tag:
            return message.id
    return None


async def publish_plan(client: GerritClient, plan: GerritReviewPlan) -> PublishResult:
    """Publish once: skip if this run's tag is already on the change, abort if the patch set
    is no longer current, clear the bot's leftover drafts, then post everything in one review.
    """
    change_ref = plan.change_number
    tag = plan.review.tag
    change = await client.get_change(change_ref, ["CURRENT_REVISION", "MESSAGES"])
    existing = _message_with_tag(change, tag)
    if existing is not None:
        return PublishResult(
            status="already_published",
            patch_set=plan.patch_set,
            message_id=existing,
            comment_ids=await _comment_ids(client, change_ref, existing),
        )
    current = change.current_patch_set
    if current != plan.patch_set:
        return PublishResult(
            status="stale",
            patch_set=plan.patch_set,
            detail=f"patch set {current} was uploaded while reviewing patch set {plan.patch_set}",
        )

    for draft in comments_by_path(await client.list_drafts(change_ref)):
        await client.delete_draft(change_ref, draft.patch_set or current, draft.id)
    for op in plan.drafts:
        await client.create_draft(change_ref, op.patch_set, op.comment)
    detail = ""
    try:
        await client.set_review(change_ref, plan.patch_set, plan.review)
    except GerritError as err:
        # Servers without the fix-suggestion experiment answer 500. A proxy's 502-504 can come
        # back while Gerrit is still applying the review, so only a 500 is retried as text, and
        # only if the review did not land anyway.
        if err.status != 500 or plan.text_comments is None:
            raise
        landed = _message_with_tag(await client.get_change(change_ref, ["MESSAGES"]), tag)
        if landed is not None:
            return PublishResult(
                status="already_published",
                patch_set=plan.patch_set,
                message_id=landed,
                comment_ids=await _comment_ids(client, change_ref, landed),
            )
        review = plan.review.model_copy(update={"comments": plan.text_comments})
        await client.set_review(change_ref, plan.patch_set, review)
        detail = "the server rejected fix suggestions; they were posted as text"

    after = await client.get_change(change_ref, ["MESSAGES"])
    message_id = _message_with_tag(after, tag)
    return PublishResult(
        status="published",
        patch_set=plan.patch_set,
        message_id=message_id,
        comment_ids=await _comment_ids(client, change_ref, message_id) if message_id else [],
        detail=detail,
    )


async def _comment_ids(client: GerritClient, change_ref: int, message_id: str) -> list[str]:
    comments = comments_by_path(await client.list_comments(change_ref))
    return [c.id for c in comments if c.change_message_id == message_id]
