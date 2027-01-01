"""Repository search tools backed by a local bare mirror of the change's commit.

git always runs with a fixed argument list (no shell), a timeout and capped output. Credentials
go through ``GIT_CONFIG_*`` environment variables (an HTTP header), never the command line, and
the user's global git configuration is ignored.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import fcntl
import os
import re
import signal
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import BaseModel, Field, ValidationError

MAX_LINE_CHARS = 300
MAX_STDERR_BYTES = 64 * 1024
CHANGE_REF = re.compile(r"refs/changes/\d+/(\d+)/\d+")


class MirrorError(Exception):
    pass


@dataclass(frozen=True)
class GitOutput:
    code: int
    text: str
    # git was stopped at the output limit; text holds the complete lines before it.
    truncated: bool = False


@contextlib.asynccontextmanager
async def _exclusive(path: Path, timeout_s: float) -> AsyncIterator[None]:
    """Lock shared by every task and process that uses the same mirror directory."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        delay = 0.01
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if loop.time() > deadline:
                    raise MirrorError("the mirror is busy") from None
                await asyncio.sleep(delay)
                delay = min(delay * 2, 0.5)
        yield
    finally:
        os.close(fd)


class GitMirror:
    def __init__(
        self,
        root: Path,
        url_for: Any,
        *,
        username: str | None = None,
        password: str | None = None,
        timeout_s: float = 300.0,
        max_output_bytes: int = 1_000_000,
        kept_refs: int = 200,
    ) -> None:
        self._root = root
        self._url_for = url_for
        self._timeout = timeout_s
        self._max_output = max_output_bytes
        self._kept_refs = kept_refs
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

    def repo_path(self, project: str) -> Path:
        return self._root / (quote(project, safe="") + ".git")

    async def git(self, *args: str, ok_codes: tuple[int, ...] = (0,)) -> GitOutput:
        """Run git; output beyond the limit stops it. git never outlives the call."""
        process = await asyncio.create_subprocess_exec(
            "git",
            *args,
            env=self._env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # Own process group, so that helpers git starts are stopped with it.
            start_new_session=True,
        )
        assert process.stdout is not None and process.stderr is not None
        stdout, stderr = process.stdout, process.stderr

        def kill() -> None:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)

        async def read_stdout() -> tuple[bytes, bool]:
            data = bytearray()
            while chunk := await stdout.read(1 << 16):
                if len(data) + len(chunk) > self._max_output:
                    data += chunk[: self._max_output - len(data)]
                    kill()
                    return bytes(data), True
                data += chunk
            return bytes(data), False

        async def read_stderr() -> bytes:
            data = bytearray()
            while chunk := await stderr.read(1 << 16):
                data += chunk[: max(0, MAX_STDERR_BYTES - len(data))]
            return bytes(data)

        command = next((a for a in args if not a.startswith("-")), "")
        try:
            async with asyncio.timeout(self._timeout):
                (out, truncated), err = await asyncio.gather(read_stdout(), read_stderr())
                code = await process.wait()
        except TimeoutError:
            raise MirrorError(f"git {command} timed out") from None
        finally:
            if process.returncode is None:
                kill()
                # wait() also waits for the pipes to close; a helper that left the process
                # group could hold them open.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(process.wait(), 5)
        text = out.decode(errors="replace")
        if truncated:
            return GitOutput(code, text[: text.rfind("\n") + 1], truncated=True)
        if code not in ok_codes:
            raise MirrorError(err.decode(errors="replace").strip()[:500] or f"git exit {code}")
        return GitOutput(code, text)

    async def revision(self, project: str, ref: str) -> str:
        """Fetch ``ref`` (e.g. ``refs/changes/34/1234/2``) shallowly; return its commit.

        The mirror keeps one ref per change (the latest fetched patch set), for the most
        recently fetched ``kept_refs`` changes; they make later fetches incremental.
        """
        repo = self.repo_path(project)
        repo.parent.mkdir(parents=True, exist_ok=True)
        match = CHANGE_REF.fullmatch(ref)
        local = f"refs/review/{match.group(1)}" if match else "refs/review/other"
        async with _exclusive(repo.with_name(repo.name + ".lock"), self._timeout):
            if not (repo / "HEAD").exists():
                await self.git("init", "--bare", "--quiet", str(repo))
            # Bare repositories need an explicit --git-dir (safe.bareRepository=explicit).
            await self.git(
                f"--git-dir={repo}", "fetch", "--quiet", "--no-tags", "--depth=1",
                self._url_for(project), f"+{ref}:{local}",
            )  # fmt: skip
            sha = (
                await self.git(f"--git-dir={repo}", "rev-parse", "--verify", f"{local}^{{commit}}")
            ).text.strip()
            await self._forget_old_refs(repo, keep=local)
            return sha

    async def _forget_old_refs(self, repo: Path, keep: str) -> None:
        listed = await self.git(
            f"--git-dir={repo}", "for-each-ref", "--sort=-committerdate",
            "--format=%(refname)", "refs/review/",
        )  # fmt: skip
        refs = [r for r in listed.text.split() if r != keep]
        for old in refs[max(0, self._kept_refs - 1) :]:
            await self.git(f"--git-dir={repo}", "update-ref", "-d", old)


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
            result = await self._mirror.git(*argv, ok_codes=(0, 1))
        except MirrorError as err:
            return f"search_code failed: {err}"
        lines = [line.split(":", 1)[1] for line in result.text.splitlines() if ":" in line]
        if not lines:
            if result.truncated:
                return (
                    f'Lines matching "{args.pattern}" are too long to show; narrow the search '
                    "with path."
                )
            return f'No matches for "{args.pattern}" at patch set {self._patch_set}.'
        shown = [
            (line[:MAX_LINE_CHARS] + " ...") if len(line) > MAX_LINE_CHARS else line
            for line in lines[: self._max_results]
        ]
        count = f"At least {len(lines)}" if result.truncated else str(len(lines))
        header = f'{count} matches for "{args.pattern}" at patch set {self._patch_set}'
        if result.truncated:
            header += " (output limit reached)"
        if len(lines) > self._max_results:
            header += f", showing the first {self._max_results}"
        if result.truncated or len(lines) > self._max_results:
            header += "; narrow the search with path"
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
            result = await self._mirror.git(*argv)
        except MirrorError as err:
            return f"list_files failed: {err}"
        entries = []
        for line in result.text.splitlines():
            meta, _, name = line.partition("\t")
            kind: Literal["tree", "blob", "commit"] = meta.split()[1]  # type: ignore[assignment]
            entries.append(name + ("/" if kind == "tree" else ""))
        if not entries:
            return f'"{directory or "/"}" is not a directory at patch set {self._patch_set}.'
        shown = entries[: self._max_entries]
        more = len(entries) - len(shown)
        tail = [f"... and {more} more"] if more > 0 else []
        if result.truncated:
            tail = [f"... and at least {more} more" if more > 0 else "... and more"]
        return "\n".join([f'"{directory or "/"}" at patch set {self._patch_set}:', *shown, *tail])
