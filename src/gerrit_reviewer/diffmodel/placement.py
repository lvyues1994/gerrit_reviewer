"""Attach discussion threads to positions in the follow-up view.

A thread written on the current patch set is located in the current hunks; one written on the
previously reviewed patch set follows its hunk (between ``Hunk (superseded)`` and its replacement
when the code changed); threads of older patch sets use Gerrit's ported positions. Threads that
cannot be located become "Past discussion" with Gerrit's context lines instead of a hunk.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Literal

from gerrit_reviewer.diffmodel.interdiff import FileTransition, HunkKind
from gerrit_reviewer.diffmodel.threads import Thread
from gerrit_reviewer.gerrit.models import CommentInfo, comments_by_path
from gerrit_reviewer.ledger import Watermark

Where = Literal["hunk", "file", "change", "past"]


@dataclass
class PlacedThread:
    thread: Thread
    where: Where
    # Line shown in the root heading, in the numbering of the hunk the thread follows.
    display_line: int | None = None
    entry_kind: HunkKind | None = None


@dataclass
class Placement:
    after_entry: dict[tuple[str, int], list[PlacedThread]] = field(
        default_factory=lambda: defaultdict(list)
    )
    file_level: dict[str, list[PlacedThread]] = field(default_factory=lambda: defaultdict(list))
    change_level: list[PlacedThread] = field(default_factory=list)
    past: list[PlacedThread] = field(default_factory=list)

    def all(self) -> list[PlacedThread]:
        placed = list(self.change_level)
        for items in self.file_level.values():
            placed.extend(items)
        for items in self.after_entry.values():
            placed.extend(items)
        placed.extend(self.past)
        return placed


def place_threads(
    threads: list[Thread],
    transitions: list[FileTransition],
    *,
    anchor_patch_set: int,
    current_patch_set: int,
    ported: dict[str, list[CommentInfo]],
    since: Watermark | None,
) -> Placement:
    by_path = {t.path: t for t in transitions}
    ported_by_id = {c.id: c for c in comments_by_path(ported)}
    placement = Placement()

    for thread in threads:
        if thread.is_patchset_level:
            placement.change_level.append(PlacedThread(thread, "change"))
            continue
        tr = by_path.get(thread.path)
        if thread.side != "PARENT":
            if thread.is_file_level:
                if tr is not None and tr.current is not None:
                    placement.file_level[thread.path].append(PlacedThread(thread, "file"))
                    continue
            elif _place_line_thread(
                placement, thread, tr, by_path, ported_by_id, anchor_patch_set, current_patch_set
            ):
                continue
        if thread.unresolved or thread.has_activity_after(since):
            placement.past.append(PlacedThread(thread, "past", display_line=thread.line))
    return placement


def _place_line_thread(
    placement: Placement,
    thread: Thread,
    tr: FileTransition | None,
    by_path: dict[str, FileTransition],
    ported_by_id: dict[str, CommentInfo],
    anchor_ps: int,
    current_ps: int,
) -> bool:
    line = thread.line
    assert line is not None
    if tr is not None:
        located = _locate(tr, thread.patch_set, line, anchor_ps, current_ps)
        if located is not None:
            position, display = located
            _attach(placement, tr, position, thread, display)
            return True
    if thread.patch_set != current_ps:
        ported = ported_by_id.get(thread.id)
        if ported is not None and ported.path and ported.line:
            target = by_path.get(ported.path)
            if target is not None:
                position = target.current_entry_containing(ported.line)
                if position is not None:
                    _attach(placement, target, position, thread, ported.line)
                    return True
    return False


def _locate(
    tr: FileTransition, patch_set: int, line: int, anchor_ps: int, current_ps: int
) -> tuple[int, int] | None:
    if patch_set == current_ps:
        position = tr.current_entry_containing(line)
        return (position, line) if position is not None else None
    if patch_set != anchor_ps or tr.previous is None:
        return None
    old_index = tr.previous_hunk_containing(line)
    if old_index is None:
        if tr.line_map is None:
            return None
        mapped, exact = tr.line_map.map(line)
        position = tr.current_entry_containing(mapped) if exact else None
        return (position, mapped) if position is not None else None
    new_index = tr.current_index_of_previous(old_index)
    if new_index is None:
        position = tr.entry_of_superseded(old_index)
        return (position, line) if position is not None else None
    position = tr.entry_of_current(new_index)
    if position is None or tr.current is None:
        return None
    return position, _map_within(tr, old_index, new_index, line)


def _map_within(tr: FileTransition, old_index: int, new_index: int, line: int) -> int:
    assert tr.previous is not None and tr.current is not None
    if tr.line_map is not None:
        mapped, exact = tr.line_map.map(line)
        if exact and tr.current.hunks[new_index].contains_new(mapped):
            return mapped
    old_start = tr.previous.hunks[old_index].new_start or line
    new_start = tr.current.hunks[new_index].new_start or line
    return line - old_start + new_start


def _attach(
    placement: Placement, tr: FileTransition, position: int, thread: Thread, display: int
) -> None:
    entry = tr.entries[position]
    placement.after_entry[(tr.path, position)].append(
        PlacedThread(thread, "hunk", display_line=display, entry_kind=entry.kind)
    )
