"""Rule-based stand-in for an LLM, to try the whole review flow without a model endpoint.

It answers the review agent's Chat Completions requests by reading the same text a model gets,
so every step of the flow runs for real; only the judgement is a fixed set of rules:

- R1: an added line ending in whitespace; blocking, with a fix suggestion.
- R2: TODO or FIXME on an added line; blocking.
- R3: an added line over 100 characters; optional.

On a follow-up it resolves its discussions whose line no longer breaks the rule or whose owner
replied that the code is intended, keeps the others open with a reply, and reopens one the
owner resolved while the problem is still there.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from tests.fake_openai import FakeOpenAI

LABEL = "【演示模型】"
NOTE = "（本地演示模型按固定规则生成，用于验收流程，不代表真实审查能力。）"
HEADING = re.compile(
    r'^(?:Adding|Modifying|Deleting|Renaming|Copying|Rewriting) "((?:[^"\\]|\\.)*)"'
)
PAST = re.compile(r'^Past discussion on "((?:[^"\\]|\\.)*)"')
NUMBERED = re.compile(r"^ {0,3}(\d+) ([|+])(.*)$")
OWN_ROOT = re.compile(r"^-- from you \(comment ([^,)]+)(?:, line (\d+))?\)$")
RULE_TAG = re.compile(r"\[(R\d)\]")
ACCEPT = ("故意", "有意", "保留", "不改", "intended", "intentional", "wontfix", "won't fix")
MAX_COMMENTS = 10


def problem(text: str) -> tuple[str, bool, str, str | None] | None:
    """(rule, blocking, message, suggestion) for an added line, or None."""
    if text.strip() and text != text.rstrip():
        return "R1", True, "行尾有多余的空白字符。", text.rstrip()
    if re.search(r"\b(TODO|FIXME)\b", text):
        return "R2", True, "新增代码里留有 TODO/FIXME，合入前请处理，或写明跟踪单号。", None
    if len(text) > 100:
        return "R3", False, f"这一行有 {len(text)} 个字符，可以考虑拆开。", None
    return None


@dataclass
class OwnThread:
    id: str
    path: str | None
    line: int | None
    resolved: bool
    code_moved: bool
    rule: str | None = None
    human_replies: list[str] = field(default_factory=list)
    last_by_human: bool = False


@dataclass
class View:
    added: list[tuple[str, int, str]] = field(default_factory=list)
    lines: dict[tuple[str, int], str] = field(default_factory=dict)
    threads: list[OwnThread] = field(default_factory=list)


def _unquote(path: str) -> str:
    return re.sub(r"\\(.)", r"\1", path)


def parse_view(text: str) -> View:
    view = View()
    path: str | None = None
    hunk: str | None = None
    thread: OwnThread | None = None
    resolved = past = False
    speaker: str | None = None
    for raw in text.splitlines():
        if raw.startswith("    "):
            if thread is not None and speaker == "root" and thread.rule is None:
                if found := RULE_TAG.search(raw):
                    thread.rule = found.group(1)
            elif thread is not None and speaker == "human":
                thread.human_replies[-1] += raw[4:] + "\n"
            continue
        if found := HEADING.match(raw):
            path, hunk, thread = _unquote(found.group(1)), None, None
        elif found := PAST.match(raw):
            path, hunk, thread, past = _unquote(found.group(1)), None, None, True
            resolved = "(marked resolved)" in raw
        elif raw.startswith("Change-level discussion") or raw.startswith("Change messages"):
            path, hunk, thread = None, None, None
        elif raw in ("Hunk", "Hunk (new)", "Hunk (superseded)"):
            hunk, thread = raw, None
        elif raw.startswith("Discussion"):
            thread, resolved, past = None, "(marked resolved)" in raw, False
        elif found := OWN_ROOT.match(raw):
            thread = OwnThread(
                id=found.group(1),
                path=path,
                line=int(found.group(2)) if found.group(2) else None,
                resolved=resolved,
                code_moved=past or hunk in ("Hunk (new)", "Hunk (superseded)"),
            )
            view.threads.append(thread)
            speaker = "root"
        elif raw.startswith("-- from "):
            speaker = "you" if raw == "-- from you" else "human"
            if thread is not None:
                thread.last_by_human = speaker == "human"
                if speaker == "human":
                    thread.human_replies.append("")
        elif path and hunk != "Hunk (superseded)" and (found := NUMBERED.match(raw)):
            line, marker, body = int(found.group(1)), found.group(2), found.group(3)
            view.lines[(path, line)] = body
            if marker == "+" and hunk in (None, "Hunk (new)") and not path.startswith("/"):
                view.added.append((path, line, body))
    return view


def _decide(thread: OwnThread, view: View) -> dict[str, Any] | None:
    text = view.lines.get((thread.path or "", thread.line or 0))
    found = problem(text) if text is not None else None
    still = thread.rule is not None and found is not None and found[0] == thread.rule
    accepted = any(word in reply.lower() for reply in thread.human_replies for word in ACCEPT)
    keep_open = {
        "thread_id": thread.id,
        "state": "unresolved",
        "reply": f"{LABEL}第 {thread.line} 行仍有这个问题；如果是有意为之，请回复说明。",
    }
    if thread.resolved:
        return keep_open if thread.last_by_human and still and not accepted else None
    if not (thread.last_by_human or thread.code_moved):
        return None
    if still and not accepted:
        return keep_open
    reply = "收到说明，关闭这条讨论。" if accepted else "已处理，关闭这条讨论。"
    return {"thread_id": thread.id, "state": "resolved", "reply": LABEL + reply}


def review(view: View, follow_up: bool) -> dict[str, Any]:
    covered = {(t.path, t.line) for t in view.threads}
    comments: list[dict[str, Any]] = []
    for path, line, text in view.added:
        found = problem(text)
        if found is None or (path, line) in covered:
            continue
        rule, blocking, message, suggestion = found
        comment: dict[str, Any] = {
            "path": path,
            "line": line,
            "message": f"{LABEL}[{rule}] {message}",
            "requires_action": blocking,
        }
        if suggestion is not None:
            comment["suggestion"] = suggestion
        comments.append(comment)
        if len(comments) == MAX_COMMENTS:
            break
    blocking = sum(c["requires_action"] for c in comments)
    if not follow_up:
        if blocking:
            summary = f"{LABEL}按规则发现 {blocking} 处需要处理的问题，见行内评论。"
        elif comments:
            summary = f"{LABEL}只有可选建议，没有需要处理的问题。"
        else:
            summary = f"{LABEL}没有发现规则覆盖的问题。"
        return {"summary": summary + NOTE, "comments": comments}
    actions = [a for t in view.threads if (a := _decide(t, view)) is not None]
    closed = sum(a["state"] == "resolved" for a in actions)
    summary = (
        f"{LABEL}复查：关闭 {closed} 条讨论，{len(actions) - closed} 条仍需处理，"
        f"新增 {len(comments)} 条评论。"
    )
    return {"summary": summary + NOTE, "comments": comments, "thread_actions": actions}


def fallback(view: View, follow_up: bool) -> dict[str, Any]:
    """A submission that passes validation, after one that did not."""
    result: dict[str, Any] = {"summary": f"{LABEL}没有可提交的评论。{NOTE}", "comments": []}
    if follow_up:
        result["thread_actions"] = [
            {"thread_id": t.id, "state": "resolved", "reply": f"{LABEL}关闭这条讨论。"}
            for t in view.threads
            if not t.resolved and (t.last_by_human or t.code_moved)
        ]
    return result


def _text(message: dict[str, Any]) -> str:
    content = message.get("content") or ""
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return str(content)


def respond(body: dict[str, Any]) -> dict[str, Any]:
    messages: list[dict[str, Any]] = body.get("messages", [])
    tools = {t["function"]["name"]: t["function"] for t in body.get("tools", [])}
    submit = tools.get("submit_review", {}).get("parameters", {}).get("properties", {})
    follow_up = "thread_actions" in submit
    view = parse_view(next((_text(m) for m in messages if m.get("role") == "user"), ""))
    calls = [
        call["function"]["name"]
        for m in messages
        if m.get("role") == "assistant"
        for call in m.get("tool_calls") or []
    ]
    if calls and calls[-1] == "submit_review":
        return {"tool_calls": [("submit_review", fallback(view, follow_up))]}
    if not calls and view.added and "read_file" in tools:
        path, line, _ = view.added[0]
        args = {"path": path, "start_line": max(1, line - 3), "end_line": line + 3}
        return {"tool_calls": [("read_file", args)]}
    return {"tool_calls": [("submit_review", review(view, follow_up))]}


def start_demo_model(port: int = 0) -> tuple[FakeOpenAI, str]:
    """Serve the demo model on 127.0.0.1; returns the server and its base URL."""
    server = FakeOpenAI(respond)
    return server, server.start(port)
