"""Async Gerrit REST client covering the endpoints the reviewer needs."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Mapping, Sequence
from typing import Any, Self
from urllib.parse import quote

import httpx

from gerrit_reviewer.gerrit.models import (
    AccountInfo,
    ChangeInfo,
    CommentInfo,
    CommentInput,
    DiffInfo,
    FileInfo,
    ReviewInput,
)

XSSI_PREFIX = ")]}'"
_RETRY_STATUS = {429, 502, 503, 504}

ChangeRef = int | str
RevisionRef = int | str


class ContentTooLarge(Exception):
    def __init__(self, limit: int) -> None:
        self.limit = limit
        super().__init__(f"content exceeds {limit} bytes")


class GerritError(Exception):
    def __init__(self, method: str, url: str, status: int, body: str) -> None:
        self.method = method
        self.url = url
        self.status = status
        self.body = body
        super().__init__(f"{method} {url} -> HTTP {status}: {body[:300]}")


def parse_gerrit_json(text: str) -> Any:
    if text.startswith(XSSI_PREFIX):
        text = text[len(XSSI_PREFIX) :]
    return json.loads(text) if text.strip() else None


def _change(change: ChangeRef) -> str:
    return quote(str(change), safe="~")


def _path(path: str) -> str:
    return quote(path, safe="")


class GerritClient:
    """Thin async wrapper over the Gerrit REST API.

    With credentials, requests go to the authenticated ``/a/`` endpoints. GET requests are
    retried on transient failures; writes are not, so callers must make them idempotent.
    """

    def __init__(
        self,
        base_url: str,
        username: str | None = None,
        password: str | None = None,
        *,
        timeout: float = 30.0,
        verify: bool = True,
        retries: int = 3,
        max_parallel: int = 8,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not base_url:
            raise ValueError("Gerrit base URL is empty; set gerrit.url")
        self.base_url = base_url.rstrip("/")
        auth = (
            httpx.BasicAuth(username, password)
            if username is not None and password is not None
            else None
        )
        self._authenticated = auth is not None
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            auth=auth,
            timeout=timeout,
            verify=verify,
            transport=transport,
            headers={"Accept": "application/json"},
        )
        self._retries = retries
        self._sem = asyncio.Semaphore(max_parallel)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    @property
    def authenticated(self) -> bool:
        return self._authenticated

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Any = None,
        json_body: Any = None,
        headers: Mapping[str, str] | None = None,
        raw: bool = False,
    ) -> Any:
        """Send a request; returns parsed JSON, or the ``httpx.Response`` when ``raw``."""
        url = ("/a" if self._authenticated else "") + path
        attempts = self._retries + 1 if method == "GET" else 1
        delay = 0.5
        for attempt in range(attempts):
            last_try = attempt == attempts - 1
            try:
                async with self._sem:
                    resp = await self._http.request(
                        method, url, params=params, json=json_body, headers=headers
                    )
            except httpx.TransportError:
                if last_try:
                    raise
            else:
                if resp.status_code < 400:
                    return resp if raw else parse_gerrit_json(resp.text)
                if resp.status_code not in _RETRY_STATUS or last_try:
                    raise GerritError(method, str(resp.request.url), resp.status_code, resp.text)
            await asyncio.sleep(delay)
            delay *= 2
        raise AssertionError("unreachable")

    # --- server and accounts -------------------------------------------------------------

    async def get_server_version(self) -> str:
        return str(await self.request("GET", "/config/server/version"))

    async def list_enabled_experiments(self) -> set[str]:
        """Needs the Administrate Server capability."""
        data = await self.request(
            "GET", "/config/server/experiments/", params={"enabled-only": "true"}
        )
        return set(data or {})

    async def get_self_account(self) -> AccountInfo:
        return AccountInfo.model_validate(await self.request("GET", "/accounts/self"))

    # --- changes -------------------------------------------------------------------------

    async def get_change(self, change: ChangeRef, options: Sequence[str] = ()) -> ChangeInfo:
        params = [("o", o) for o in options]
        data = await self.request("GET", f"/changes/{_change(change)}", params=params)
        return ChangeInfo.model_validate(data)

    async def query_changes(
        self, query: str, options: Sequence[str] = (), limit: int = 100, start: int = 0
    ) -> list[ChangeInfo]:
        params: list[tuple[str, Any]] = [("q", query), ("n", limit), ("S", start)]
        params += [("o", o) for o in options]
        data = await self.request("GET", "/changes/", params=params)
        return [ChangeInfo.model_validate(item) for item in data or []]

    async def list_files(
        self, change: ChangeRef, revision: RevisionRef, base: int | None = None
    ) -> dict[str, FileInfo]:
        params = {"base": base} if base is not None else None
        data = await self.request(
            "GET", f"/changes/{_change(change)}/revisions/{revision}/files/", params=params
        )
        return {path: FileInfo.model_validate(info) for path, info in (data or {}).items()}

    async def get_diff(
        self,
        change: ChangeRef,
        revision: RevisionRef,
        path: str,
        base: int | None = None,
        whitespace: str | None = None,
    ) -> DiffInfo:
        params: dict[str, Any] = {}
        if base is not None:
            params["base"] = base
        if whitespace is not None:
            params["whitespace"] = whitespace
        data = await self.request(
            "GET",
            f"/changes/{_change(change)}/revisions/{revision}/files/{_path(path)}/diff",
            params=params or None,
        )
        return DiffInfo.model_validate(data)

    async def get_file_content(
        self,
        change: ChangeRef,
        revision: RevisionRef,
        path: str,
        parent: int | None = None,
        max_bytes: int | None = None,
    ) -> str:
        """File content; raises ContentTooLarge beyond ``max_bytes`` without buffering it."""
        params = {"parent": parent} if parent is not None else None
        return await self._content(
            f"/changes/{_change(change)}/revisions/{revision}/files/{_path(path)}/content",
            params,
            max_bytes,
        )

    async def get_branch_file(
        self, project: str, branch: str, path: str, max_bytes: int | None = None
    ) -> str | None:
        """Content of a file at the tip of a branch, cut at ``max_bytes``; None if missing."""
        try:
            return await self._content(
                f"/projects/{quote(project, safe='')}/branches/{quote(branch, safe='')}"
                f"/files/{_path(path)}/content",
                None,
                max_bytes,
                truncate=True,
            )
        except GerritError as err:
            if err.status == 404:
                return None
            raise

    async def _content(
        self, path: str, params: Any, max_bytes: int | None, *, truncate: bool = False
    ) -> str:
        # base64 takes 4/3 of the size, plus line breaks.
        limit = None if max_bytes is None else max_bytes * 4 // 3 + 1024
        headers, raw, cut = await self._get_capped(path, params, limit)
        text = raw.decode("ascii", errors="replace")
        if headers.get("X-FYI-Content-Encoding", "base64").lower() == "json":
            if cut:
                raise ContentTooLarge(max_bytes or 0)
            return str(parse_gerrit_json(text))
        if cut and not truncate:
            raise ContentTooLarge(max_bytes or 0)
        encoded = "".join(text.split())
        data = base64.b64decode(encoded[: len(encoded) // 4 * 4])
        if max_bytes is not None and len(data) > max_bytes:
            if not truncate:
                raise ContentTooLarge(max_bytes)
            data = data[:max_bytes]
        return data.decode("utf-8", errors="replace")

    async def _get_capped(
        self, path: str, params: Any, limit: int | None
    ) -> tuple[httpx.Headers, bytes, bool]:
        """GET a text body without reading more than ``limit`` bytes; retried like request().

        Returns the headers, the body and whether it was cut at the limit.
        """
        url = ("/a" if self._authenticated else "") + path
        attempts = self._retries + 1
        delay = 0.5
        for attempt in range(attempts):
            last_try = attempt == attempts - 1
            try:
                async with (
                    self._sem,
                    self._http.stream(
                        "GET", url, params=params, headers={"Accept": "text/plain"}
                    ) as resp,
                ):
                    body = bytearray()
                    cap = limit if resp.status_code < 400 else 4096
                    async for chunk in resp.aiter_bytes():
                        body += chunk
                        if cap is not None and len(body) > cap:
                            break
                    cut = cap is not None and len(body) > cap
                    if resp.status_code < 400:
                        return resp.headers, bytes(body), cut
                    if resp.status_code not in _RETRY_STATUS or last_try:
                        message = bytes(body[:4096]).decode(errors="replace")
                        raise GerritError("GET", str(resp.request.url), resp.status_code, message)
            except httpx.TransportError:
                if last_try:
                    raise
            await asyncio.sleep(delay)
            delay *= 2
        raise AssertionError("unreachable")

    async def list_comments(
        self, change: ChangeRef, enable_context: bool = False, context_padding: int | None = None
    ) -> dict[str, list[CommentInfo]]:
        params: dict[str, Any] = {}
        if enable_context:
            params["enable-context"] = "true"
            if context_padding is not None:
                params["context-padding"] = context_padding
        data = await self.request(
            "GET", f"/changes/{_change(change)}/comments", params=params or None
        )
        return _comment_map(data)

    async def list_ported_comments(
        self, change: ChangeRef, revision: RevisionRef
    ) -> dict[str, list[CommentInfo]]:
        data = await self.request(
            "GET", f"/changes/{_change(change)}/revisions/{revision}/ported_comments/"
        )
        return _comment_map(data)

    async def list_drafts(self, change: ChangeRef) -> dict[str, list[CommentInfo]]:
        return _comment_map(await self.request("GET", f"/changes/{_change(change)}/drafts"))

    # --- writes --------------------------------------------------------------------------

    async def set_review(
        self, change: ChangeRef, revision: RevisionRef, review: ReviewInput
    ) -> dict[str, Any]:
        data = await self.request(
            "POST",
            f"/changes/{_change(change)}/revisions/{revision}/review",
            json_body=review.to_json(),
        )
        return data or {}

    async def create_draft(
        self, change: ChangeRef, revision: RevisionRef, comment: CommentInput
    ) -> CommentInfo:
        data = await self.request(
            "PUT",
            f"/changes/{_change(change)}/revisions/{revision}/drafts",
            json_body=comment.to_json(),
        )
        return CommentInfo.model_validate(data)

    async def delete_draft(self, change: ChangeRef, revision: RevisionRef, draft_id: str) -> None:
        await self.request(
            "DELETE",
            f"/changes/{_change(change)}/revisions/{revision}/drafts/{quote(draft_id, safe='')}",
        )


def _comment_map(data: Any) -> dict[str, list[CommentInfo]]:
    return {
        path: [CommentInfo.model_validate(item) for item in items]
        for path, items in (data or {}).items()
    }
