"""Serializable inputs for planning (ChangeState) and reviewing (ChangeSnapshot)."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from gerrit_reviewer.gerrit.capabilities import Capabilities
from gerrit_reviewer.gerrit.client import ChangeRef, GerritClient
from gerrit_reviewer.gerrit.models import ChangeInfo, CommentInfo, DiffInfo, FileInfo

SNAPSHOT_SCHEMA_VERSION = 1
CHANGE_OPTIONS = ("ALL_REVISIONS", "ALL_COMMITS", "MESSAGES", "DETAILED_ACCOUNTS")
CONTEXT_PADDING = 3


class ChangeState(BaseModel):
    schema_version: int = SNAPSHOT_SCHEMA_VERSION
    host: str
    bot_account_id: int | None = None
    change: ChangeInfo
    # Published comments of all patch sets, keyed by file path.
    comments: dict[str, list[CommentInfo]] = Field(default_factory=dict)


class PatchSetDiff(BaseModel):
    patch_set: int
    files: dict[str, FileInfo]
    # Diff of each non-binary file against the patch set's parent.
    diffs: dict[str, DiffInfo]


class ChangeSnapshot(BaseModel):
    schema_version: int = SNAPSHOT_SCHEMA_VERSION
    state: ChangeState
    capabilities: Capabilities
    current: PatchSetDiff
    # Patch set of the bot's last review; set for follow-up reviews.
    anchor: PatchSetDiff | None = None
    # Comments of earlier patch sets ported to the current patch set.
    ported_comments: dict[str, list[CommentInfo]] = Field(default_factory=dict)
    # Review guidelines from the target branch, if the repository has them.
    guidelines: str | None = None
    fetched_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())

    @property
    def change(self) -> ChangeInfo:
        return self.state.change


def host_of(url: str) -> str:
    return urlparse(url).netloc or url


async def fetch_change_state(
    client: GerritClient, change: ChangeRef, *, bot_account_id: int | None
) -> ChangeState:
    info, comments = await asyncio.gather(
        client.get_change(change, CHANGE_OPTIONS),
        client.list_comments(change, enable_context=True, context_padding=CONTEXT_PADDING),
    )
    return ChangeState(
        host=host_of(client.base_url),
        bot_account_id=bot_account_id,
        change=info,
        comments=comments,
    )


async def fetch_patchset_diff(
    client: GerritClient, change_number: int, patch_set: int
) -> PatchSetDiff:
    files = await client.list_files(change_number, patch_set)
    text_paths = [path for path, info in files.items() if not info.binary]
    diffs = await asyncio.gather(
        *(client.get_diff(change_number, patch_set, path) for path in text_paths)
    )
    return PatchSetDiff(
        patch_set=patch_set, files=files, diffs=dict(zip(text_paths, diffs, strict=True))
    )


async def fetch_snapshot(
    client: GerritClient,
    state: ChangeState,
    capabilities: Capabilities,
    *,
    anchor_patch_set: int | None = None,
    guideline_files: Sequence[str] = (),
) -> ChangeSnapshot:
    number = state.change.number
    current_ps = state.change.current_patch_set
    current = await fetch_patchset_diff(client, number, current_ps)
    anchor: PatchSetDiff | None = None
    ported: dict[str, list[CommentInfo]] = {}
    if anchor_patch_set is not None:
        if anchor_patch_set == current_ps:
            anchor = current
        else:
            anchor = await fetch_patchset_diff(client, number, anchor_patch_set)
        ported = await client.list_ported_comments(number, current_ps)
    guidelines = None
    for path in guideline_files:
        guidelines = await client.get_branch_file(state.change.project, state.change.branch, path)
        if guidelines:
            break
    return ChangeSnapshot(
        state=state,
        capabilities=capabilities,
        current=current,
        anchor=anchor,
        ported_comments=ported,
        guidelines=guidelines,
    )
