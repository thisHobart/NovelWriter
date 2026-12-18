"""Stateless ComfyUI protocol shared by independent media workspaces."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx


class ComfyAPI:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http

    async def request(self, method: str, path: str, **kwargs: Any) -> dict:
        response = await self.http.request(method, path, **kwargs)
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError(f"ComfyUI {path} 未返回 JSON 对象")
        return result

    async def status(self) -> dict:
        system = await self.request("GET", "/system_stats")
        nodes = await self.request("GET", "/object_info")
        return {"system": system["system"], "nodes": nodes}

    async def submit(self, workflow: dict, request_id: str) -> dict:
        return await self.request(
            "POST",
            "/prompt",
            json={
                "prompt": workflow,
                "client_id": request_id,
                "extra_data": {"novelwriter_request_id": request_id},
            },
        )

    async def job(self, remote_id: str) -> dict:
        history = await self.request("GET", "/history/" + quote(remote_id, safe=""))
        if remote_id in history:
            return {"history": history[remote_id], "state": "finished"}
        queue = await self.request("GET", "/queue")
        for key, state in [("queue_running", "running"), ("queue_pending", "queued")]:
            if any(item[1] == remote_id for item in queue[key]):
                return {"state": state}
        return {"state": "unknown"}

    async def find(self, request_id: str) -> dict:
        queue = await self.request("GET", "/queue")
        history = await self.request("GET", "/history")
        prompts = queue["queue_running"] + queue["queue_pending"]
        prompts.extend(item["prompt"] for item in history.values() if "prompt" in item)
        for prompt in prompts:
            if prompt[3].get("novelwriter_request_id") == request_id:
                return {"remote_job_id": prompt[1]}
        return {"remote_job_id": None}
