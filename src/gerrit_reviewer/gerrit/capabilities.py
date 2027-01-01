"""Server-version based feature switches."""

from __future__ import annotations

import re
from collections.abc import Collection

from pydantic import BaseModel

_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)(?:\.(\d+))?")

# Comments store fix suggestions only when the server enables this experiment; it is off by
# default (checked up to 3.15 and master) and posting them otherwise fails with HTTP 500.
FIX_SUGGESTIONS_EXPERIMENT = "GerritBackendFeature__allow_fix_suggestions_in_comments"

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


def capabilities_for(
    version: str | None,
    overrides: dict[str, bool] | None = None,
    enabled_experiments: Collection[str] | None = None,
) -> Capabilities:
    """Conservative: a feature is off when the version or (for fix suggestions) the server's
    experiments are unknown, unless overridden. Reading experiments needs admin rights."""
    parsed = parse_version(version)
    flags = {
        name: parsed is not None and parsed[:2] >= minimum for name, minimum in _MIN_VERSION.items()
    }
    flags["fix_suggestions"] = flags["fix_suggestions"] and (
        enabled_experiments is not None and FIX_SUGGESTIONS_EXPERIMENT in enabled_experiments
    )
    for name, value in (overrides or {}).items():
        if name not in _MIN_VERSION:
            raise ValueError(f"unknown capability override: {name}")
        flags[name] = value
    return Capabilities(version=version, **flags)
