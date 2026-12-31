"""Repository search tools backed by a local bare mirror of the change's commit.

git always runs with a fixed argument list (no shell), a timeout and capped output. Credentials
go through ``GIT_CONFIG_*`` environment variables (an HTTP header), never the command line, and
the user's global git configuration is ignored.
"""

from __future__ import annotations

import asyncio
import base64
import os
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import BaseModel, Field, ValidationError

MAX_LINE_CHARS = 300


class MirrorError(Exception):
    pass


class GitMirror:
    def __init__(
        self,
        root: Path,
        url_for: Any,
        *,
        username: str | None = None,
        password: str | None = None,
        timeout_s: float = 300.0,
    ) -> None:
        self._root = root
        self._url_for = url_for
        self._timeout = timeout_s
        self._env = {
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        if username and password:
            token = base64.b64encode(f"{username}:{password}".encode()).decode()
            self._env.update(
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="http.extraHeader",
                GIT_CONFIG_VALUE_0=f"Authorization: Basic {token}",
            )
        self._locks: dict[str, asyncio.Lock] = {}

    def repo_path(self, project: str) -> Path:
        return self._root / (quote(project, safe="") + ".git")

    async def git(self, *args: str, ok_codes: tuple[int, ...] = (0,)) -> tuple[int, str]:
        process = await asyncio.create_subprocess_exec(
            "git",
            *args,
            env=self._env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(process.communicate(), self._timeout)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise MirrorError(f"git {args[1] if len(args) > 1 else ''} timed out") from None
        if process.returncode not in ok_codes:
            raise MirrorError(
                err.decode(errors="replace").strip()[:500] or f"git exit {process.returncode}"
            )
        return process.returncode or 0, out.decode(errors="replace")

    async def revision(self, project: str, ref: str) -> str:
        """Fetch ``ref`` (e.g. ``refs/changes/34/1234/2``) shallowly; return its commit."""
        lock = self._locks.setdefault(project, asyncio.Lock())
        async with lock:
            repo = self.repo_path(project)
            if not repo.exists():
                repo.parent.mkdir(parents=True, exist_ok=True)
                await self.git("init", "--bare", "--quiet", str(repo))
            # Bare repositories need an explicit --git-dir (safe.bareRepository=explicit).
            await self.git(
                f"--git-dir={repo}", "fetch", "--quiet", "--no-tags", "--depth=1",
                self._url_for(project), f"+{ref}:{ref}",
            )  # fmt: skip
            _, sha = await self.git(
                f"--git-dir={repo}", "rev-parse", "--verify", f"{ref}^{{commit}}"
            )
            return sha.strip()


class SearchCodeArgs(BaseModel):
    pattern: str = Field(min_length=1, description="Text to look for.")
    regex: bool = Field(
        default=False, description="Treat pattern as an extended regular expression."
    )
    path: str | None = Field(
        default=None, description="Limit the search to this directory or glob, e.g. src/ or *.h."
    )


class ListFilesArgs(BaseModel):
    path: str = Field(default="", description="Directory to list; empty for the repository root.")


def _tool_schema(model: type[BaseModel], name: str, description: str) -> dict[str, Any]:
    tool = convert_to_openai_tool(model)
    tool["function"]["name"] = name
    tool["function"]["description"] = description
    return tool


SEARCH_CODE_TOOL = "search_code"
LIST_FILES_TOOL = "list_files"


def search_code_schema() -> dict[str, Any]:
    return _tool_schema(
        SearchCodeArgs,
        SEARCH_CODE_TOOL,
        "Search every file of the repository as of this patch set; returns matching lines "
        "with their paths and line numbers. Use read_file to see more of a match.",
    )


def list_files_schema() -> dict[str, Any]:
    return _tool_schema(
        ListFilesArgs,
        LIST_FILES_TOOL,
        "List a directory of the repository as of this patch set.",
    )


class RepositoryTools:
    """search_code and list_files for one change revision."""

    def __init__(
        self,
        mirror: GitMirror,
        project: str,
        ref: str,
        patch_set: int,
        *,
        max_results: int = 50,
        max_entries: int = 300,
    ) -> None:
        self._mirror = mirror
        self._project = project
        self._ref = ref
        self._patch_set = patch_set
        self._max_results = max_results
        self._max_entries = max_entries
        self._sha: str | None = None

    async def _commit(self) -> str:
        if self._sha is None:
            self._sha = await self._mirror.revision(self._project, self._ref)
        return self._sha

    async def search_code(self, raw_args: dict[str, Any]) -> str:
        try:
            args = SearchCodeArgs.model_validate(raw_args)
        except ValidationError as err:
            return f"Invalid search_code arguments: {err.errors()[0]['msg']}."
        try:
            sha = await self._commit()
            argv = [
                f"--git-dir={self._mirror.repo_path(self._project)}", "grep", "-n", "-I",
                "--no-color", "-E" if args.regex else "-F", "-e", args.pattern, sha,
            ]  # fmt: skip
            if args.path:
                argv += ["--", args.path]
            code, out = await self._mirror.git(*argv, ok_codes=(0, 1))
        except MirrorError as err:
            return f"search_code failed: {err}"
        if code == 1 or not out.strip():
            return f'No matches for "{args.pattern}" at patch set {self._patch_set}.'
        lines = [line.split(":", 1)[1] for line in out.splitlines() if ":" in line]
        shown = [
            (line[:MAX_LINE_CHARS] + " ...") if len(line) > MAX_LINE_CHARS else line
            for line in lines[: self._max_results]
        ]
        header = f'{len(lines)} matches for "{args.pattern}" at patch set {self._patch_set}'
        if len(lines) > self._max_results:
            header += f", showing the first {self._max_results}; narrow the search with path"
        return "\n".join([header + ":", *shown])

    async def list_files(self, raw_args: dict[str, Any]) -> str:
        try:
            args = ListFilesArgs.model_validate(raw_args)
        except ValidationError as err:
            return f"Invalid list_files arguments: {err.errors()[0]['msg']}."
        directory = args.path.strip("/")
        try:
            sha = await self._commit()
            argv = [f"--git-dir={self._mirror.repo_path(self._project)}", "ls-tree", sha]
            if directory:
                argv += ["--", directory + "/"]
            _, out = await self._mirror.git(*argv)
        except MirrorError as err:
            return f"list_files failed: {err}"
        entries = []
        for line in out.splitlines():
            meta, _, name = line.partition("\t")
            kind: Literal["tree", "blob", "commit"] = meta.split()[1]  # type: ignore[assignment]
            entries.append(name + ("/" if kind == "tree" else ""))
        if not entries:
            return f'"{directory or "/"}" is not a directory at patch set {self._patch_set}.'
        shown = entries[: self._max_entries]
        more = len(entries) - len(shown)
        tail = [f"... and {more} more"] if more > 0 else []
        return "\n".join([f'"{directory or "/"}" at patch set {self._patch_set}:', *shown, *tail])
