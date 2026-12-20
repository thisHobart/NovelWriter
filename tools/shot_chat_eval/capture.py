"""Capture text service requests and local frame-tool calls for either protocol."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from hashlib import sha256
from time import monotonic
from typing import Any
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletion

from core.common import api_protocol, api_providers
from core.short_video.v2.frame_agent import FrameAgent


def parse_arguments(raw: Any) -> Any:
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return raw


def capture_image(url: str) -> dict:
    if not url.startswith("data:"):
        return {"url_sha256": sha256(url.encode()).hexdigest(), "url": "[URL OMITTED]"}
    header, _, encoded = url.partition(",")
    image = {"url": "[IMAGE DATA OMITTED]", "mime_type": header[5:].split(";")[0]}
    try:
        binary = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        return {**image, "decode_error": True}
    return {**image, "sha256": sha256(binary).hexdigest(), "bytes": len(binary)}


def capture_messages(messages: list[dict]) -> list[dict]:
    captured = deepcopy(messages)
    for message in captured:
        message.pop("reasoning_content", None)
        content = message.get("content")
        if isinstance(content, list):
            for part in content:
                image = part.get("image_url")
                if image and isinstance(image.get("url"), str):
                    part["image_url"] = {**image, **capture_image(image["url"])}
    return captured


def sanitize(value: Any, api_key: str) -> Any:
    """Keep response evidence without persisting credentials echoed by a provider."""
    if isinstance(value, dict):
        return {
            k: sanitize(v, api_key)
            for k, v in value.items()
            if str(k).lower() not in {"authorization", "api_key", "api-key", "access_token"}
        }
    if isinstance(value, list):
        return [sanitize(item, api_key) for item in value]
    if isinstance(value, str) and api_key and api_key != "not-needed":
        return value.replace(api_key, "[REDACTED]")
    return value


class Capture:
    def __init__(self, timeout: float, api_key: str, *, direct: bool) -> None:
        self.timeout = timeout
        self.api_key = api_key
        self.direct = direct
        self.requests: list[dict] = []
        self.tools: list[dict] = []

    def error(self, exc: BaseException) -> dict:
        # Provider-generated image errors sometimes echo the source Base64 in the body.
        detail = str(exc)
        if "data:image/" in detail.lower():
            detail = "Provider error included image data."
        return sanitize(
            {
                "type": type(exc).__name__,
                "status_code": getattr(exc, "status_code", None),
                "code": getattr(exc, "code", None),
                "message": detail[:1200],
            },
            self.api_key,
        )

    def _record_tool_output_messages(self, messages: list[dict]) -> None:
        by_id = {event["call_id"]: event for event in self.tools}
        for message in messages:
            if message["role"] == "tool" and (event := by_id.get(message.get("tool_call_id"))):
                result = parse_arguments(message.get("content"))
                event["result"] = result
                if isinstance(result, dict) and "error" in result:
                    event["error"] = result["error"]
                event["sent_to_model"] = True

    def _record_tool_calls(self, calls: list[dict]) -> None:
        for call in calls:
            function = call.get("function") or {}
            self.tools.append(
                {
                    "name": function.get("name"),
                    "call_id": call.get("id"),
                    "arguments": parse_arguments(function.get("arguments")),
                    "result": None,
                    "error": None,
                    "executed": False,
                    "sent_to_model": False,
                }
            )

    @contextmanager
    def installed(self) -> Iterator[None]:
        send = api_protocol.create_completion
        invoke_tool = FrameAgent._call
        make_client = api_providers.AsyncOpenAI

        async def observed_create(
            client: AsyncOpenAI, config: api_providers.APIConfig, messages: list[dict], **kwargs: Any
        ) -> ChatCompletion:
            self._record_tool_output_messages(messages)
            entry = {
                "index": len(self.requests) + 1,
                "messages": capture_messages(messages),
                "tools": deepcopy(kwargs.get("tools") or []),
                "model": config.model,
                "protocol": config.protocol,
                "temperature": kwargs.get("temperature"),
                "max_tokens": kwargs.get("max_tokens"),
                "extra_body": api_providers.request_options(config.provider),
                "response": None,
                "error": None,
            }
            self.requests.append(entry)
            start = monotonic()
            try:
                async with asyncio.timeout(self.timeout):
                    result = await send(client, config, messages, **kwargs)
                choice = result.choices[0]
                # The application consumes the first choice. Preserve its final text and tools.
                response = choice.message.model_dump(
                    include={"role", "content", "tool_calls", "refusal"}, exclude_none=False
                )
                response["finish_reason"] = choice.finish_reason
                response["model"] = result.model
                if result.usage is not None:
                    response["usage"] = result.usage.model_dump()
                entry["response"] = response
                self._record_tool_calls(response.get("tool_calls") or [])
                return result
            except Exception as exc:
                entry["error"] = self.error(exc)
                raise
            finally:
                entry["elapsed_seconds"] = round(monotonic() - start, 3)

        def observed_tool(agent: FrameAgent, name: str, args: dict) -> dict:
            event = next(
                (
                    event
                    for event in self.tools
                    if not event["executed"]
                    and event["name"] == name
                    and event["arguments"] == args
                ),
                None,
            )
            if event is not None:
                event["executed"] = True
                event["video_inspection"] = deepcopy(agent.video_inspection)
            try:
                result = invoke_tool(agent, name, args)
            except Exception as exc:
                if event is not None:
                    event["error"] = self.error(exc)
                raise
            if event is not None:
                event["result"] = deepcopy(result)
            return result

        def direct_client(*args: Any, **kwargs: Any) -> AsyncOpenAI:
            return make_client(
                *args,
                **kwargs,
                http_client=httpx.AsyncClient(trust_env=False, timeout=self.timeout),
            )

        with ExitStack() as patches:
            patches.enter_context(patch.object(api_protocol, "create_completion", new=observed_create))
            patches.enter_context(patch.object(FrameAgent, "_call", new=observed_tool))
            if self.direct:
                patches.enter_context(patch.object(api_providers, "AsyncOpenAI", new=direct_client))
            yield
