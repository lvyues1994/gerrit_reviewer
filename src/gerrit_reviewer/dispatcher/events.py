"""Change events from every source, normalized for the scheduler."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from gerrit_reviewer.planner import project_allowed

# Events that can make a review due. The planner decides whether one actually is.
SCHEDULING_EVENTS = frozenset(
    {
        "patchset-created",
        "comment-added",
        "reviewer-added",
        "wip-state-changed",
        "private-state-changed",
        "change-restored",
        "hashtags-changed",
    }
)
CLOSING_EVENTS = frozenset({"change-merged", "change-abandoned", "change-deleted"})
STREAM_SUBSCRIPTIONS = sorted(SCHEDULING_EVENTS | CLOSING_EVENTS)
# Pseudo events from the poller and from CI triggers.
POLL = "poll"
TRIGGER = "trigger"

_ACTOR_KEYS = (
    "author",
    "uploader",
    "adder",
    "changer",
    "restorer",
    "editor",
    "submitter",
    "abandoner",
    "deleter",
)


@dataclass(frozen=True)
class ChangeEvent:
    kind: str
    change_number: int
    project: str | None
    # Username of whoever caused the event, when the source says.
    actor: str | None
    source: str

    @property
    def closes_change(self) -> bool:
        return self.kind in CLOSING_EVENTS

    @property
    def reason(self) -> str:
        return f"{self.source}:{self.kind}"


def parse_gerrit_event(payload: dict[str, Any], source: str) -> ChangeEvent | None:
    """Parse a stream-events / webhooks event; None for events about no change."""
    change = payload.get("change")
    if not isinstance(change, dict) or change.get("number") is None:
        return None
    actor = None
    for key in _ACTOR_KEYS:
        account = payload.get(key)
        if isinstance(account, dict) and account.get("username"):
            actor = account["username"]
            break
    return ChangeEvent(
        kind=str(payload.get("type", "")),
        change_number=int(change["number"]),
        project=change.get("project"),
        actor=actor,
        source=source,
    )


def is_relevant(event: ChangeEvent, *, bot_username: str | None, projects: list[str]) -> bool:
    if event.kind not in SCHEDULING_EVENTS | CLOSING_EVENTS | {POLL, TRIGGER}:
        return False
    if bot_username and event.actor == bot_username:
        return False
    return event.project is None or project_allowed(event.project, projects)
