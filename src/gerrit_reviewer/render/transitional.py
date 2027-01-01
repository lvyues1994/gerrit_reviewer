"""Follow-up view: hunks labeled by how they changed since the last review, with discussions.

Format (from the purecpp 2026 talk): each hunk is preceded by ``Hunk``, ``Hunk (superseded)``
or ``Hunk (new)``; ``Discussion`` blocks follow the hunk they belong to; threads whose code can
no longer be located become ``Past discussion on "<path>"`` blocks.
"""

from __future__ import annotations

from collections.abc import Sequence

from gerrit_reviewer.diffmodel.hunks import FileDiff
from gerrit_reviewer.diffmodel.interdiff import FileTransition, HunkKind
from gerrit_reviewer.diffmodel.placement import PlacedThread, Placement
from gerrit_reviewer.diffmodel.threads import AuthorKind
from gerrit_reviewer.gerrit.models import ChangeMessageInfo
from gerrit_reviewer.ledger import Watermark
from gerrit_reviewer.render.anchors import AnchorIndex, ThreadIndex, ThreadRef
from gerrit_reviewer.render.format import content_note, file_heading, quote_path, render_hunk
from gerrit_reviewer.render.numbered import RenderedView, register_file_anchors

SELF_LABEL = "you"
LOST_ANCHOR_NOTE = "(old hunk, baseline lost track)"


def _indent(text: str | None) -> list[str]:
    return [f"    {line}" if line else "" for line in (text or "").splitlines() or [""]]


def _status(pt: PlacedThread) -> str:
    return "" if pt.thread.unresolved else " (marked resolved)"


def _comment_lines(pt: PlacedThread, *, with_line: bool) -> list[str]:
    thread = pt.thread
    lines: list[str] = []
    for position, comment in enumerate(thread.comments):
        kind = thread.kind_of(comment)
        author = (
            SELF_LABEL
            if kind == AuthorKind.SELF
            else (comment.author.label if comment.author else "Gerrit")
        )
        if position == 0:
            ref = f"comment {comment.id}"
            if with_line and pt.display_line is not None:
                ref += f", line {pt.display_line}"
            lines.append(f"-- from {author} ({ref})")
        else:
            lines.append(f"-- from {author}")
        lines.extend(_indent(comment.message))
    return lines


def discussion_block(pt: PlacedThread) -> list[str]:
    return [f"Discussion{_status(pt)}", *_comment_lines(pt, with_line=True)]


def past_block(pt: PlacedThread) -> list[str]:
    thread = pt.thread
    lines = [f"Past discussion on {quote_path(thread.path)}{_status(pt)}", LOST_ANCHOR_NOTE]
    context = [f" {cl.context_line}" for cl in thread.root.context_lines]
    if context:
        lines.extend(context)
        lines.append("")
    lines.extend(_comment_lines(pt, with_line=False))
    return lines


def _message_block(messages: Sequence[ChangeMessageInfo]) -> list[str]:
    lines = ["Change messages since your last review"]
    for message in messages:
        author = message.author.label if message.author else "Gerrit"
        suffix = f" (patch set {message.revision_number})" if message.revision_number else ""
        lines.append(f"-- from {author}{suffix}")
        lines.extend(_indent(message.message))
    return lines


def render_transitional(
    transitions: Sequence[FileTransition],
    placement: Placement,
    *,
    current_files: Sequence[FileDiff],
    change_messages: Sequence[ChangeMessageInfo],
    since: Watermark | None,
) -> tuple[RenderedView, ThreadIndex]:
    anchors = AnchorIndex()
    for fd in current_files:
        register_file_anchors(anchors, fd)

    sections: list[str] = []
    if placement.change_level or change_messages:
        lines = ["Change-level discussion"]
        for pt in placement.change_level:
            lines += ["", *discussion_block(pt)]
        if change_messages:
            lines += ["", *_message_block(change_messages)]
        sections.append("\n".join(lines))

    hunk_count = 0
    for tr in transitions:
        fd = tr.current or tr.previous
        assert fd is not None
        lines = [file_heading(fd)]
        note = (
            content_note(tr.current)
            if tr.current is not None
            else "(no longer changed by this change)"
        )
        for pt in placement.file_level.get(tr.path, []):
            lines += ["", *discussion_block(pt)]
        if note:
            lines.append(note)
        for position, entry in enumerate(tr.entries):
            if note and entry.kind != HunkKind.SUPERSEDED:
                continue
            lines += ["", entry.kind.value, *render_hunk(entry.hunk)]
            hunk_count += 1
            if entry.kind != HunkKind.SUPERSEDED:
                for line in entry.hunk.lines:
                    if line.new_no is not None:
                        anchors.add(tr.path, line.new_no, line.text)
            for pt in placement.after_entry.get((tr.path, position), []):
                lines += ["", *discussion_block(pt)]
        sections.append("\n".join(lines))

    for pt in placement.past:
        sections.append("\n".join(past_block(pt)))

    view = RenderedView(
        text="\n\n".join(sections) + "\n",
        anchors=anchors,
        file_count=len(transitions),
        hunk_count=hunk_count,
    )
    return view, build_thread_index(placement, since)


def build_thread_index(placement: Placement, since: Watermark | None) -> ThreadIndex:
    index = ThreadIndex()
    for pt in placement.all():
        thread = pt.thread
        last = thread.last
        code_moved = pt.where == "past" or pt.entry_kind in (HunkKind.SUPERSEDED, HunkKind.NEW)
        comment_range = last.range or thread.root.range
        index.add(
            ThreadRef(
                root_id=thread.id,
                last_comment_id=last.id,
                patch_set=last.patch_set or thread.patch_set,
                path=thread.path,
                side=last.side or thread.root.side,
                line=last.line or thread.root.line,
                range_=comment_range.to_json() if comment_range else None,
                own=thread.own,
                unresolved=thread.unresolved,
                needs_action=thread.own
                and thread.unresolved
                and (bool(thread.human_comments_after(since)) or code_moved),
            )
        )
    return index
