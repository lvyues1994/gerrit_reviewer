from gerrit_reviewer.diffmodel.hunks import build_file_diff
from gerrit_reviewer.gerrit.models import DiffContent, DiffInfo, FileInfo
from gerrit_reviewer.render.numbered import render_numbered
from tests.helpers import make_diff

FILLER = [" * filler"] * 110
MULTIBYTE_BEFORE = [
    *FILLER,
    "typedef    char            RCHAR_T;",
    "",
    "/*",
    " * Locale insensitive character category detection.",
    " */",
    "",
]
MULTIBYTE_ADDED = [
    "static __inline int",
    "issptab(CHAR_T ch)",
    "{",
    "\treturn ch == ' ' || ch == '\\t';",
    "}",
    "",
]
MULTIBYTE_AFTER = [
    "static __inline int",
    "isatoz(CHAR_T c)",
    "{",
    "\treturn 'a' <= c && c <= 'z';",
    "}",
]
# Aligned the way git does it (insertion before the existing declaration).
MULTIBYTE_DIFF = DiffInfo(
    content=[
        DiffContent(ab=MULTIBYTE_BEFORE),
        DiffContent(b=MULTIBYTE_ADDED),
        DiffContent(ab=MULTIBYTE_AFTER),
    ]
)

# The talk's slide 18 example, rendered in the numbered format.
MULTIBYTE_EXPECTED = """\
Modifying "common/multibyte.h"
@@@ typedef    char            RCHAR_T;
114 | * Locale insensitive character category detection.
115 | */
116 |
117 +static __inline int
118 +issptab(CHAR_T ch)
119 +{
120 +\treturn ch == ' ' || ch == '\\t';
121 +}
122 +
123 |static __inline int
124 |isatoz(CHAR_T c)
125 |{
"""


def test_talk_example_renders_exactly():
    fd = build_file_diff("common/multibyte.h", None, MULTIBYTE_DIFF)
    view = render_numbered([fd])
    assert view.text == MULTIBYTE_EXPECTED
    assert view.anchors.is_commentable("common/multibyte.h", 121)
    assert view.anchors.text("common/multibyte.h", 120) == "\treturn ch == ' ' || ch == '\\t';"
    assert not view.anchors.is_commentable("common/multibyte.h", 113)
    assert view.anchors.ranges("common/multibyte.h") == [(114, 125)]


def test_deleted_lines_use_dots_and_width_grows():
    old = "\n".join(f"x{i}" for i in range(1, 1003))
    new_lines = old.split("\n")
    new_lines[997:999] = ["y998"]
    fd = build_file_diff("w.c", None, make_diff(old, "\n".join(new_lines)), context=1)
    text = render_numbered([fd]).text.splitlines()
    assert text[1] == "@@@ x996"
    assert text[2:] == [
        "997 |x997",
        "... -x998",
        "... -x999",
        "998 +y998",
        "999 |x1000",
    ]


def test_heading_width_follows_largest_number():
    old = "\n".join(f"x{i}" for i in range(1, 1003))
    new = old.replace("x1001", "z1001")
    fd = build_file_diff("w.c", None, make_diff(old, new), context=2)
    lines = render_numbered([fd]).text.splitlines()
    assert lines[1] == "@@@@ x998"
    assert ".... -x1001" in lines
    assert " 999 |x999" in lines


def test_special_files_are_listed_not_rendered():
    deleted = build_file_diff("gone.c", FileInfo(status="D"), make_diff("a\nb", None))
    binary = build_file_diff("logo.png", FileInfo(status="A", binary=True), None)
    renamed = build_file_diff("new.c", FileInfo(status="R", old_path="old.c"), make_diff("a", "a"))
    view = render_numbered([deleted, binary, renamed])
    assert view.text == (
        'Deleting "gone.c"\n(file deleted, 2 lines not shown)\n\n'
        'Adding "logo.png"\n(binary file, content not shown)\n\n'
        'Renaming "new.c" from "old.c"\n(no content changes)\n'
    )
    assert view.anchors.files["gone.c"].closed_reason == "the file is deleted in this change"
    assert not view.anchors.is_commentable("gone.c", 1)
