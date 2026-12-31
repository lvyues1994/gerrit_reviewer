"""Dispatcher end to end: Gerrit events reach the scheduler and produce published reviews."""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

import pytest
from pydantic import SecretStr

from gerrit_reviewer.config import DispatcherSettings, LLMSettings
from gerrit_reviewer.dispatcher.service import Dispatcher, InProcessReviewRunner
from gerrit_reviewer.dispatcher.sources import Poller, StreamEventsSource, make_http_app
from tests.fake_openai import FakeOpenAI
from tests.integration.gerrit_server import free_ports
from tests.integration.test_review_flow import BASE, PS2
from tests.integration.world import create_change, edit_and_publish, make_world, merge

pytestmark = pytest.mark.integration

APPROVE = {"tool_calls": [("submit_review", {"summary": "Looks good.", "comments": []})]}


async def setup(gerrit_server, **dispatcher):
    world = await make_world(gerrit_server.url)
    base = await create_change(world.url, world.admin, world.project, "Add base", {"src/a.c": BASE})
    await merge(world.url, world.admin, base)
    fake = FakeOpenAI(lambda body: APPROVE)
    settings = world.bot_settings().model_copy(
        update={
            "llm": LLMSettings(base_url=fake.start(), model="fake-model", api_key=SecretStr("x")),
            "dispatcher": DispatcherSettings(debounce_s=1.0, in_process=True, **dispatcher),
        }
    )
    dispatcher_ = Dispatcher(settings, InProcessReviewRunner(settings))
    await dispatcher_.start()
    return world, fake, settings, dispatcher_


async def published(dispatcher, number, timeout=60.0):
    async def wait():
        while (number, "published") not in dispatcher.outcomes:
            await asyncio.sleep(0.2)

    await asyncio.wait_for(wait(), timeout)


async def stop(*tasks):
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_polling_alone_picks_up_new_changes(gerrit_server):
    world, fake, _settings, dispatcher = await setup(gerrit_server)
    poller = Poller(dispatcher.gerrit, dispatcher.notify, lookback=timedelta(seconds=5))
    task = asyncio.create_task(poller.run(0.5))
    try:
        number = await create_change(
            world.url, world.owner, world.project, "Polled", {"src/a.c": PS2}
        )
        await published(dispatcher, number)
        assert len(fake.requests) == 1
    finally:
        await stop(task)
        await dispatcher.scheduler.close()
        fake.stop()


async def _grant_stream_events(world, key_path: Path) -> None:
    import asyncssh

    key = asyncssh.generate_private_key("ssh-ed25519")
    key.write_private_key(str(key_path))
    async with world.admin.http(world.url) as http:
        resp = await http.post(
            f"/accounts/{world.bot.username}/sshkeys",
            content=key.export_public_key().decode(),
            headers={"Content-Type": "text/plain"},
        )
        resp.raise_for_status()
        group = json.loads((await http.get(f"/groups/{quote('Service Users')}")).text[4:])
        body = {
            "add": {
                "GLOBAL_CAPABILITIES": {
                    "permissions": {"streamEvents": {"rules": {group["id"]: {"action": "ALLOW"}}}}
                }
            }
        }
        (await http.post("/projects/All-Projects/access", json=body)).raise_for_status()


def _known_hosts(site: Path, port: int, target: Path) -> None:
    entries = []
    for pub in sorted((site / "etc").glob("ssh_host_*_key.pub")):
        key_type, key = pub.read_text().split()[:2]
        entries.append(f"[127.0.0.1]:{port} {key_type} {key}")
    target.write_text("\n".join(entries) + "\n")


async def test_stream_events_trigger_reviews_and_reconnect_catches_up(gerrit_server, tmp_path):
    if gerrit_server.work_dir is None or gerrit_server.ssh_port is None:
        pytest.skip("needs a Gerrit started by the harness (SSH port and host keys)")
    world, fake, settings, dispatcher = await setup(gerrit_server)
    key_path, known_hosts = tmp_path / "id_ed25519", tmp_path / "known_hosts"
    await _grant_stream_events(world, key_path)
    _known_hosts(gerrit_server.work_dir / "site", gerrit_server.ssh_port, known_hosts)
    gerrit = settings.gerrit.model_copy(
        update={
            "ssh_host": "127.0.0.1",
            "ssh_port": gerrit_server.ssh_port,
            "ssh_username": world.bot.username,
            "ssh_key_path": str(key_path),
            "ssh_known_hosts": str(known_hosts),
        }
    )
    settings = settings.model_copy(update={"gerrit": gerrit})
    dispatcher.settings = settings
    poller = Poller(dispatcher.gerrit, dispatcher.notify, lookback=timedelta(seconds=5))
    stream = StreamEventsSource(settings, dispatcher.notify, poller.poll_once)
    task = asyncio.create_task(stream.run())
    try:
        await asyncio.wait_for(stream.connected.wait(), 30)
        number = await create_change(
            world.url, world.owner, world.project, "Streamed", {"src/a.c": PS2}
        )
        await published(dispatcher, number)
        # Its own review event must not start another run.
        await asyncio.sleep(settings.dispatcher.debounce_s + 1)
        assert dispatcher.outcomes.count((number, "published")) == 1
        assert len(fake.requests) == 1
    finally:
        await stop(task)
        await dispatcher.scheduler.close()
        fake.stop()


async def test_webhooks_plugin_payload_is_understood(gerrit_server):
    secret = uuid.uuid4().hex
    world, fake, settings, dispatcher = await setup(gerrit_server, http_secret=SecretStr(secret))
    import uvicorn

    (port,) = free_ports(1)
    app = make_http_app(settings, dispatcher.notify, dispatcher.status)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            await asyncio.sleep(0.05)
        config = (
            '[remote "reviewer"]\n'
            f"  url = http://127.0.0.1:{port}/hooks/{secret}/gerrit\n"
            "  event = patchset-created\n"
            "  event = comment-added\n"
        )
        async with world.admin.client(world.url) as client:
            meta = await client.request(
                "POST",
                "/changes/",
                json_body={
                    "project": world.project,
                    "branch": "refs/meta/config",
                    "subject": "Webhooks",
                },
            )
        await edit_and_publish(world.url, world.admin, meta["_number"], {"webhooks.config": config})
        await merge(world.url, world.admin, meta["_number"])

        number = await create_change(
            world.url, world.owner, world.project, "Hooked", {"src/a.c": PS2}
        )
        await published(dispatcher, number)
        assert len(fake.requests) == 1
    finally:
        server.should_exit = True
        with contextlib.suppress(Exception):
            await asyncio.wait_for(task, 10)
        await dispatcher.scheduler.close()
        fake.stop()
