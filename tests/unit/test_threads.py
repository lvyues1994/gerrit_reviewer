from gerrit_reviewer.diffmodel.threads import build_threads
from gerrit_reviewer.ledger import (
    MessageKind,
    Watermark,
    bot_messages,
    make_tag,
    message_positions,
    parse_tag,
)
from tests.factories import BOT, OWNER, REVIEWER, bot_review, change, comment, comment_map, message


def test_threads_follow_reply_chains_and_status_of_last_comment():
    root = comment("r", "a.c", 1, 10, BOT, "Leak?", minute=1)
    reply = comment("x", "a.c", 1, 10, OWNER, "Fixed", minute=3, reply_to="r", unresolved=False)
    other = comment("o", "b.c", 2, 4, REVIEWER, "Typo", minute=2)
    threads = build_threads(comment_map(root, reply, other), BOT)
    by_id = {t.id: t for t in threads}
    assert set(by_id) == {"r", "o"}
    assert [c.id for c in by_id["r"].comments] == ["r", "x"]
    assert by_id["r"].own and not by_id["r"].unresolved
    assert not by_id["o"].own and by_id["o"].unresolved
    assert [c.id for c in by_id["r"].human_comments_after(None)] == ["x"]


def test_orphan_reply_becomes_its_own_root():
    orphan = comment("x", "a.c", 1, 5, OWNER, "?", reply_to="missing")
    assert [t.id for t in build_threads(comment_map(orphan), BOT)] == ["x"]


def test_tags_round_trip_and_foreign_messages_are_ignored():
    tag = make_tag("ai-review", MessageKind.NOTICE, "abc")
    assert tag == "ai-review~notice~abc"
    assert parse_tag(tag, "ai-review") == (MessageKind.NOTICE, "abc")
    assert parse_tag("ai-review", "ai-review") == (MessageKind.REVIEW, None)
    assert parse_tag("ai-reviewer~x", "ai-review") is None
    info = change(
        messages=[
            bot_review("m2", 20, 2),
            message("m1", OWNER, 5, "hi"),
            message("m3", OWNER, 25, "spoof", tag="ai-review~review~zzz"),
            bot_review("m0", 1, 1, kind="notice"),
        ]
    )
    found = bot_messages(info, BOT, "ai-review")
    assert [(m.message_id, m.kind, m.patch_set) for m in found] == [
        ("m0", MessageKind.NOTICE, 1),
        ("m2", MessageKind.REVIEW, 2),
    ]


def test_same_second_activity_is_ordered_by_change_messages():
    # Everything happens within one second, as Gerrit timestamps have whole-second resolution.
    review = bot_review("m1", 9, 2)
    owner_msg = message("m2", OWNER, 9, "Patch Set 2:\n\n(1 comment)", ps=2)
    reply_msg = message("m3", BOT, 9, "review", tag="ai-review~review~r2", ps=2)
    info = change(patch_sets={1: "REWORK", 2: "REWORK"}, messages=[review, owner_msg, reply_msg])
    root = comment("r", "a.c", 2, 40, BOT, "Unused?", minute=9).model_copy(
        update={"change_message_id": "m1"}
    )
    owner = comment("o", "a.c", 2, 40, OWNER, "Used by tests", minute=9, reply_to="r").model_copy(
        update={"change_message_id": "m2"}
    )
    bot = comment(
        "b", "a.c", 2, 40, BOT, "Fair enough", minute=9, reply_to="o", unresolved=False
    ).model_copy(update={"change_message_id": "m3"})
    # The API may list same-second comments in any order.
    (thread,) = build_threads(comment_map(root, bot, owner), BOT, message_positions(info))
    assert [c.id for c in thread.comments] == ["r", "o", "b"]
    assert not thread.unresolved
    first, second = bot_messages(info, BOT, "ai-review")
    assert [c.id for c in thread.human_comments_after(Watermark.at(info, first))] == ["o"]
    assert thread.human_comments_after(Watermark.at(info, second)) == []
