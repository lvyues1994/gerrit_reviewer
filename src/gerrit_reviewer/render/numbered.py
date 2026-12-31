"""First-review view: every changed file with numbered hunks."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from gerrit_reviewer.diffmodel.hunks import FileDiff, FileStatus
from gerrit_reviewer.render.anchors import AnchorIndex
from gerrit_reviewer.render.format import content_note, file_heading, render_hunk


@dataclass
class RenderedView:
    text: str
    anchors: AnchorIndex
    file_count: int
    hunk_count: int

    @property
    def chars(self) -> int:
        return len(self.text)


def register_file_anchors(anchors: AnchorIndex, fd: FileDiff) -> None:
    """Declare a file of the change; lines are added separately as they are shown."""
    closed = None
    if fd.status == FileStatus.DELETED:
        closed = "the file is deleted in this change"
    elif fd.note:
        closed = f"{fd.note}; its content is not shown"
    anchors.ensure_file(
        fd.path, line_count=fd.new_line_count, header_end=fd.header_end, closed_reason=closed
    )


def render_numbered(files: Sequence[FileDiff]) -> RenderedView:
    anchors = AnchorIndex()
    blocks: list[str] = []
    hunk_count = 0
    for fd in files:
        register_file_anchors(anchors, fd)
        lines = [file_heading(fd)]
        note = content_note(fd)
        if note:
            lines.append(note)
        else:
            for hunk in fd.hunks:
                lines.extend(render_hunk(hunk))
                hunk_count += 1
                for line in hunk.lines:
                    if line.new_no is not None:
                        anchors.add(fd.path, line.new_no, line.text)
        blocks.append("\n".join(lines))
    return RenderedView(
        text="\n\n".join(blocks) + "\n",
        anchors=anchors,
        file_count=len(files),
        hunk_count=hunk_count,
    )
