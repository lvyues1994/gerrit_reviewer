"""search_code / list_files against a real Gerrit: authenticated shallow fetch of a change ref."""

from __future__ import annotations

import pytest

from gerrit_reviewer.agent.repository import RepositoryTools
from gerrit_reviewer.config import MirrorSettings
from gerrit_reviewer.runtime import make_git_mirror
from tests.integration.test_review_flow import change_under_review
from tests.integration.world import get_change, make_world

pytestmark = pytest.mark.integration


async def test_mirror_fetches_the_change_over_authenticated_http(gerrit_server, tmp_path):
    world = await make_world(gerrit_server.url)
    number = await change_under_review(world)
    settings = world.bot_settings().model_copy(
        update={"mirror": MirrorSettings(enabled=True, dir=tmp_path / "mirrors")}
    )
    revision = (await get_change(world.url, world.admin, number)).revision_by_number(2)
    assert revision is not None and revision.ref == f"refs/changes/{number % 100:02d}/{number}/2"
    tools = RepositoryTools(make_git_mirror(settings), world.project, revision.ref, 2)
    out = await tools.search_code({"pattern": "v59 = 59 * 2"})
    assert out.splitlines() == [
        '1 matches for "v59 = 59 * 2" at patch set 2:',
        "src/a.c:59:int v59 = 59 * 2;",
    ]
    assert (await tools.list_files({})).splitlines() == ['"/" at patch set 2:', "src/"]
