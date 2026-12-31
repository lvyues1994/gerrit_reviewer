"""Subset of Gerrit REST API entities used by the reviewer.

Field names follow the Gerrit JSON; leading-underscore fields are exposed through aliases.
Input entities are serialized with ``to_json()`` (aliases, no ``None`` values).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

SERVICE_USER_TAG = "SERVICE_USER"


class GerritModel(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    def to_json(self) -> dict[str, Any]:
        return self.model_dump(mode="json", by_alias=True, exclude_none=True)


class AccountInfo(GerritModel):
    account_id: int | None = Field(default=None, alias="_account_id")
    name: str | None = None
    display_name: str | None = None
    email: str | None = None
    username: str | None = None
    tags: list[str] = Field(default_factory=list)

    @property
    def label(self) -> str:
        return (
            self.display_name
            or self.name
            or self.username
            or self.email
            or (f"account {self.account_id}" if self.account_id is not None else "Gerrit")
        )

    @property
    def is_service_user(self) -> bool:
        return SERVICE_USER_TAG in self.tags


class GitPersonInfo(GerritModel):
    name: str | None = None
    email: str | None = None
    date: str | None = None


class ParentCommit(GerritModel):
    commit: str | None = None
    subject: str | None = None


class CommitInfo(GerritModel):
    commit: str | None = None
    parents: list[ParentCommit] = Field(default_factory=list)
    author: GitPersonInfo | None = None
    committer: GitPersonInfo | None = None
    subject: str | None = None
    message: str | None = None


class FileInfo(GerritModel):
    # A (added), D (deleted), R (renamed), C (copied), W (rewritten); unset means modified.
    status: str | None = None
    binary: bool = False
    old_path: str | None = None
    lines_inserted: int | None = None
    lines_deleted: int | None = None
    size_delta: int | None = None
    size: int | None = None


class RevisionInfo(GerritModel):
    kind: str | None = None
    number: int = Field(alias="_number")
    created: str | None = None
    uploader: AccountInfo | None = None
    ref: str | None = None
    commit: CommitInfo | None = None


class ChangeMessageInfo(GerritModel):
    id: str
    author: AccountInfo | None = None
    real_author: AccountInfo | None = None
    date: str
    message: str = ""
    tag: str | None = None
    revision_number: int | None = Field(default=None, alias="_revision_number")


class AttentionSetInfo(GerritModel):
    account: AccountInfo
    reason: str | None = None


class ChangeInfo(GerritModel):
    id: str
    project: str
    branch: str
    change_id: str
    subject: str = ""
    status: str
    number: int = Field(alias="_number")
    owner: AccountInfo
    created: str | None = None
    updated: str | None = None
    work_in_progress: bool = False
    is_private: bool = False
    hashtags: list[str] = Field(default_factory=list)
    # Keyed by account id.
    attention_set: dict[str, AttentionSetInfo] = Field(default_factory=dict)
    insertions: int | None = None
    deletions: int | None = None
    current_revision: str | None = None
    revisions: dict[str, RevisionInfo] = Field(default_factory=dict)
    messages: list[ChangeMessageInfo] = Field(default_factory=list)
    # Set on the last change of a query page when more results exist.
    more_changes: bool = Field(default=False, alias="_more_changes")

    @property
    def current_patch_set(self) -> int:
        if self.current_revision and self.current_revision in self.revisions:
            return self.revisions[self.current_revision].number
        if not self.revisions:
            raise ValueError(f"change {self.number} has no revision information")
        return max(rev.number for rev in self.revisions.values())

    def revision_by_number(self, patch_set: int) -> RevisionInfo | None:
        for rev in self.revisions.values():
            if rev.number == patch_set:
                return rev
        return None


class DiffFileMetaInfo(GerritModel):
    name: str
    content_type: str | None = None
    lines: int | None = None


class DiffContent(GerritModel):
    a: list[str] | None = None
    b: list[str] | None = None
    ab: list[str] | None = None
    skip: int | None = None
    common: bool | None = None
    due_to_rebase: bool = False
    due_to_move: bool = False


class DiffInfo(GerritModel):
    meta_a: DiffFileMetaInfo | None = None
    meta_b: DiffFileMetaInfo | None = None
    change_type: str = "MODIFIED"
    content: list[DiffContent] = Field(default_factory=list)
    binary: bool = False
    diff_header: list[str] = Field(default_factory=list)


class CommentRange(GerritModel):
    start_line: int
    start_character: int
    end_line: int
    end_character: int


class ContextLine(GerritModel):
    line_number: int
    context_line: str


class FixReplacementInfo(GerritModel):
    path: str
    range: CommentRange
    replacement: str


class FixSuggestionInfo(GerritModel):
    fix_id: str | None = None
    description: str
    replacements: list[FixReplacementInfo]


class CommentInfo(GerritModel):
    id: str
    path: str | None = None
    patch_set: int | None = None
    side: str | None = None
    parent: int | None = None
    line: int | None = None
    range: CommentRange | None = None
    in_reply_to: str | None = None
    message: str | None = None
    updated: str = ""
    author: AccountInfo | None = None
    tag: str | None = None
    unresolved: bool | None = None
    change_message_id: str | None = None
    commit_id: str | None = None
    context_lines: list[ContextLine] = Field(default_factory=list)
    fix_suggestions: list[FixSuggestionInfo] | None = None


class CommentInput(GerritModel):
    id: str | None = None
    path: str | None = None
    side: str | None = None
    parent: int | None = None
    line: int | None = None
    range: CommentRange | None = None
    in_reply_to: str | None = None
    message: str | None = None
    tag: str | None = None
    unresolved: bool | None = None
    fix_suggestions: list[FixSuggestionInfo] | None = None


class AttentionSetInput(GerritModel):
    user: str
    reason: str


class ReviewInput(GerritModel):
    message: str | None = None
    tag: str | None = None
    labels: dict[str, int] | None = None
    comments: dict[str, list[CommentInput]] | None = None
    drafts: str | None = None
    notify: str | None = None
    omit_duplicate_comments: bool | None = None
    is_ai: bool | None = None
    add_to_attention_set: list[AttentionSetInput] | None = None
    remove_from_attention_set: list[AttentionSetInput] | None = None


def comments_by_path(raw: dict[str, list[CommentInfo]]) -> list[CommentInfo]:
    """Flatten a path-keyed comment map, filling in each comment's ``path``."""
    flat: list[CommentInfo] = []
    for path, items in raw.items():
        for item in items:
            flat.append(item if item.path else item.model_copy(update={"path": path}))
    return flat


def parse_timestamp(value: str | None) -> datetime:
    """Parse Gerrit's UTC timestamp format, e.g. ``2013-02-26 15:40:43.986000000``."""
    if not value:
        return datetime.min.replace(tzinfo=UTC)
    main, _, fraction = value.strip().partition(".")
    parsed = datetime.strptime(main, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    if fraction:
        digits = (fraction + "000000")[:6]
        parsed = parsed.replace(microsecond=int(digits))
    return parsed


def format_timestamp(moment: datetime) -> str:
    """Format a datetime the way Gerrit does (UTC, nanosecond precision)."""
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f") + "000"
