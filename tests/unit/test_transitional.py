from gerrit_reviewer.agent.context import build_context
from gerrit_reviewer.diffmodel.hunks import build_file_diff
from gerrit_reviewer.diffmodel.interdiff import HunkKind, transition
from tests.factories import (
    BOT,
    OWNER,
    REVIEWER,
    bot_review,
    change,
    comment,
    comment_map,
    patch_set,
    snapshot,
)
from tests.helpers import make_diff

HEAD = ["  int filler;"] * 789 + ["struct Ctx : CommonLinkerContext {"] + ["  int x;"] * 10
BASE_TAIL = [
    "  // Pointer to the output of the embedded unoptimized dynamic debugging",
    "  // relocatable link.",
    "  std::unique_ptr<llvm::FileOutputBuffer> dynDbgOutput;",
    "};",
    "",
    "// The first two elements of versionDefinitions represent VER_NDX_LOCAL",
    "// and VER_NDX_GLOBAL.",
]
MUTEX = [
    "  // Mutex pool used by ObjFile::maybeCreateDynDbgGCInfo(). Use a pool of",
    "  // mutexes rather than one per object file.",
    "  std::vector<std::mutex> dynDbgGCMutexPool;",
]
PS1_ADDED = [
    "  // GC roots for the dynamic debugging relocatable link.",
    "  SmallVector<llvm::StringRef, 0> dynDbgGCRoots;",
    *MUTEX,
]
PS2_ADDED = [
    '  // The "inner" GC roots for the dynamic debugging relocatable link.',
    "  SmallVector<llvm::StringRef, 0> dynDbgInnerGCRoots;",
    *MUTEX,
]
PATH = "lld/ELF/Config.h"


def text(added: list[str]) -> str:
    return "\n".join(HEAD + BASE_TAIL[:3] + added + BASE_TAIL[3:])


BASE = "\n".join(HEAD + BASE_TAIL)

# The talk's slide 38, with the reviewer's thread started by the bot itself.
EXPECTED = """\
Modifying "lld/ELF/Config.h"

Hunk (superseded)
@@@ struct Ctx : CommonLinkerContext {
801 |  // Pointer to the output of the embedded unoptimized dynamic debugging
802 |  // relocatable link.
803 |  std::unique_ptr<llvm::FileOutputBuffer> dynDbgOutput;
804 +  // GC roots for the dynamic debugging relocatable link.
805 +  SmallVector<llvm::StringRef, 0> dynDbgGCRoots;
806 +  // Mutex pool used by ObjFile::maybeCreateDynDbgGCInfo(). Use a pool of
807 +  // mutexes rather than one per object file.
808 +  std::vector<std::mutex> dynDbgGCMutexPool;
809 |};
810 |
811 |// The first two elements of versionDefinitions represent VER_NDX_LOCAL

Discussion
-- from you (comment c1, line 805)
    could we call this `innerDynDbgGCRoots`? It would then be obvious at the call
    site that these were for the inner object.
-- from Owner
    I'll probably go with `dynDbgInnerGCRoots`.

Hunk (new)
@@@ struct Ctx : CommonLinkerContext {
801 |  // Pointer to the output of the embedded unoptimized dynamic debugging
802 |  // relocatable link.
803 |  std::unique_ptr<llvm::FileOutputBuffer> dynDbgOutput;
804 +  // The "inner" GC roots for the dynamic debugging relocatable link.
805 +  SmallVector<llvm::StringRef, 0> dynDbgInnerGCRoots;
806 +  // Mutex pool used by ObjFile::maybeCreateDynDbgGCInfo(). Use a pool of
807 +  // mutexes rather than one per object file.
808 +  std::vector<std::mutex> dynDbgGCMutexPool;
809 |};
810 |
811 |// The first two elements of versionDefinitions represent VER_NDX_LOCAL
"""


def follow_up_snapshot(*extra_comments, ps2=PS2_ADDED, messages=None, ported=None):
    thread = [
        comment(
            "c1",
            PATH,
            1,
            805,
            BOT,
            "could we call this `innerDynDbgGCRoots`? It would then be obvious at the call\n"
            "site that these were for the inner object.",
            minute=1,
        ),
        comment(
            "c2",
            PATH,
            1,
            805,
            OWNER,
            "I'll probably go with `dynDbgInnerGCRoots`.",
            minute=20,
            reply_to="c1",
        ),
    ]
    info = change(
        patch_sets={1: "REWORK", 2: "REWORK"},
        messages=messages or [bot_review("m1", 10, 1)],
    )
    return snapshot(
        patch_set(2, {PATH: (BASE, text(ps2))}),
        anchor=patch_set(1, {PATH: (BASE, text(PS1_ADDED))}),
        info=info,
        comments=comment_map(*thread, *extra_comments),
        ported=ported,
    )


