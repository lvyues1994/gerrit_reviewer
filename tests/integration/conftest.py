import os

import pytest

from tests.integration.gerrit_server import GerritServer, start_gerrit


@pytest.fixture(scope="session")
def gerrit_server():
    """A private Gerrit for this test session, or an existing private one via GERRIT_IT_URL."""
    url = os.environ.get("GERRIT_IT_URL")
    if url:
        yield GerritServer(url=url.rstrip("/"))
        return
    server = start_gerrit()
    try:
        yield server
    finally:
        server.stop()
