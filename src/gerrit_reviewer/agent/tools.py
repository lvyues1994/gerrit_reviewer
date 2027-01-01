"""Read-only tools the model can call while reviewing."""

from __future__ import annotations

from typing import Any, Literal, Protocol

from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import BaseModel, Field, ValidationError

from gerrit_reviewer.agent.context import ReviewContext
from gerrit_reviewer.config import BudgetSettings
from gerrit_reviewer.diffmodel.hunks import FileDiff
from gerrit_reviewer.gerrit.client import ContentTooLarge, GerritClient, GerritError
from gerrit_reviewer.render.format import format_line

READ_FILE_TOOL = "read_file"
READ_FILE_DESCRIPTION = (
    "Show lines of any file in the repository, as of this patch set or before the change. "
    "New-side lines of files in the change become available for comments once shown."
)

Side = Literal["new", "old"]


class ReadFileArgs(BaseModel):
    path: str = Field(description="Repository path of the file, as written in file headings.")
    start_line: int = Field(default=1, ge=1, description="First line to show.")
    end_line: int | None = Field(
        default=None, ge=1, description="Last line to show; omit to show as much as allowed."
    )
    side: Side = Field(
        default="new",
        description="new: the file in this patch set. old: the file before the change.",
    )


def read_file_tool_schema() -> dict[str, Any]:
    tool = convert_to_openai_tool(ReadFileArgs)
    tool["function"]["name"] = READ_FILE_TOOL
    tool["function"]["description"] = READ_FILE_DESCRIPTION
    return tool


class FileSource(Protocol):
    async def read(self, path: str, side: Side) -> list[str] | None:
        """File lines, or None if the file does not exist on that side."""
        ...


def _split(text: str) -> list[str]:
    lines = text.split("\n")
    return lines[:-1] if lines and lines[-1] == "" else lines


class SnapshotFileSource:
    """Files whose full content is known from the snapshot's diffs (works offline)."""

    def __init__(self, files: dict[str, FileDiff]) -> None:
        self._files = files

    async def read(self, path: str, side: Side) -> list[str] | None:
        fd = self._files.get(path)
        if fd is None:
            return None
        text, count = (
            (fd.new_text, fd.new_line_count)
            if side == "new"
            else (
                fd.old_text,
                fd.old_line_count,
            )
        )
        if count is None or len(text) != count:
            return None
        return [text[n] for n in range(1, count + 1)]


class FileTooLarge(Exception):
    pass


class GerritFileSource:
    def __init__(
        self, client: GerritClient, change_number: int, patch_set: int, max_bytes: int
    ) -> None:
        self._client = client
        self._change = change_number
        self._patch_set = patch_set
        self._max_bytes = max_bytes
        self._cache: dict[tuple[str, Side], list[str] | None] = {}

    async def read(self, path: str, side: Side) -> list[str] | None:
        key = (path, side)
        if key not in self._cache:
            try:
                text = await self._client.get_file_content(
                    self._change,
                    self._patch_set,
                    path,
                    parent=1 if side == "old" else None,
                    max_bytes=self._max_bytes,
                )
            except ContentTooLarge as err:
                raise FileTooLarge(f"larger than {err.limit} bytes") from err
            except GerritError as err:
                if err.status != 404:
                    raise
                self._cache[key] = None
            else:
                self._cache[key] = _split(text)
        return self._cache[key]


class ChainedFileSource:
    def __init__(self, *sources: FileSource) -> None:
        self._sources = sources

    async def read(self, path: str, side: Side) -> list[str] | None:
        for source in self._sources:
            lines = await source.read(path, side)
            if lines is not None:
                return lines
        return None


class ReadFileTool:
    def __init__(
        self,
        ctx: ReviewContext,
        source: FileSource,
        budget: BudgetSettings,
        *,
        offline: bool = False,
    ) -> None:
        self._ctx = ctx
        self._source = source
        self._budget = budget
        self._offline = offline

    async def __call__(self, raw_args: dict[str, Any]) -> str:
        try:
            args = ReadFileArgs.model_validate(raw_args)
        except ValidationError as err:
            problems = "; ".join(
                f"{'.'.join(map(str, e['loc'])) or 'arguments'}: {e['msg']}" for e in err.errors()
            )
            return f"Invalid read_file arguments: {problems}."
        where = (
            f"at patch set {self._ctx.current_patch_set}"
            if args.side == "new"
            else "before the change"
        )
        try:
            lines = await self._source.read(args.path, args.side)
        except FileTooLarge as err:
            return f'"{args.path}" is too large to read ({err}).'
        if lines is None and self._offline:
            return (
                f'"{args.path}" is not available {where} in this offline replay; only files '
                "of the change whose full content was recorded are."
            )
        if lines is None:
            return (
                f'"{args.path}" does not exist {where}. Paths are relative to the repository '
                "root, as in the file headings."
            )
        total = len(lines)
        if total == 0:
            return f'"{args.path}" is empty {where}.'
        if args.start_line > total:
            return (
                f'"{args.path}" has {total} lines {where}; '
                f"start_line {args.start_line} is past the end."
            )
        limit = self._budget.max_read_lines
        end = min(args.end_line or total, total)
        if end < args.start_line:
            return "end_line is before start_line."
        truncated = end - args.start_line + 1 > limit
        if truncated:
            end = args.start_line + limit - 1
        width = len(str(end))
        out = [f'File "{args.path}" {where}, lines {args.start_line}-{end} of {total}:']
        out += [format_line(n, "|", lines[n - 1], width) for n in range(args.start_line, end + 1)]
        if truncated:
            out.append(
                f"(Stopped at the limit of {limit} lines per call; continue from line {end + 1}.)"
            )
        out.extend(self._register(args, lines, end))
        return "\n".join(out)

    def _register(self, args: ReadFileArgs, lines: list[str], end: int) -> list[str]:
        anchors = self._ctx.view.anchors
        if args.side == "old":
            return ["(Lines before the change cannot be commented on.)"]
        file = anchors.files.get(args.path)
        if file is None:
            return ["(This file is not part of the change; its lines cannot be commented on.)"]
        if file.closed_reason:
            return [f"(This file cannot be commented on: {file.closed_reason}.)"]
        for n in range(args.start_line, end + 1):
            anchors.add(args.path, n, lines[n - 1])
        return []
