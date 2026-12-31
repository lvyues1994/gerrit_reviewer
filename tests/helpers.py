"""Test helpers that fabricate Gerrit REST payloads."""

from __future__ import annotations

import difflib
from typing import Any

from gerrit_reviewer.gerrit.models import DiffContent, DiffFileMetaInfo, DiffInfo


def lines_of(text: str) -> list[str]:
    return text.split("\n") if text else []


def make_diff(
    old: str | None,
    new: str | None,
    *,
    path: str = "file.txt",
    change_type: str | None = None,
) -> DiffInfo:
    """Build a DiffInfo the way Gerrit groups lines: ab (common), a (deleted), b (added)."""
    old_lines = lines_of(old) if old is not None else []
    new_lines = lines_of(new) if new is not None else []
    content: list[DiffContent] = []
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            content.append(DiffContent(ab=old_lines[i1:i2]))
        else:
            content.append(DiffContent(a=old_lines[i1:i2] or None, b=new_lines[j1:j2] or None))
    if change_type is None:
        change_type = "ADDED" if old is None else "DELETED" if new is None else "MODIFIED"
    return DiffInfo(
        meta_a=DiffFileMetaInfo(name=path, lines=len(old_lines)) if old is not None else None,
        meta_b=DiffFileMetaInfo(name=path, lines=len(new_lines)) if new is not None else None,
        change_type=change_type,
        content=content,
    )


def account(account_id: int, name: str, *, service: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {"_account_id": account_id, "name": name}
    if service:
        data["tags"] = ["SERVICE_USER"]
    return data
