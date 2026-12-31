import json

import httpx
import respx

from gerrit_reviewer.diffmodel import file_diffs
from gerrit_reviewer.gerrit.client import GerritClient
from gerrit_reviewer.gerrit.models import DiffContent, DiffInfo
from gerrit_reviewer.gerrit.snapshot import compact_diff, compact_to_budget, fetch_patchset_diff
from gerrit_reviewer.render.numbered import render_numbered

BASE = "https://g.test"


def test_compaction_keeps_context_and_numbering():
    diff = DiffInfo(
        content=[
            DiffContent(ab=[f"x{i}" for i in range(1, 501)]),
            DiffContent(a=["old"], b=["new"]),
            DiffContent(ab=[f"y{i}" for i in range(1, 301)]),
        ]
    )
    compact = compact_diff(diff, keep=20)
    assert [(c.skip, len(c.ab or [])) for c in compact.content if c.ab is not None or c.skip] == [
        (None, 20),
        (460, 0),
        (None, 20),
        (None, 20),
        (260, 0),
        (None, 20),
    ]
    from gerrit_reviewer.diffmodel.hunks import build_file_diff

    full = render_numbered([build_file_diff("f", None, diff)]).text
    small = render_numbered([build_file_diff("f", None, compact)]).text
    assert full == small


def test_only_the_largest_files_are_compacted_to_fit_the_budget():
    big = DiffInfo(content=[DiffContent(ab=["x" * 9] * 1000), DiffContent(b=["new"])])
    small = DiffInfo(content=[DiffContent(ab=["y" * 9] * 300), DiffContent(b=["new"])])
    diffs = {"big.c": big, "small.c": small}
    assert compact_to_budget(diffs, 20_000, keep=50) == diffs
    compacted = compact_to_budget(diffs, 5_000, keep=50)
    assert compacted["small.c"] == small
    assert [c.skip for c in compacted["big.c"].content] == [None, 900, None, None]


def files_json(files):
    return ")]}'\n" + json.dumps(files)


@respx.mock
async def test_large_changes_are_detected_before_fetching_diffs():
    respx.get(f"{BASE}/changes/7/revisions/2/files/").mock(
        return_value=httpx.Response(
            200,
            text=files_json(
                {
                    "/COMMIT_MSG": {"status": "A", "lines_inserted": 5},
                    "big.c": {"lines_inserted": 30000},
                }
            ),
        )
    )
    diff = respx.get(url__regex=r".*/diff$")
    async with GerritClient(BASE) as client:
        result = await fetch_patchset_diff(
            client, 7, 2, max_files=100, max_changed_lines=20000, max_file_bytes=10**6
        )
    assert result.too_large == "the change touches 30005 lines (limit 20000)"
    assert result.diffs == {} and not diff.called


@respx.mock
async def test_oversized_files_are_listed_without_their_diff():
    respx.get(f"{BASE}/changes/7/revisions/2/files/").mock(
        return_value=httpx.Response(
            200,
            text=files_json(
                {
                    "gen.json": {"lines_inserted": 3, "size": 5_000_000},
                    "a.c": {"lines_inserted": 1, "size": 10},
                }
            ),
        )
    )
    respx.get(f"{BASE}/changes/7/revisions/2/files/a.c/diff").mock(
        return_value=httpx.Response(
            200,
            text=")]}'\n" + json.dumps({"change_type": "ADDED", "content": [{"b": ["int a;"]}]}),
        )
    )
    async with GerritClient(BASE) as client:
        result = await fetch_patchset_diff(
            client, 7, 2, max_files=100, max_changed_lines=1000, max_file_bytes=10**6
        )
    assert set(result.diffs) == {"a.c"}
    assert result.omitted == {"gen.json": "file too large to show (5000000 bytes)"}
    view = render_numbered(file_diffs(result, 3))
    assert (
        'Modifying "gen.json"\n(file too large to show (5000000 bytes), content not shown)'
        in view.text
    )


@respx.mock
async def test_old_versions_count_toward_the_size_limits():
    files = {
        "gone.min.js": {"status": "D", "lines_deleted": 1, "size": 0, "size_delta": -3_000_000},
        "a.c": {"lines_inserted": 1, "size": 10, "size_delta": 10},
    }
    respx.get(f"{BASE}/changes/7/revisions/2/files/").mock(
        return_value=httpx.Response(200, text=files_json(files))
    )
    respx.get(f"{BASE}/changes/7/revisions/2/files/a.c/diff").mock(
        return_value=httpx.Response(200, text=")]}'\n" + json.dumps({"content": [{"b": ["x"]}]}))
    )
    async with GerritClient(BASE) as client:
        result = await fetch_patchset_diff(client, 7, 2, max_file_bytes=10**6)
        assert result.omitted == {"gone.min.js": "file too large to show (3000000 bytes)"}
        assert set(result.diffs) == {"a.c"}
        capped = await fetch_patchset_diff(
            client, 7, 2, max_file_bytes=10**7, max_total_bytes=10**6
        )
    assert capped.too_large == "its files hold 3000010 bytes (limit 1000000)"
