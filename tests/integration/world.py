"""Accounts, projects and changes on the private test Gerrit."""

from __future__ import annotations

import base64
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import SecretStr

from gerrit_reviewer.config import GerritSettings, PolicySettings, Settings
from gerrit_reviewer.gerrit.client import GerritClient
from gerrit_reviewer.gerrit.models import ChangeInfo, CommentInfo, comments_by_path
from tests.integration.gerrit_server import ADMIN


@dataclass
class Account:
    username: str
    password: str
    account_id: int
    name: str

    def client(self, url: str) -> GerritClient:
        return GerritClient(url, self.username, self.password)

    def http(self, url: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=f"{url}/a", auth=(self.username, self.password), timeout=60
        )


@dataclass
class World:
    url: str
    project: str
    admin: Account
    owner: Account
    bot: Account

    def bot_settings(self, *, fix_suggestions: bool | None = None, **policy: Any) -> Settings:
        overrides = {} if fix_suggestions is None else {"fix_suggestions": fix_suggestions}
        return Settings(
            gerrit=GerritSettings(
                url=self.url,
                username=self.bot.username,
                http_password=SecretStr(self.bot.password),
                capability_overrides=overrides,
            ),
            policy=PolicySettings(projects=[self.project], **policy),
        )


async def _create_account(admin: GerritClient, username: str, name: str) -> Account:
    password = uuid.uuid4().hex
    info = await admin.request(
        "PUT", f"/accounts/{username}", json_body={"name": name, "http_password": password}
    )
    return Account(username, password, info["_account_id"], name)


async def make_world(url: str) -> World:
    suffix = uuid.uuid4().hex[:8]
    async with GerritClient(url, *ADMIN) as admin:
        self_info = await admin.get_self_account()
        assert self_info.account_id is not None
        owner = await _create_account(admin, f"owner-{suffix}", f"Owner {suffix}")
        bot = await _create_account(admin, f"ai-{suffix}", f"AI Reviewer {suffix}")
        await admin.request("PUT", f"/groups/{quote('Service Users')}/members/{bot.username}")
        project = f"proj-{suffix}"
        await admin.request(
            "PUT",
            f"/projects/{project}",
            json_body={"create_empty_commit": True, "branches": ["main"]},
        )
    return World(url, project, Account(*ADMIN, self_info.account_id, "Administrator"), owner, bot)


async def edit_and_publish(
    url: str, account: Account, number: int, files: dict[str, str | None]
) -> None:
    async with account.http(url) as http:
        for path, content in files.items():
            target = f"/changes/{number}/edit/{quote(path, safe='')}"
            if content is None:
                resp = await http.delete(target)
            else:
                resp = await http.put(
                    target,
                    content=content.encode(),
                    headers={"Content-Type": "application/octet-stream"},
                )
            resp.raise_for_status()
        resp = await http.post(f"/changes/{number}/edit:publish", json={"notify": "NONE"})
        resp.raise_for_status()


async def create_change(
    url: str, account: Account, project: str, subject: str, files: dict[str, str | None]
) -> int:
    async with account.client(url) as client:
        data = await client.request(
            "POST",
            "/changes/",
            json_body={"project": project, "branch": "main", "subject": subject},
        )
    number = data["_number"]
    await edit_and_publish(url, account, number, files)
    return number


async def merge(url: str, admin: Account, number: int) -> None:
    async with admin.client(url) as client:
        await client.request(
            "POST",
            f"/changes/{number}/revisions/current/review",
            json_body={"labels": {"Code-Review": 2}},
        )
        await client.request("POST", f"/changes/{number}/submit", json_body={})


async def owner_reply(
    url: str,
    owner: Account,
    number: int,
    thread_root: CommentInfo,
    last: CommentInfo,
    message: str,
    *,
    unresolved: bool,
) -> None:
    comment: dict[str, Any] = {"in_reply_to": last.id, "message": message, "unresolved": unresolved}
    if thread_root.range is not None:
        comment["range"] = thread_root.range.to_json()
    if thread_root.line is not None:
        comment["line"] = thread_root.line
    async with owner.client(url) as client:
        await client.request(
            "POST",
            f"/changes/{number}/revisions/{thread_root.patch_set}/review",
            json_body={"comments": {thread_root.path: [comment]}},
        )


async def apply_fix_and_read(
    url: str, account: Account, number: int, patch_set: int, fix_id: str, path: str
) -> str:
    async with account.http(url) as http:
        resp = await http.post(
            f"/changes/{number}/revisions/{patch_set}/fixes/{quote(fix_id, safe='')}/apply"
        )
        resp.raise_for_status()
        resp = await http.get(
            f"/changes/{number}/edit/{quote(path, safe='')}", headers={"Accept": "text/plain"}
        )
        resp.raise_for_status()
        text = base64.b64decode(resp.text).decode()
        (await http.delete(f"/changes/{number}/edit")).raise_for_status()
    return text


async def change_detail(url: str, account: Account, number: int) -> dict[str, Any]:
    async with account.client(url) as client:
        return await client.request(
            "GET",
            f"/changes/{number}",
            params=[("o", "DETAILED_LABELS"), ("o", "MESSAGES"), ("o", "CURRENT_REVISION")],
        )


async def all_comments(url: str, account: Account, number: int) -> list[CommentInfo]:
    async with account.client(url) as client:
        return comments_by_path(await client.list_comments(number))


async def get_change(url: str, account: Account, number: int) -> ChangeInfo:
    async with account.client(url) as client:
        return await client.get_change(number, ["ALL_REVISIONS", "MESSAGES"])


def vote_of(detail: dict[str, Any], account_id: int, label: str = "Code-Review") -> int | None:
    for approval in detail.get("labels", {}).get(label, {}).get("all", []):
        if approval.get("_account_id") == account_id:
            return approval.get("value")
    return None
