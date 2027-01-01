from gerrit_reviewer.diffmodel.hunks import (
    COMMIT_MSG,
    FileStatus,
    Marker,
    build_file_diff,
)
from gerrit_reviewer.gerrit.models import DiffContent, DiffInfo, FileInfo
from tests.helpers import make_diff


def numbered(n: int, prefix: str = " line") -> str:
    return "\n".join(f"{prefix} {i}" for i in range(1, n + 1))


def test_context_trimming_and_line_numbers():
    old = numbered(20)
    new_lines = old.split("\n")
    new_lines[9] = " changed 10"
    fd = build_file_diff("f.c", None, make_diff(old, "\n".join(new_lines)), context=2)
    assert len(fd.hunks) == 1
    hunk = fd.hunks[0]
    assert [(ln.marker, ln.old_no, ln.new_no) for ln in hunk.lines] == [
        (Marker.CONTEXT, 8, 8),
        (Marker.CONTEXT, 9, 9),
        (Marker.DELETED, 10, None),
        (Marker.ADDED, None, 10),
        (Marker.CONTEXT, 11, 11),
        (Marker.CONTEXT, 12, 12),
    ]
    assert fd.new_line_count == 20


def test_nearby_changes_merge_and_distant_changes_split():
    old = numbered(40)
    new_lines = old.split("\n")
    new_lines[4] = " x5"
    new_lines[9] = " x10"  # gap of 4 context lines <= 2*context -> merged
    new_lines[30] = " x31"
    fd = build_file_diff("f.c", None, make_diff(old, "\n".join(new_lines)), context=2)
    assert [(h.new_start, h.new_end) for h in fd.hunks] == [(3, 12), (29, 33)]


def test_heading_uses_git_default_funcname_rule():
    old = "int main(void)\n{\n  int a = 1;\n  int b = 2;\n  return a;\n}"
    new = old.replace("return a;", "return a + b;")
    fd = build_file_diff("m.c", None, make_diff(old, new), context=1)
    assert fd.hunks[0].heading == "int main(void)"


def test_skip_breaks_context_and_keeps_numbering():
    diff = DiffInfo(
        content=[
            DiffContent(ab=["a1", "a2"]),
            DiffContent(skip=100),
            DiffContent(ab=["c103"]),
            DiffContent(a=["old104"], b=["new104", "new105"]),
            DiffContent(ab=["c105"]),
        ]
    )
    fd = build_file_diff("big.c", None, diff, context=3)
    hunk = fd.hunks[0]
    assert [(ln.text, ln.old_no, ln.new_no) for ln in hunk.lines] == [
        ("c103", 103, 103),
        ("old104", 104, None),
        ("new104", None, 104),
        ("new105", None, 105),
        ("c105", 105, 106),
    ]
    # The line before the hunk was skipped by Gerrit, so no heading can be found.
    assert hunk.heading == ""


def test_statuses_and_special_files():
    added = build_file_diff("n.c", FileInfo(status="A"), make_diff(None, "x\ny"))
    assert added.status == FileStatus.ADDED and added.old_line_count == 0
    deleted = build_file_diff("d.c", FileInfo(status="D"), make_diff("x\ny", None))
    assert deleted.status == FileStatus.DELETED and deleted.new_line_count == 0
    renamed = build_file_diff("b.c", FileInfo(status="R", old_path="a.c"), make_diff("x", "x"))
    assert renamed.status == FileStatus.RENAMED and renamed.old_path == "a.c"
    assert renamed.hunks == ()
    binary = build_file_diff("img.png", FileInfo(binary=True), None)
    assert binary.note == "binary file"


def test_commit_msg_header_end_and_no_heading():
    msg = "Parent:     abc (base)\nAuthor:     A <a@x>\n\nSubject line\n\nBody\n"
    fd = build_file_diff(COMMIT_MSG, FileInfo(status="A"), make_diff(None, msg), context=3)
    assert fd.header_end == 3
    assert fd.hunks[0].heading == ""
