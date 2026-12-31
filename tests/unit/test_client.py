import base64

import httpx
import pytest
import respx

from gerrit_reviewer.gerrit.client import GerritClient, GerritError, parse_gerrit_json
from gerrit_reviewer.gerrit.models import CommentInput, ReviewInput

BASE = "https://gerrit.example.com"


def xssi(body: str) -> str:
    return ")]}'\n" + body


def test_parse_strips_xssi_prefix():
    assert parse_gerrit_json(xssi('{"a": 1}')) == {"a": 1}
    assert parse_gerrit_json('{"a": 1}') == {"a": 1}
    assert parse_gerrit_json("") is None


@respx.mock
async def test_authenticated_requests_use_a_prefix_and_parse_aliases():
    route = respx.get(f"{BASE}/a/changes/42").mock(
        return_value=httpx.Response(
            200,
            text=xssi(
                '{"id":"p~main~I1","project":"p","branch":"main","change_id":"I1",'
                '"status":"NEW","_number":42,"owner":{"_account_id":7},'
                '"current_revision":"abc","revisions":{"abc":{"_number":3,"kind":"REWORK"}}}'
            ),
        )
    )
    async with GerritClient(BASE, "bot", "secret") as client:
        change = await client.get_change(42, ["ALL_REVISIONS", "MESSAGES"])
    assert route.called
    request = route.calls.last.request
    assert request.url.params.get_list("o") == ["ALL_REVISIONS", "MESSAGES"]
    assert request.headers["Authorization"].startswith("Basic ")
    assert change.number == 42
    assert change.owner.account_id == 7
    assert change.current_patch_set == 3


@respx.mock
async def test_anonymous_requests_have_no_prefix():
    respx.get(f"{BASE}/config/server/version").mock(
        return_value=httpx.Response(200, text=xssi('"3.12.2"'))
    )
    async with GerritClient(BASE) as client:
        assert await client.get_server_version() == "3.12.2"


@respx.mock
async def test_get_retries_transient_errors(monkeypatch):
    monkeypatch.setattr("gerrit_reviewer.gerrit.client.asyncio.sleep", _no_sleep)
    route = respx.get(f"{BASE}/config/server/version").mock(
        side_effect=[httpx.Response(503), httpx.Response(200, text=xssi('"3.10.0"'))]
    )
    async with GerritClient(BASE) as client:
        assert await client.get_server_version() == "3.10.0"
    assert route.call_count == 2


@respx.mock
async def test_writes_are_not_retried(monkeypatch):
    monkeypatch.setattr("gerrit_reviewer.gerrit.client.asyncio.sleep", _no_sleep)
    route = respx.post(f"{BASE}/a/changes/42/revisions/3/review").mock(
        return_value=httpx.Response(503, text="busy")
    )
    async with GerritClient(BASE, "bot", "secret") as client:
        with pytest.raises(GerritError) as err:
            await client.set_review(42, 3, ReviewInput(message="hi"))
    assert err.value.status == 503
    assert route.call_count == 1


@respx.mock
async def test_file_paths_are_fully_encoded():
    route = respx.get(f"{BASE}/a/changes/42/revisions/3/files/src%2Fa%20b.c/diff").mock(
        return_value=httpx.Response(200, text=xssi('{"change_type":"MODIFIED","content":[]}'))
    )
    async with GerritClient(BASE, "bot", "secret") as client:
        await client.get_diff(42, 3, "src/a b.c")
    assert route.called


@respx.mock
async def test_file_content_decodes_base64_and_json():
    payload = "第一行\nline 2\n"
    respx.get(f"{BASE}/a/changes/42/revisions/3/files/a.txt/content").mock(
        return_value=httpx.Response(
            200,
            text=base64.b64encode(payload.encode()).decode(),
            headers={"X-FYI-Content-Encoding": "base64"},
        )
    )
    respx.get(f"{BASE}/a/changes/42/revisions/3/files/b.txt/content").mock(
        return_value=httpx.Response(
            200, text=xssi('"plain"'), headers={"X-FYI-Content-Encoding": "json"}
        )
    )
    async with GerritClient(BASE, "bot", "secret") as client:
        assert await client.get_file_content(42, 3, "a.txt") == payload
        assert await client.get_file_content(42, 3, "b.txt") == "plain"


@respx.mock
async def test_draft_creation_serializes_without_nulls():
    route = respx.put(f"{BASE}/a/changes/42/revisions/2/drafts").mock(
        return_value=httpx.Response(200, text=xssi('{"id":"d1","line":5,"updated":"t"}'))
    )
    async with GerritClient(BASE, "bot", "secret") as client:
        draft = await client.create_draft(
            42, 2, CommentInput(path="a.c", line=5, message="Done", in_reply_to="c1")
        )
    assert draft.id == "d1"
    body = route.calls.last.request.content
    assert b"null" not in body
    assert b'"in_reply_to":"c1"' in body


async def _no_sleep(_seconds: float) -> None:
    return None


@respx.mock
async def test_file_content_size_is_capped():
    from gerrit_reviewer.gerrit.client import ContentTooLarge

    payload = base64.b64encode(b"x" * 5000).decode()
    respx.get(f"{BASE}/a/changes/42/revisions/3/files/big.txt/content").mock(
        return_value=httpx.Response(200, text=payload, headers={"X-FYI-Content-Encoding": "base64"})
    )
    async with GerritClient(BASE, "bot", "secret") as client:
        with pytest.raises(ContentTooLarge):
            await client.get_file_content(42, 3, "big.txt", max_bytes=1000)
        assert len(await client.get_file_content(42, 3, "big.txt", max_bytes=10_000)) == 5000


@respx.mock
async def test_branch_files_are_cut_at_the_limit():
    text = "规则一\n" * 1000
    respx.get(f"{BASE}/a/projects/p/branches/main/files/G.md/content").mock(
        return_value=httpx.Response(200, text=base64.b64encode(text.encode()).decode())
    )
    async with GerritClient(BASE, "bot", "secret") as client:
        cut = await client.get_branch_file("p", "main", "G.md", max_bytes=100)
    assert cut is not None and text.startswith(cut.rstrip("\ufffd")) and len(cut.encode()) <= 103
