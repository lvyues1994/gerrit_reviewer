"""Event sources: REST polling (always), SSH stream-events, and an HTTP receiver."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from gerrit_reviewer.config import Settings
from gerrit_reviewer.dispatcher.events import (
    POLL,
    STREAM_SUBSCRIPTIONS,
    TRIGGER,
    ChangeEvent,
    parse_gerrit_event,
)
from gerrit_reviewer.gerrit.client import GerritClient
from gerrit_reviewer.gerrit.models import parse_timestamp

log = logging.getLogger(__name__)

Notify = Callable[[ChangeEvent], None]
# Gerrit's after: operator has one-second resolution; overlap polls a little.
POLL_OVERLAP = timedelta(seconds=5)
PAGE_SIZE = 100


# Gerrit events are a few kB; comments are capped by Gerrit's commentSizeLimit.
MAX_REQUEST_BYTES = 1_000_000


class Poller:
    """Finds open changes updated since the last poll; the planner decides what they need.

    This is the reconciliation path: it catches everything push sources missed.
    """

    def __init__(
        self,
        gerrit: Callable[[], GerritClient],
        notify: Notify,
        *,
        lookback: timedelta,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._gerrit = gerrit
        self._notify = notify
        self._now = now
        self._lookback = lookback
        self.watermark = now() - lookback
        # Last update time reported per change; overlapping polls see changes again.
        self._reported: dict[int, datetime] = {}
        self.last_success: datetime | None = None
        self.failures = 0

    def status(self) -> dict[str, Any]:
        last = self.last_success.isoformat() if self.last_success else None
        return {"last_success": last, "consecutive_failures": self.failures}

    async def poll_once(self) -> int:
        since = (self.watermark - POLL_OVERLAP).astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
        query = f'status:open after:"{since}"'
        found = 0
        newest = self.watermark
        async with self._gerrit() as client:
            start = 0
            while True:
                page = await client.query_changes(query, limit=PAGE_SIZE, start=start)
                for change in page:
                    updated = parse_timestamp(change.updated)
                    newest = max(newest, updated)
                    reported = self._reported.get(change.number)
                    if reported is not None and reported >= updated:
                        continue
                    self._reported[change.number] = updated
                    self._notify(ChangeEvent(POLL, change.number, change.project, None, POLL))
                    found += 1
                if not page or not page[-1].more_changes:
                    break
                start += len(page)
        self.watermark = newest
        horizon = newest - self._lookback - POLL_OVERLAP
        self._reported = {n: t for n, t in self._reported.items() if t >= horizon}
        self.last_success = self._now()
        if self.failures:
            log.info("polling Gerrit works again after %d failures", self.failures)
            self.failures = 0
        return found

    async def run(self, interval_s: float) -> None:
        while True:
            try:
                await self.poll_once()
            except Exception as err:
                self.failures += 1
                # One traceback per outage, then a line per attempt.
                if self.failures == 1:
                    log.exception("polling Gerrit failed")
                else:
                    log.warning("polling Gerrit failed %d times in a row: %s", self.failures, err)
            await asyncio.sleep(interval_s)


class StreamEventsSource:
    """Follows ``gerrit stream-events`` over SSH and reconnects with backoff.

    After every (re)connect it runs ``on_connected`` so that the poller catches up on events
    published while the stream was down.
    """

    def __init__(
        self,
        settings: Settings,
        notify: Notify,
        on_connected: Callable[[], Awaitable[Any]],
    ) -> None:
        g = settings.gerrit
        if not g.ssh_host:
            raise ValueError("gerrit.ssh_host is required for stream-events")
        self._host = g.ssh_host
        self._port = g.ssh_port
        self._username = g.ssh_username or g.username
        self._key = g.ssh_key_path
        self._known_hosts = g.ssh_known_hosts
        self._notify = notify
        self._on_connected = on_connected
        self.connected = asyncio.Event()

    def _command(self) -> str:
        return "gerrit stream-events " + " ".join(f"-s {kind}" for kind in STREAM_SUBSCRIPTIONS)

    async def run(self) -> None:
        import asyncssh

        backoff = 1.0
        while True:
            try:
                # stream-events is silent when nothing happens; keepalives tell a quiet
                # stream from a dead connection.
                options: dict[str, Any] = {
                    "port": self._port,
                    "username": self._username,
                    "keepalive_interval": 30,
                    "keepalive_count_max": 3,
                }
                if self._key:
                    options["client_keys"] = [self._key]
                if self._known_hosts:
                    options["known_hosts"] = self._known_hosts
                async with (
                    asyncssh.connect(self._host, **options) as conn,
                    conn.create_process(self._command()) as process,
                ):
                    backoff = 1.0
                    self.connected.set()
                    await self._on_connected()
                    async for line in process.stdout:
                        self._handle_line(line)
            except asyncio.CancelledError:
                raise
            except Exception as err:
                log.warning("stream-events connection lost: %s", err)
            self.connected.clear()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)

    def _handle_line(self, line: str) -> None:
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            log.warning("ignoring malformed stream-events line")
            return
        event = parse_gerrit_event(payload, "stream")
        if event is not None:
            self._notify(event)


def make_http_app(settings: Settings, notify: Notify, status: Callable[[], dict[str, Any]]) -> Any:
    """Starlette app for the webhooks plugin and CI.

    ``POST /hooks/<secret>/gerrit`` takes a Gerrit event (same JSON as stream-events);
    ``POST /hooks/<secret>/trigger`` takes ``{"change": <number>}``. The webhooks plugin cannot
    sign requests, so the secret is part of the URL; ``dispatcher.allowed_ips`` narrows senders.
    """
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse, PlainTextResponse
    from starlette.routing import Route

    d = settings.dispatcher
    if d.http_secret is None or not d.http_secret.get_secret_value():
        raise ValueError("dispatcher.http_secret is required for the HTTP receiver")
    secret = d.http_secret.get_secret_value()
    allowed = set(d.allowed_ips)

    async def read_json(request: Request) -> Any:
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_REQUEST_BYTES:
                raise ValueError("request body too large")
        return json.loads(body)

    def authorized(request: Request) -> bool:
        given = str(request.path_params.get("secret", ""))
        if not hmac.compare_digest(given.encode(), secret.encode()):
            return False
        return not allowed or (request.client is not None and request.client.host in allowed)

    async def gerrit_event(request: Request) -> Any:
        if not authorized(request):
            return PlainTextResponse("forbidden", status_code=403)
        try:
            payload = await read_json(request)
        except ValueError:
            return PlainTextResponse("body must be a JSON Gerrit event", status_code=400)
        event = parse_gerrit_event(payload, "webhook") if isinstance(payload, dict) else None
        if event is not None:
            notify(event)
        return JSONResponse({"accepted": event is not None})

    async def trigger(request: Request) -> Any:
        if not authorized(request):
            return PlainTextResponse("forbidden", status_code=403)
        try:
            payload = await read_json(request)
            number = int(payload["change"])
        except (KeyError, TypeError, ValueError):
            return PlainTextResponse('body must be {"change": <number>}', status_code=400)
        notify(ChangeEvent(TRIGGER, number, payload.get("project"), None, "ci"))
        return JSONResponse({"accepted": True, "change": number})

    async def health(_request: Request) -> Any:
        return JSONResponse({"status": "ok", **status()})

    return Starlette(
        routes=[
            Route("/hooks/{secret}/gerrit", gerrit_event, methods=["POST"]),
            Route("/hooks/{secret}/trigger", trigger, methods=["POST"]),
            Route("/healthz", health, methods=["GET"]),
        ]
    )
