import os

import pytest

from tests.fake_langfuse import PUBLIC_KEY, SECRET_KEY, FakeLangfuse


@pytest.fixture(scope="session")
def langfuse_server():
    """A fake Langfuse for the whole session: the SDK keeps one client per public key."""
    pytest.importorskip("langfuse", reason="needs the tracing extra: pip install -e '.[tracing]'")
    fake = FakeLangfuse()
    env = {
        "LANGFUSE_PUBLIC_KEY": PUBLIC_KEY,
        "LANGFUSE_SECRET_KEY": SECRET_KEY,
        "LANGFUSE_BASE_URL": fake.start(),
    }
    saved = {key: os.environ.get(key) for key in env}
    os.environ.update(env)
    try:
        yield fake
    finally:
        from langfuse import get_client

        get_client().shutdown()
        fake.stop()
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@pytest.fixture
def langfuse(langfuse_server):
    langfuse_server.clear()
    return langfuse_server
