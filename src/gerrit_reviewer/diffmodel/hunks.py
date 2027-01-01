"""Hunk model built from Gerrit ``DiffInfo``.

Gerrit's Get Diff endpoint returns every common line (``ab``) except where it elides large
regions with ``skip``; this module trims context itself and keeps line numbers for both sides.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from gerrit_reviewer.gerrit.models import DiffInfo, FileInfo

COMMIT_MSG = "/COMMIT_MSG"
MERGE_LIST = "/MERGE_LIST"
PATCHSET_LEVEL = "/PATCHSET_LEVEL"
HEADING_MAX_CHARS = 80


class Marker(StrEnum):
    CONTEXT = "|"
    ADDED = "+"
    DELETED = "-"


class FileStatus(StrEnum):
    MODIFIED = "MODIFIED"
    ADDED = "ADDED"
    DELETED = "DELETED"
    RENAMED = "RENAMED"
    COPIED = "COPIED"
    REWRITTEN = "REWRITTEN"


_STATUS_BY_CODE = {
    None: FileStatus.MODIFIED,
    "M": FileStatus.MODIFIED,
    "A": FileStatus.ADDED,
    "D": FileStatus.DELETED,
    "R": FileStatus.RENAMED,
    "C": FileStatus.COPIED,
    "W": FileStatus.REWRITTEN,
}
_STATUS_BY_CHANGE_TYPE = {
    "MODIFIED": FileStatus.MODIFIED,
    "ADDED": FileStatus.ADDED,
    "DELETED": FileStatus.DELETED,
    "RENAMED": FileStatus.RENAMED,
    "COPIED": FileStatus.COPIED,
    "REWRITE": FileStatus.REWRITTEN,
}


@dataclass(frozen=True, slots=True)
class DiffLine:
    marker: Marker
    text: str
    old_no: int | None
    new_no: int | None


@dataclass(frozen=True, slots=True)
class _Gap:
    """Lines Gerrit omitted (``skip``); their text is unknown."""

    count: int


@dataclass(frozen=True)
class Hunk:
    lines: tuple[DiffLine, ...]
    heading: str = ""

    @property
    def new_numbers(self) -> list[int]:
        return [line.new_no for line in self.lines if line.new_no is not None]

    @property
    def new_start(self) -> int | None:
        numbers = self.new_numbers
        return numbers[0] if numbers else None

    @property
    def new_end(self) -> int | None:
        numbers = self.new_numbers
        return numbers[-1] if numbers else None

    @property
    def old_numbers(self) -> list[int]:
        return [line.old_no for line in self.lines if line.old_no is not None]

    @property
    def signature(self) -> tuple[tuple[str, str], ...]:
        """The changed lines only; equal signatures mean the same edit."""
        return tuple(
            (line.marker.value, line.text) for line in self.lines if line.marker != Marker.CONTEXT
        )

    def contains_new(self, line_no: int) -> bool:
        start, end = self.new_start, self.new_end
        return start is not None and end is not None and start <= line_no <= end


@dataclass(frozen=True)
class FileDiff:
    path: str
    status: FileStatus
    old_path: str | None = None
    hunks: tuple[Hunk, ...] = ()
    # Why the content is not shown, e.g. "binary file".
    note: str | None = None
    new_text: dict[int, str] = field(default_factory=dict)
    old_text: dict[int, str] = field(default_factory=dict)
    new_line_count: int | None = None
    old_line_count: int | None = None
    # Last line of the header Gerrit generates for /COMMIT_MSG (0 if none).
    header_end: int = 0

    @property
    def is_magic(self) -> bool:
        return self.path.startswith("/")

    @property
    def new_content_complete(self) -> bool:
        return self.new_line_count is not None and len(self.new_text) == self.new_line_count


def file_status(file_info: FileInfo | None, diff: DiffInfo | None) -> FileStatus:
    if file_info is not None:
        return _STATUS_BY_CODE.get(file_info.status, FileStatus.MODIFIED)
    if diff is not None:
        return _STATUS_BY_CHANGE_TYPE.get(diff.change_type, FileStatus.MODIFIED)
    return FileStatus.MODIFIED


def _content_type(diff: DiffInfo) -> str:
    meta = diff.meta_b or diff.meta_a
    return (meta.content_type or "") if meta else ""


def build_file_diff(
    path: str,
    file_info: FileInfo | None,
    diff: DiffInfo | None,
    *,
    context: int = 3,
) -> FileDiff:
    status = file_status(file_info, diff)
    old_path = file_info.old_path if file_info else None
    if (file_info is not None and file_info.binary) or (diff is not None and diff.binary):
        return FileDiff(path, status, old_path, note="binary file")
    if diff is None:
        return FileDiff(path, status, old_path, note="diff not available")
    if _content_type(diff) == "x-git/gitlink":
        return FileDiff(path, status, old_path, note="submodule")

    entries: list[DiffLine | _Gap] = []
    # New-side line number at which each entry sits (deleted lines sit before the next new line).
    positions: list[int] = []
    old_no = new_no = 1
    for chunk in diff.content:
        if chunk.skip:
            entries.append(_Gap(chunk.skip))
            positions.append(new_no)
            old_no += chunk.skip
            new_no += chunk.skip
            continue
        if chunk.ab is not None:
            for text in chunk.ab:
                entries.append(DiffLine(Marker.CONTEXT, text, old_no, new_no))
                positions.append(new_no)
                old_no += 1
                new_no += 1
            continue
        for text in chunk.a or []:
            entries.append(DiffLine(Marker.DELETED, text, old_no, None))
            positions.append(new_no)
            old_no += 1
        for text in chunk.b or []:
            entries.append(DiffLine(Marker.ADDED, text, None, new_no))
            positions.append(new_no)
            new_no += 1

    new_text = {
        e.new_no: e.text for e in entries if isinstance(e, DiffLine) and e.new_no is not None
    }
    old_text = {
        e.old_no: e.text for e in entries if isinstance(e, DiffLine) and e.old_no is not None
    }
    new_count = diff.meta_b.lines if diff.meta_b and diff.meta_b.lines is not None else new_no - 1
    old_count = diff.meta_a.lines if diff.meta_a and diff.meta_a.lines is not None else old_no - 1
    if status == FileStatus.DELETED:
        new_count = 0
    if status == FileStatus.ADDED:
        old_count = 0

    hunks = tuple(
        Hunk(
            lines=tuple(entries[i] for i in run),  # type: ignore[misc]
            heading="" if path.startswith("/") else _heading(new_text, positions[run[0]]),
        )
        for run in _hunk_runs(entries, context)
    )
    return FileDiff(
        path=path,
        status=status,
        old_path=old_path,
        hunks=hunks,
        new_text=new_text,
        old_text=old_text,
        new_line_count=new_count,
        old_line_count=old_count,
        header_end=_commit_msg_header_end(new_text) if path == COMMIT_MSG else 0,
    )


def _hunk_runs(entries: list[DiffLine | _Gap], context: int) -> list[list[int]]:
    keep = [False] * len(entries)
    for i, entry in enumerate(entries):
        if not isinstance(entry, DiffLine) or entry.marker == Marker.CONTEXT:
            continue
        keep[i] = True
        for step in (-1, 1):
            j, remaining = i + step, context
            while 0 <= j < len(entries) and remaining > 0 and isinstance(entries[j], DiffLine):
                keep[j] = True
                remaining -= 1
                j += step
    runs: list[list[int]] = []
    current: list[int] = []
    for i, kept in enumerate(keep):
        if kept:
            current.append(i)
        elif current:
            runs.append(current)
            current = []
    if current:
        runs.append(current)
    return runs


def _heading(new_text: dict[int, str], start: int) -> str:
    """git's default funcname rule: nearest earlier line starting with a letter, '_' or '$'."""
    line_no = start - 1
    while line_no >= 1 and line_no in new_text:
        text = new_text[line_no]
        if text and (text[0] in "_$" or (text[0].isascii() and text[0].isalpha())):
            return text.rstrip()[:HEADING_MAX_CHARS]
        line_no -= 1
    return ""


def _commit_msg_header_end(new_text: dict[int, str]) -> int:
    for line_no in sorted(new_text):
        if new_text[line_no] == "":
            return line_no
    return 0