def test_slide_38_layout():
    ctx = build_context(follow_up_snapshot(), "follow_up", context_lines=3, tag_prefix="ai-review")
    assert ctx.view.text == EXPECTED
    assert ctx.header.endswith("You reviewed patch set 1 before; this is patch set 2.")
    ref = ctx.threads.get("c1")
    assert ref is not None and ref.own and ref.unresolved and ref.needs_action
    assert (ref.last_comment_id, ref.patch_set, ref.line) == ("c2", 1, 805)
    # Only current hunks are commentable.
    assert (
        ctx.view.anchors.text(PATH, 805) == "  SmallVector<llvm::StringRef, 0> dynDbgInnerGCRoots;"
    )


def test_unchanged_hunk_keeps_thread_without_requiring_action():
    snap = follow_up_snapshot(ps2=PS1_ADDED)
    ctx = build_context(snap, "follow_up", context_lines=3, tag_prefix="ai-review")
    assert "\nHunk\n@@@ struct Ctx" in ctx.view.text
    assert "superseded" not in ctx.view.text
    # The owner replied after the review, so the bot must still decide.
    assert ctx.threads.get("c1").needs_action


def test_resolved_thread_and_human_thread_rendering():
    human = comment("h1", PATH, 2, 803, REVIEWER, "Is this owned?", minute=25)
    resolved_reply = comment(
        "c3", PATH, 1, 805, OWNER, "Done", minute=30, reply_to="c2", unresolved=False
    )
    ctx = build_context(
        follow_up_snapshot(human, resolved_reply),
        "follow_up",
        context_lines=3,
        tag_prefix="ai-review",
    )
    assert "Discussion (marked resolved)\n-- from you (comment c1, line 805)" in ctx.view.text
    assert (
        "Discussion\n-- from Reviewer (comment h1, line 803)\n    Is this owned?" in ctx.view.text
    )
    assert not ctx.threads.get("c1").needs_action
    assert not ctx.threads.get("h1").own


def test_lost_anchor_becomes_past_discussion():
    old = comment(
        "p1",
        "gone.c",
        1,
        2,
        BOT,
        "Shouldn't that be in the other patch?",
        minute=2,
        context=[(1, "using std::in_place_index;"), (2, "using std::constant_wrapper;")],
    )
    ctx = build_context(
        follow_up_snapshot(old), "follow_up", context_lines=3, tag_prefix="ai-review"
    )
    assert ctx.view.text.endswith(
        'Past discussion on "gone.c"\n'
        "(old hunk, baseline lost track)\n"
        " using std::in_place_index;\n"
        " using std::constant_wrapper;\n"
        "\n"
        "-- from you (comment p1)\n"
        "    Shouldn't that be in the other patch?\n"
    )
    assert ctx.threads.get("p1").needs_action


def test_ported_comment_from_older_patch_set_is_placed():
    old = comment("o1", PATH, 0, 790, REVIEWER, "old remark", minute=2)
    ported = comment("o1", PATH, 2, 805, REVIEWER, "old remark", minute=2)
    ctx = build_context(
        follow_up_snapshot(old, ported=comment_map(ported)),
        "follow_up",
        context_lines=3,
        tag_prefix="ai-review",
    )
    assert "-- from Reviewer (comment o1, line 805)" in ctx.view.text


def test_change_level_section():
    from tests.factories import message

    msgs = [bot_review("m1", 10, 1), message("m2", OWNER, 25, "Patch Set 2:\n\nPTAL", ps=2)]
    level = comment("pl", "/PATCHSET_LEVEL", 2, None, OWNER, "Updated per review", minute=26)
    ctx = build_context(
        follow_up_snapshot(level, messages=msgs),
        "follow_up",
        context_lines=3,
        tag_prefix="ai-review",
    )
    assert ctx.view.text.startswith(
        "Change-level discussion\n\n"
        "Discussion\n-- from Owner (comment pl)\n    Updated per review\n\n"
        "Change messages since your last review\n"
        "-- from Owner (patch set 2)\n    Patch Set 2:\n\n    PTAL\n"
    )


def test_superseded_hunk_without_replacement_and_new_file():
    prev = build_file_diff("f.c", None, make_diff("a\nb\nc\nd", "a\nB\nc\nd"), context=1)
    cur = build_file_diff("f.c", None, make_diff("a\nb\nc\nd", "a\nb\nc\nd"), context=1)
    tr = transition("f.c", prev, cur)
    assert [e.kind for e in tr.entries] == [HunkKind.SUPERSEDED]
    added = build_file_diff("n.c", None, make_diff(None, "x"), context=1)
    assert [e.kind for e in transition("n.c", None, added).entries] == [HunkKind.NEW]
