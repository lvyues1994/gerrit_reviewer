"""Factories for Gerrit entities and snapshots used across tests."""

from __future__ import annotations

from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from gerrit_reviewer.gerrit.capabilities import Capabilities
from gerrit_reviewer.gerrit.models import (
    AccountInfo,
    ChangeInfo,
    ChangeMessageInfo,
    CommentInfo,
    CommentRange,
    ContextLine,
    FileInfo,
    RevisionInfo,
)
from gerrit_reviewer.gerrit.snapshot import ChangeSnapshot, ChangeState, PatchSetDiff
from tests.helpers import make_diff

BOT = 1000
OWNER = 1001
REVIEWER = 1002
CI_BOT = 1003

NAMES = {BOT: "AI Reviewer", OWNER: "Owner", REVIEWER: "Reviewer", CI_BOT: "CI"}


def acct(account_id: int) -> AccountInfo:
    tags = ["SERVICE_USER"] if account_id in (BOT, CI_BOT) else []
    return AccountInfo(account_id=account_id, name=NAMES.get(account_id, "User"), tags=tags)


def ts(minute: int) -> str:
    return f"2026-12-01 10:{minute:02d}:00.000000000"


def message(
    msg_id: str,
    author: int,
    minute: int,
    text: str = "",
    *,
    tag: str | None = None,
    ps: int | None = None,
) -> ChangeMessageInfo:
    return ChangeMessageInfo(
        id=msg_id, author=acct(author), date=ts(minute), message=text, tag=tag, revision_number=ps
    )


def bot_review(msg_id: str, minute: int, ps: int, *, kind: str = "review") -> ChangeMessageInfo:
    return message(msg_id, BOT, minute, "review", tag=f"ai-review~{kind}~run{msg_id}", ps=ps)


def comment(
    comment_id: str,
    path: str,
    ps: int,
    line: int | None,
    author: int,
    text: str,
    *,
    minute: int = 0,
    reply_to: str | None = None,
    unresolved: bool | None = True,
    start_line: int | None = None,
    context: list[tuple[int, str]] | None = None,
    side: str | None = None,
) -> CommentInfo:
    rng = None
    if start_line is not None and line is not None:
        rng = CommentRange(start_line=start_line, start_character=0, end_line=line, end_character=5)
    return CommentInfo(
        id=comment_id,
        path=path,
        patch_set=ps,
        line=line,
        range=rng,
        in_reply_to=reply_to,
        message=text,
        updated=ts(minute),
        author=acct(author),
        unresolved=unresolved,
        side=side,
        context_lines=[ContextLine(line_number=n, context_line=t) for n, t in context or []],
    )


def comment_map(*comments: CommentInfo) -> dict[str, list[CommentInfo]]:
    result: dict[str, list[CommentInfo]] = {}
    for item in comments:
        result.setdefault(item.path or "", []).append(item)
    return result


def change(
    *,
    number: int = 42,
    patch_sets: dict[int, str] | None = None,
    messages: list[ChangeMessageInfo] | None = None,
    status: str = "NEW",
    **extra: Any,
) -> ChangeInfo:
    patch_sets = patch_sets or {1: "REWORK"}
    revisions = {
        f"sha{n}": RevisionInfo(number=n, kind=kind) for n, kind in sorted(patch_sets.items())
    }
    return ChangeInfo(
        id=f"proj~main~I{number}",
        project="proj",
        branch="main",
        change_id=f"I{number}",
        subject="Add a feature",
        status=status,
        number=number,
        owner=acct(OWNER),
        current_revision=f"sha{max(patch_sets)}",
        revisions=revisions,
        messages=messages or [],
        **extra,
    )


def patch_set(ps: int, files: dict[str, tuple[str | None, str | None]]) -> PatchSetDiff:
    infos: dict[str, FileInfo] = {}
    diffs = {}
    for path, (old, new) in files.items():
        status = "A" if old is None else "D" if new is None else None
        infos[path] = FileInfo(status=status)
        diffs[path] = make_diff(old, new, path=path)
    return PatchSetDiff(patch_set=ps, files=infos, diffs=diffs)


def snapshot(
    current: PatchSetDiff,
    *,
    anchor: PatchSetDiff | None = None,
    info: ChangeInfo | None = None,
    comments: dict[str, list[CommentInfo]] | None = None,
    ported: dict[str, list[CommentInfo]] | None = None,
    caps: Capabilities | None = None,
) -> ChangeSnapshot:
    info = info or change(patch_sets={n: "REWORK" for n in range(1, current.patch_set + 1)})
    return ChangeSnapshot(
        state=ChangeState(
            host="gerrit.test", bot_account_id=BOT, change=info, comments=comments or {}
        ),
        capabilities=caps or Capabilities(version="3.15.0", fix_suggestions=True, is_ai=True),
        current=current,
        anchor=anchor,
        ported_comments=ported or {},
    )


def tool_call(name: str, args: dict[str, Any], call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


class ScriptedChatModel(BaseChatModel):
    """Returns queued AI messages (or the result of queued callables given the conversation)
    and records what it was sent."""

    responses: list[Any]
    received: list[list[BaseMessage]] = Field(default_factory=list)
    bound_tools: list[Any] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedChatModel:  # type: ignore[override]
        self.bound_tools = list(tools)
        return self

    def _generate(
        self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **kwargs: Any
    ) -> ChatResult:
        self.received.append(list(messages))
        if not self.responses:
            raise AssertionError("scripted model ran out of responses")
        response = self.responses.pop(0)
        if callable(response):
            response = response(messages)
        return ChatResult(generations=[ChatGeneration(message=response)])
