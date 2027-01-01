"""Start review runs on Aegra: one thread per Gerrit change."""

from __future__ import annotations

import uuid
from typing import Any

import httpx

# Fixed namespace so a change always maps to the same thread.
THREAD_NAMESPACE = uuid.UUID("1f4f3a3e-6b0e-4f7e-9d5c-2a1c7e0b9f10")


def thread_id_for(host: str, change_number: int) -> str:
    return str(uuid.uuid5(THREAD_NAMESPACE, f"{host}/{change_number}"))


class AegraRunFailed(Exception):
    pass


class AegraRunner:
    """Thin wrapper over the LangGraph SDK as served by Aegra."""

    def __init__(self, url: str, assistant_id: str, api_key: str | None = None) -> None:
        from langgraph_sdk import get_client

        self._client = get_client(url=url, api_key=api_key)
        self._assistant_id = assistant_id

    async def is_busy(self, thread_id: str) -> bool:
        try:
            thread = await self._client.threads.get(thread_id)
        except httpx.HTTPStatusError as err:
            if err.response.status_code == 404:
                return False
            raise
        return thread.get("status") == "busy"

    async def start(
        self,
        *,
        host: str,
        change_number: int,
        project: str,
        request: dict[str, Any],
        metadata: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        """Create the change's thread if needed and start a run; returns (thread_id, run_id)."""
        thread_id = thread_id_for(host, change_number)
        await self._client.threads.create(
            thread_id=thread_id,
            metadata={"gerrit_host": host, "change": change_number, "project": project},
            if_exists="do_nothing",
        )
        run = await self._client.runs.create(
            thread_id,
            self._assistant_id,
            input={"request": request},
            metadata={"change": change_number, "project": project, **(metadata or {})},
            multitask_strategy="reject",
        )
        return thread_id, run["run_id"]

    async def wait(self, thread_id: str, run_id: str) -> dict[str, Any]:
        """Block until the run ends; returns the thread's final state values.

        Raises AegraRunFailed if the run failed or the server stopped waiting for it.
        """
        values = dict(await self._client.runs.join(thread_id, run_id))
        if "__error__" in values:
            error = values["__error__"]
            detail = (
                error.get("message") or error.get("error") if isinstance(error, dict) else error
            )
            raise AegraRunFailed(f"run {run_id} failed: {detail}")
        return values

    async def cancel(self, thread_id: str, run_id: str) -> None:
        await self._client.runs.cancel(thread_id, run_id)

    async def state(self, thread_id: str) -> dict[str, Any]:
        values = (await self._client.threads.get_state(thread_id))["values"]
        if not isinstance(values, dict):
            raise TypeError(f"unexpected state values of thread {thread_id}: {type(values)}")
        return values
