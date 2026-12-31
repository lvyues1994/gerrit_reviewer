"""Discussion threads rebuilt from Gerrit comments."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from gerrit_reviewer.diffmodel.hunks import PATCHSET_LEVEL
from gerrit_reviewer.gerrit.models import (
    AccountInfo,
    CommentInfo,
    CommentRange,
    comments_by_path,
    parse_timestamp,
)
from gerrit_reviewer.ledger import Watermark


class AuthorKind(StrEnum):
    SELF = "self"
    HUMAN = "human"
    SERVICE = "service"


def author_kind(author: AccountInfo | None, bot_account_id: int | None) -> AuthorKind:
    if author is None:
        return AuthorKind.SERVICE
    if bot_account_id is not None and author.account_id == bot_account_id:
        return AuthorKind.SELF
    if author.is_service_user:
        return AuthorKind.SERVICE
    return AuthorKind.HUMAN


@dataclass
class Thread:
    path: str
    # Chronological; the first comment is the root.
    comments: list[CommentInfo]
    bot_account_id: int | None

    @property
    def root(self) -> CommentInfo:
        return self.comments[0]

    @property
    def last(self) -> CommentInfo:
        return self.comments[-1]

    @property
    def id(self) -> str:
        return self.root.id

    @property
    def patch_set(self) -> int:
        return self.root.patch_set or 0

    @property
    def side(self) -> str:
        return self.root.side or "REVISION"

    @property
    def range(self) -> CommentRange | None:
        return self.root.range

    @property
    def line(self) -> int | None:
        if self.root.range is not None:
            return self.root.range.end_line
        return self.root.line or None

    @property
    def unresolved(self) -> bool:
        return bool(self.last.unresolved)

    @property
    def own(self) -> bool:
        return self.kind_of(self.root) == AuthorKind.SELF

    @property
    def is_patchset_level(self) -> bool:
        return self.path == PATCHSET_LEVEL

    @property
    def is_file_level(self) -> bool:
        return not self.is_patchset_level and self.line is None

    def kind_of(self, comment: CommentInfo) -> AuthorKind:
        return author_kind(comment.author, self.bot_account_id)

    def human_comments_after(self, mark: Watermark | None) -> list[CommentInfo]:
        """Human comments posted after ``mark``; all of them when there is no mark."""
        return [
            c
            for c in self.comments
            if self.kind_of(c) == AuthorKind.HUMAN and (mark is None or mark.comment_after(c))
        ]

    def has_activity_after(self, mark: Watermark | None) -> bool:
        return mark is None or any(mark.comment_after(c) for c in self.comments)


def build_threads(
    comments: dict[str, list[CommentInfo]],
    bot_account_id: int | None,
    message_order: Mapping[str, int] | None = None,
) -> list[Thread]:
    """Threads in chronological order. Timestamps have one-second resolution, so ties are
    broken by the order of the change messages the comments were published with, then by
    reply depth (a reply always follows what it answers)."""
    order = message_order or {}
    flat = comments_by_path(comments)
    by_id = {c.id: c for c in flat}

    def root_of(comment: CommentInfo) -> CommentInfo:
        seen = {comment.id}
        while comment.in_reply_to and comment.in_reply_to in by_id:
            parent = by_id[comment.in_reply_to]
            if parent.id in seen:
                break
            seen.add(parent.id)
            comment = parent
        return comment

    def depth(comment: CommentInfo) -> int:
        levels, seen = 0, {comment.id}
        while comment.in_reply_to and comment.in_reply_to in by_id:
            comment = by_id[comment.in_reply_to]
            if comment.id in seen:
                break
            seen.add(comment.id)
            levels += 1
        return levels

    groups: dict[str, list[CommentInfo]] = {}
    for comment in flat:
        groups.setdefault(root_of(comment).id, []).append(comment)

    threads: list[Thread] = []
    for root_id, items in groups.items():
        items.sort(
            key=lambda c: (
                c.id != root_id,
                parse_timestamp(c.updated),
                order.get(c.change_message_id or "", -1),
                depth(c),
            )
        )
        threads.append(
            Thread(path=by_id[root_id].path or "", comments=items, bot_account_id=bot_account_id)
        )
    threads.sort(key=lambda t: (t.path, t.line or 0, parse_timestamp(t.root.updated)))
    return threads
