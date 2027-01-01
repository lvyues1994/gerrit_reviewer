"""Serializable inputs for planning (ChangeState) and reviewing (ChangeSnapshot)."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from gerrit_reviewer.gerrit.capabilities import Capabilities
from gerrit_reviewer.gerrit.client import ChangeRef, GerritClient
from gerrit_reviewer.gerrit.models import ChangeInfo, CommentInfo, DiffContent, DiffInfo, FileInfo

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
    # Diff of each shown file against the patch set's parent; see compact_to_budget.
    diffs: dict[str, DiffInfo]
    # Files listed without a diff, with the reason.
    omitted: dict[str, str] = Field(default_factory=dict)
    # Set when the change is too large to review; no diffs are fetched then.
    too_large: str | None = None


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


def compact_diff(diff: DiffInfo, keep: int) -> DiffInfo:
    """Keep ``keep`` lines at both ends of long unchanged regions; skip the middle.

    Rendering and line numbering are unchanged as long as ``keep`` exceeds the context lines.
    """
    content: list[DiffContent] = []
    for chunk in diff.content:
        ab = chunk.ab
        if ab is None or len(ab) <= 2 * keep + 1:
            content.append(chunk)
            continue
        content.append(DiffContent(ab=ab[:keep]))
        content.append(DiffContent(skip=len(ab) - 2 * keep))
        content.append(DiffContent(ab=ab[-keep:]))
    return diff.model_copy(update={"content": content})


def _sizes(info: FileInfo) -> tuple[int, int]:
    """Old and new size in bytes; 0 where Gerrit does not say."""
    new = info.size or 0
    old = new - info.size_delta if info.size_delta is not None else new
    return max(old, 0), new


def _diff_bytes(diff: DiffInfo) -> int:
    return sum(
        len(line) + 1
        for chunk in diff.content
        for side in (chunk.ab, chunk.a, chunk.b)
        for line in side or ()
    )


def compact_to_budget(diffs: dict[str, DiffInfo], budget: int, keep: int) -> dict[str, DiffInfo]:
    """Compact the largest files first until the diffs take at most ``budget`` bytes."""
    sizes = {path: _diff_bytes(diff) for path, diff in diffs.items()}
    total = sum(sizes.values())
    result = dict(diffs)
    for path in sorted(diffs, key=sizes.__getitem__, reverse=True):
        if total <= budget:
            break
        result[path] = compact_diff(diffs[path], keep)
        total += _diff_bytes(result[path]) - sizes[path]
    return result


async def fetch_patchset_diff(
    client: GerritClient,
    change_number: int,
    patch_set: int,
    *,
    max_files: int = 300,
    max_changed_lines: int = 20_000,
    max_file_bytes: int = 2_000_000,
    max_total_bytes: int = 50_000_000,
    max_diff_bytes: int = 4_000_000,
    keep_common_lines: int | None = 50,
) -> PatchSetDiff:
    """Diffs of a patch set, compacted beyond ``max_diff_bytes`` unless ``keep_common_lines``
    is None."""
    files = await client.list_files(change_number, patch_set)
    changed = sum((f.lines_inserted or 0) + (f.lines_deleted or 0) for f in files.values())
    too_large = None
    if len(files) > max_files:
        too_large = f"the change touches {len(files)} files (limit {max_files})"
    elif changed > max_changed_lines:
        too_large = f"the change touches {changed} lines (limit {max_changed_lines})"
    omitted = {
        path: f"file too large to show ({max(_sizes(info))} bytes)"
        for path, info in files.items()
        if not info.binary and max(_sizes(info)) > max_file_bytes
    }
    text_paths = [path for path, info in files.items() if not info.binary and path not in omitted]
    total = sum(sum(_sizes(files[path])) for path in text_paths)
    if too_large is None and total > max_total_bytes:
        too_large = f"its files hold {total} bytes (limit {max_total_bytes})"
    if too_large:
        return PatchSetDiff(patch_set=patch_set, files=files, diffs={}, too_large=too_large)
    diffs = await asyncio.gather(
        *(client.get_diff(change_number, patch_set, path) for path in text_paths)
    )
    by_path = dict(zip(text_paths, diffs, strict=True))
    if keep_common_lines is not None:
        by_path = compact_to_budget(by_path, max_diff_bytes, keep_common_lines)
    return PatchSetDiff(patch_set=patch_set, files=files, diffs=by_path, omitted=omitted)


async def fetch_snapshot(
    client: GerritClient,
    state: ChangeState,
    capabilities: Capabilities,
    *,
    anchor_patch_set: int | None = None,
    guideline_files: Sequence[str] = (),
    max_guideline_bytes: int | None = None,
    limits: dict[str, Any] | None = None,
) -> ChangeSnapshot:
    """``limits`` are fetch_patchset_diff's size keyword arguments."""
    number = state.change.number
    current_ps = state.change.current_patch_set
    limits = limits or {}
    current = await fetch_patchset_diff(client, number, current_ps, **limits)
    anchor: PatchSetDiff | None = None
    ported: dict[str, list[CommentInfo]] = {}
    if anchor_patch_set is not None and current.too_large is None:
        if anchor_patch_set == current_ps:
            anchor = current
        else:
            anchor = await fetch_patchset_diff(client, number, anchor_patch_set, **limits)
        ported = await client.list_ported_comments(number, current_ps)
    guidelines = None
    for path in guideline_files:
        guidelines = await client.get_branch_file(
            state.change.project, state.change.branch, path, max_bytes=max_guideline_bytes
        )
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
