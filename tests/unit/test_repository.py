import asyncio
import os
import random
import subprocess
from pathlib import Path

import pytest

from gerrit_reviewer.agent.repository import GitMirror, MirrorError, RepositoryTools

REF = "refs/changes/42/42/2"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env={
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "HOME": str(repo),
            "PATH": "/usr/bin:/bin",
        },
    ).stdout


@pytest.fixture
def origin(tmp_path):
    repo = tmp_path / "origin"
    repo.mkdir()
    git(repo, "init", "--quiet")
    (repo / "src").mkdir()
    (repo / "src" / "api.h").write_text("int compute(int x);\nint helper(void);\n")
    (repo / "src" / "main.c").write_text(
        '#include "api.h"\nint main(void) { return compute(1); }\n'
    )
    (repo / "README").write_text("demo\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@x", "commit", "--quiet", "-m", "c")
    git(repo, "update-ref", REF, "HEAD")
    return repo


@pytest.fixture
def tools(tmp_path, origin):
    mirror = GitMirror(tmp_path / "mirrors", lambda project: str(origin))
    return RepositoryTools(mirror, "platform/demo", REF, 2, max_results=2)


async def test_search_code_finds_lines_with_paths(tools):
    out = await tools.search_code({"pattern": "compute"})
    assert out.splitlines() == [
        '2 matches for "compute" at patch set 2:',
        "src/api.h:1:int compute(int x);",
        "src/main.c:2:int main(void) { return compute(1); }",
    ]
    assert (
        await tools.search_code({"pattern": "comp[a-z]+e", "regex": True, "path": "*.h"})
    ).splitlines()[1:] == ["src/api.h:1:int compute(int x);"]
    assert (
        await tools.search_code({"pattern": "absent"}) == 'No matches for "absent" at patch set 2.'
    )
    truncated = await tools.search_code({"pattern": "int"})
    assert "showing the first 2; narrow the search with path" in truncated.splitlines()[0]


async def test_list_files_marks_directories(tools):
    assert (await tools.list_files({})).splitlines() == ['"/" at patch set 2:', "README", "src/"]
    assert (await tools.list_files({"path": "src/"})).splitlines()[1:] == [
        "src/api.h",
        "src/main.c",
    ]
    assert "is not a directory" in await tools.list_files({"path": "nope"})


async def test_failures_come_back_as_messages(tmp_path):
    mirror = GitMirror(tmp_path / "mirrors", lambda project: str(tmp_path / "missing"))
    tools = RepositoryTools(mirror, "p", REF, 1)
    assert (await tools.search_code({"pattern": "x"})).startswith("search_code failed:")


async def test_search_output_is_capped_in_bytes(tmp_path, origin):
    mirror = GitMirror(tmp_path / "mirrors", lambda project: str(origin), max_output_bytes=100)
    tools = RepositoryTools(mirror, "platform/demo", REF, 2)
    out = await tools.search_code({"pattern": "int"})
    assert out.splitlines()[0].startswith('At least 1 matches for "int" at patch set 2')
    assert "output limit" in out.splitlines()[0]


async def test_concurrent_fetches_share_the_mirror_and_old_refs_are_forgotten(tmp_path, origin):
    refs = [REF, "refs/changes/43/43/1", "refs/changes/44/44/1"]
    for ref in refs[1:]:
        git(origin, "update-ref", ref, "HEAD")
    root = tmp_path / "mirrors"
    shas = await asyncio.gather(
        *(GitMirror(root, lambda p: str(origin), kept_refs=2).revision("demo", r) for r in refs)
    )
    assert len(set(shas)) == 1
    kept = subprocess.run(
        ["git", f"--git-dir={root / 'demo.git'}", "for-each-ref", "--format=%(refname)"],
        check=True, capture_output=True, text=True,
    ).stdout.split()  # fmt: skip
    assert len(kept) == 2 and all(r.startswith("refs/review/") for r in kept)


async def test_git_and_its_helpers_are_stopped_on_timeout(tmp_path):
    mirror = GitMirror(tmp_path, lambda p: "", timeout_s=0.5)
    # Unique, so that no other process's command line contains it.
    marker = f"30.{os.getpid()}{random.randint(10**5, 10**6)}"
    # Helpers that outlive git keep its pipes open; the call must not wait for them.
    with pytest.raises(MirrorError, match="timed out"):
        async with asyncio.timeout(5):
            await mirror.git("-c", f"alias.slow=!sleep {marker}", "slow")

    def sleeping() -> bool:
        for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
            try:
                if marker.encode() in cmdline.read_bytes():
                    return True
            except OSError:
                pass
        return False

    for _ in range(50):
        if not sleeping():
            break
        await asyncio.sleep(0.02)
    assert not sleeping()
