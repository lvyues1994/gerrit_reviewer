"""Which reviews the bot has published, read back from Gerrit change messages.

Every review message carries the tag ``<prefix>~<kind>~<run_id>``. Gerrit ignores the part
after ``~`` when grouping tags, so all bot messages still count as one tag in the UI.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from gerrit_reviewer.gerrit.models import ChangeInfo, parse_timestamp


class MessageKind(StrEnum):
    REVIEW = "review"
    NOTICE = "notice"


def make_tag(prefix: str, kind: MessageKind, run_id: str) -> str:
    return f"{prefix}~{kind.value}~{run_id}"


def parse_tag(tag: str | None, prefix: str) -> tuple[MessageKind, str | None] | None:
    if not tag:
        return None
    if tag == prefix:
        return MessageKind.REVIEW, None
    if not tag.startswith(prefix + "~"):
        return None
    kind_text, _, run_id = tag[len(prefix) + 1 :].partition("~")
    kind = MessageKind(kind_text) if kind_text in MessageKind._value2member_map_ else None
    if kind is None:
        return MessageKind.REVIEW, kind_text or None
    return kind, run_id or None


@dataclass(frozen=True)
class BotMessage:
    message_id: str
    patch_set: int | None
    date: str
    kind: MessageKind
    run_id: str | None


def bot_messages(change: ChangeInfo, bot_account_id: int | None, prefix: str) -> list[BotMessage]:
    """Bot review and notice messages, oldest first."""
    found: list[BotMessage] = []
    for message in change.messages:
        parsed = parse_tag(message.tag, prefix)
        if parsed is None:
            continue
        author_id = message.author.account_id if message.author else None
        if bot_account_id is not None and author_id != bot_account_id:
            continue
        kind, run_id = parsed
        found.append(BotMessage(message.id, message.revision_number, message.date, kind, run_id))
    return sorted(found, key=lambda m: parse_timestamp(m.date))


def last_review(messages: list[BotMessage]) -> BotMessage | None:
    reviews = [m for m in messages if m.kind == MessageKind.REVIEW]
    return reviews[-1] if reviews else None
