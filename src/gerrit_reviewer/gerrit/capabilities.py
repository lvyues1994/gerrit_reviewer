"""Server-version based feature switches."""

from __future__ import annotations

import re

from pydantic import BaseModel

_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)(?:\.(\d+))?")

# First Gerrit release supporting each feature.
_MIN_VERSION: dict[str, tuple[int, int]] = {
    # fix_suggestions on human comments (applied with "Apply Stored Fix").
    "fix_suggestions": (3, 10),
    # is_ai on ReviewInput/ApprovalInfo/CommentInfo.
    "is_ai": (3, 15),
}


class Capabilities(BaseModel):
    version: str | None = None
    fix_suggestions: bool = False
    is_ai: bool = False


def parse_version(version: str | None) -> tuple[int, int, int] | None:
    if not version:
        return None
    match = _VERSION_RE.match(version.strip())
    if not match:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch or 0)


def capabilities_for(version: str | None, overrides: dict[str, bool] | None = None) -> Capabilities:
    """Unknown versions get conservative defaults: every feature off unless overridden."""
    parsed = parse_version(version)
    flags = {
        name: parsed is not None and parsed[:2] >= minimum for name, minimum in _MIN_VERSION.items()
    }
    for name, value in (overrides or {}).items():
        if name not in _MIN_VERSION:
            raise ValueError(f"unknown capability override: {name}")
        flags[name] = value
    return Capabilities(version=version, **flags)
