"""Line-level formatting shared by every text view given to the model.

Format (from the purecpp 2026 talk): right-aligned new-file line number, a space, a marker
(``|`` unchanged, ``+`` added, ``-`` deleted) and the source text with nothing in between.
Deleted lines show dots instead of a number; a hunk starts with ``@`` repeated to the width
of its line numbers, followed by the enclosing function or declaration.
"""

from __future__ import annotations

from collections.abc import Iterable

from gerrit_reviewer.diffmodel.hunks import FileDiff, FileStatus, Hunk


def quote_path(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def file_heading(fd: FileDiff) -> str:
    match fd.status:
        case FileStatus.ADDED:
            return f"Adding {quote_path(fd.path)}"
        case FileStatus.DELETED:
            return f"Deleting {quote_path(fd.path)}"
        case FileStatus.RENAMED:
            return f"Renaming {quote_path(fd.path)} from {quote_path(fd.old_path or '?')}"
        case FileStatus.COPIED:
            return f"Copying {quote_path(fd.path)} from {quote_path(fd.old_path or '?')}"
        case _:
            return f"Modifying {quote_path(fd.path)}"


def number_width(numbers: Iterable[int]) -> int:
    return max((len(str(n)) for n in numbers), default=1)


def format_line(line_no: int | None, marker: str, text: str, width: int) -> str:
    number = str(line_no).rjust(width) if line_no is not None else "." * width
    return f"{number} {marker}{text}"


def render_hunk(hunk: Hunk) -> list[str]:
    numbers = hunk.new_numbers or hunk.old_numbers
    width = number_width(numbers)
    head = "@" * width + (f" {hunk.heading}" if hunk.heading else "")
    return [head] + [
        format_line(line.new_no, line.marker.value, line.text, width) for line in hunk.lines
    ]


def content_note(fd: FileDiff) -> str | None:
    """One-line explanation when a file's content is not rendered."""
    if fd.note:
        return f"({fd.note}, content not shown)"
    if fd.status == FileStatus.DELETED:
        count = fd.old_line_count if fd.old_line_count is not None else len(fd.old_text)
        return f"(file deleted, {count} lines not shown)"
    if not fd.hunks:
        return "(no content changes)"
    return None
