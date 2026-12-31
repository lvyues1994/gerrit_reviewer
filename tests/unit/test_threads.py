from gerrit_reviewer.diffmodel.threads import build_threads
from gerrit_reviewer.gerrit.models import parse_timestamp
from gerrit_reviewer.ledger import MessageKind, bot_messages, make_tag, parse_tag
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
    since = parse_timestamp("2026-12-01 10:02:00.000000000")
    assert [c.id for c in by_id["r"].human_comments_after(since)] == ["x"]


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
