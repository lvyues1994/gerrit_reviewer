"""Classify hunks between the patch set the bot reviewed last (M) and the current one (N).

Each patch set is diffed against its own parent, so rebases do not show up as edits. A current
hunk whose changed lines equal those of a previous hunk is ``Hunk`` (unchanged); the rest of the
current hunks are ``Hunk (new)`` and the rest of the previous ones ``Hunk (superseded)``.
Superseded hunks are placed right before the new hunk that replaced them.
"""

from __future__ import annotations

import difflib
from collections import defaultdict, deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cached_property

from gerrit_reviewer.diffmodel.hunks import FileDiff, Hunk

PAIRING_SLACK = 2


class HunkKind(StrEnum):
    UNCHANGED = "Hunk"
    SUPERSEDED = "Hunk (superseded)"
    NEW = "Hunk (new)"


@dataclass
class HunkEntry:
    kind: HunkKind
    hunk: Hunk
    # Index in the current hunks (UNCHANGED, NEW) or in the previous hunks (SUPERSEDED).
    index: int
    # UNCHANGED: the matching previous hunk.
    old_index: int | None = None


class LineMap:
    """Maps new-side line numbers of the previous patch set to the current patch set."""

    def __init__(
        self,
        previous: FileDiff | None,
        current: FileDiff | None,
        pairs: Sequence[tuple[Hunk, Hunk]],
    ) -> None:
        self._previous = previous
        self._current = current
        self._pairs = sorted(
            ((p, c) for p, c in pairs if p.new_start is not None and c.new_start is not None),
            key=lambda pc: pc[0].new_start or 0,
        )

    @cached_property
    def _opcodes(self) -> Sequence[tuple[str, int, int, int, int]] | None:
        prev, cur = self._previous, self._current
        if prev is None or cur is None:
            return None
        if not (prev.new_content_complete and cur.new_content_complete):
            return None
        a = [prev.new_text[i] for i in range(1, (prev.new_line_count or 0) + 1)]
        b = [cur.new_text[i] for i in range(1, (cur.new_line_count or 0) + 1)]
        return difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes()

    def map(self, line_no: int) -> tuple[int, bool]:
        """Return the corresponding current line and whether the mapping is exact."""
        if self._current is None:
            return line_no, False
        opcodes = self._opcodes
        if opcodes is not None:
            index = line_no - 1
            for tag, i1, i2, j1, _j2 in opcodes:
                if i1 <= index < i2:
                    if tag == "equal":
                        return j1 + (index - i1) + 1, True
                    return j1 + 1, False
            return max(line_no, 1), False
        offset, exact = 0, False
        for prev_hunk, cur_hunk in self._pairs:
            assert prev_hunk.new_start is not None and cur_hunk.new_start is not None
            if prev_hunk.new_start > line_no:
                break
            offset = cur_hunk.new_start - prev_hunk.new_start
            exact = prev_hunk.contains_new(line_no)
        return line_no + offset, exact


@dataclass
class FileTransition:
    path: str
    previous: FileDiff | None
    current: FileDiff | None
    entries: list[HunkEntry] = field(default_factory=list)
    line_map: LineMap | None = None

    def entry_of_current(self, index: int) -> int | None:
        for position, entry in enumerate(self.entries):
            if entry.kind != HunkKind.SUPERSEDED and entry.index == index:
                return position
        return None

    def entry_of_superseded(self, index: int) -> int | None:
        for position, entry in enumerate(self.entries):
            if entry.kind == HunkKind.SUPERSEDED and entry.index == index:
                return position
        return None

    def current_index_of_previous(self, index: int) -> int | None:
        for entry in self.entries:
            if entry.kind == HunkKind.UNCHANGED and entry.old_index == index:
                return entry.index
        return None

    def current_entry_containing(self, line_no: int) -> int | None:
        for position, entry in enumerate(self.entries):
            if entry.kind != HunkKind.SUPERSEDED and entry.hunk.contains_new(line_no):
                return position
        return None

    def previous_hunk_containing(self, line_no: int) -> int | None:
        if self.previous is None:
            return None
        for index, hunk in enumerate(self.previous.hunks):
            if hunk.contains_new(line_no):
                return index
        return None


def transition(path: str, previous: FileDiff | None, current: FileDiff | None) -> FileTransition:
    prev_hunks = previous.hunks if previous else ()
    cur_hunks = current.hunks if current else ()

    available: dict[tuple, deque[int]] = defaultdict(deque)
    for i, hunk in enumerate(prev_hunks):
        available[hunk.signature].append(i)
    matched: dict[int, int] = {}  # current index -> previous index
    for j, hunk in enumerate(cur_hunks):
        queue = available.get(hunk.signature)
        if queue:
            matched[j] = queue.popleft()
    matched_prev = set(matched.values())
    line_map = LineMap(
        previous, current, [(prev_hunks[i], cur_hunks[j]) for j, i in matched.items()]
    )

    # Decide where each superseded hunk goes: before the current hunk it overlaps (its
    # replacement) or, failing that, before the first current hunk that follows it.
    unmatched_cur = [j for j in range(len(cur_hunks)) if j not in matched]
    before: dict[int, list[int]] = defaultdict(list)
    trailing: list[int] = []
    for i, hunk in enumerate(prev_hunks):
        if i in matched_prev:
            continue
        start = hunk.new_start if hunk.new_start is not None else 1
        end = hunk.new_end if hunk.new_end is not None else start
        mapped_start, _ = line_map.map(start)
        mapped_end, _ = line_map.map(end)
        target = next(
            (
                j
                for j in unmatched_cur
                if (cur_hunks[j].new_start or 0) <= mapped_end + PAIRING_SLACK
                and (cur_hunks[j].new_end or 0) >= mapped_start - PAIRING_SLACK
            ),
            None,
        )
        if target is None:
            target = next(
                (j for j, h in enumerate(cur_hunks) if (h.new_start or 0) > mapped_start), None
            )
        if target is None:
            trailing.append(i)
        else:
            before[target].append(i)

    entries: list[HunkEntry] = []
    for j, hunk in enumerate(cur_hunks):
        entries.extend(HunkEntry(HunkKind.SUPERSEDED, prev_hunks[i], i) for i in before.get(j, []))
        if j in matched:
            entries.append(HunkEntry(HunkKind.UNCHANGED, hunk, j, old_index=matched[j]))
        else:
            entries.append(HunkEntry(HunkKind.NEW, hunk, j))
    entries.extend(HunkEntry(HunkKind.SUPERSEDED, prev_hunks[i], i) for i in trailing)
    return FileTransition(path, previous, current, entries, line_map)


def transitions(
    previous_files: Sequence[FileDiff], current_files: Sequence[FileDiff]
) -> list[FileTransition]:
    previous_by_path = {fd.path: fd for fd in previous_files}
    current_paths = {fd.path for fd in current_files}
    result = [transition(fd.path, previous_by_path.get(fd.path), fd) for fd in current_files]
    for fd in previous_files:
        if fd.path not in current_paths:
            result.append(transition(fd.path, fd, None))
    return result
