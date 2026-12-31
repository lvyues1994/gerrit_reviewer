"""Diff model: hunks, threads, and the transition between patch sets."""

from __future__ import annotations

from dataclasses import replace

from gerrit_reviewer.diffmodel.hunks import FileDiff, build_file_diff
from gerrit_reviewer.gerrit.snapshot import PatchSetDiff


def _sort_key(path: str) -> tuple[int, str]:
    return (0 if path.startswith("/") else 1, path)


def file_diffs(patch_set: PatchSetDiff, context: int) -> list[FileDiff]:
    """Every file of a patch set in Gerrit order: magic files first, then by path."""
    result = []
    for path in sorted(patch_set.files, key=_sort_key):
        fd = build_file_diff(
            path, patch_set.files[path], patch_set.diffs.get(path), context=context
        )
        if path in patch_set.omitted:
            fd = replace(fd, note=patch_set.omitted[path])
        result.append(fd)
    return result
