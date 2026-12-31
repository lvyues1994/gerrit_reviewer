"""Wiring from settings to live Gerrit objects."""

from __future__ import annotations

from urllib.parse import urlparse

from gerrit_reviewer.config import Settings
from gerrit_reviewer.gerrit.capabilities import Capabilities, capabilities_for
from gerrit_reviewer.gerrit.client import GerritClient, GerritError


def make_gerrit_client(settings: Settings) -> GerritClient:
    g = settings.gerrit
    password = g.http_password.get_secret_value() if g.http_password else None
    return GerritClient(
        g.url,
        g.username if password else None,
        password,
        timeout=g.timeout_s,
        verify=g.verify_tls,
        max_parallel=g.max_parallel_requests,
    )


async def resolve_bot_account_id(client: GerritClient, settings: Settings) -> int | None:
    if settings.gerrit.bot_account_id is not None:
        return settings.gerrit.bot_account_id
    if not client.authenticated:
        return None
    return (await client.get_self_account()).account_id


async def detect_capabilities(client: GerritClient, settings: Settings) -> Capabilities:
    try:
        version: str | None = await client.get_server_version()
    except GerritError:
        version = None
    try:
        experiments: set[str] | None = await client.list_enabled_experiments()
    except GerritError:
        experiments = None  # usual for a bot without the Administrate Server capability
    return capabilities_for(version, settings.gerrit.capability_overrides, experiments)


def publish_allowed(settings: Settings) -> bool:
    """Writes go only to the configured host or an explicitly allowed one."""
    host = urlparse(settings.gerrit.url).hostname or ""
    allowed = settings.gerrit.publish_hosts or [host]
    return host in allowed
