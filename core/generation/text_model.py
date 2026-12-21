"""在 TaskRunner 的工作线程里发出一次文字请求。"""
from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx
from httpx import InvalidURL
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAIError
from openai.types.chat import ChatCompletion

from core.common import api_protocol
from core.common import api_providers as api
from core.common.cancellation import CancelToken, GenerationCancelled
from core.generation.novel import Message, RequestRecord, Usage
from core.generation.streaming import EventSink, StreamEvent, TextPreview, clean_text, ignore_event

REQUEST_TOTAL_TIMEOUT = 300.0
REQUEST_CONNECT_TIMEOUT = 15.0


class RequestTimeoutError(ValueError):
    """模型请求超过桌面端允许的等待时间。"""


@dataclass(frozen=True)
class Reply:
    text: str
    request: RequestRecord

    @property
    def notice(self) -> str:
        if self.request.finish_reason == "content_filter":
            return "服务过滤了部分或全部内容"
        if self.request.finish_reason == "length":
            return "达到服务端长度上限，返回内容可能不完整"
        if not self.text.strip():
            return "模型未返回文字，请检查模型和服务配置"
        return ""


def response_usage(response: object) -> Usage:
    data = getattr(response, "usage", None)

    def value(field: str) -> int | None:
        number = getattr(data, field, None)
        return number if type(number) is int and number >= 0 else None

    return Usage(value("prompt_tokens"), value("completion_tokens"), value("total_tokens"))


def estimate_tokens(text: str) -> int:
    """沿用项目的字符估算公式，不用于控制请求或累计实测值。"""
    cjk = sum("\u3400" <= c <= "\u9fff" for c in text)
    return math.ceil(cjk / 1.5 + (len(text) - cjk) / 4)


class IncompleteStream(ValueError):
    """连接结束时没有收到可确认的完整流式响应。"""


def stream_options(stream: bool) -> dict:
    return {"stream": True, "stream_options": {"include_usage": True}} if stream else {}


async def _send_stream(config: api.APIConfig, messages: list[dict], token: CancelToken,
                       tools: list[dict] | None, on_event: EventSink,
                       *, discussion: bool = False, hide_preview: bool = False) -> ChatCompletion:
    async with api.AsyncOpenAI(api_key=config.api_key, base_url=config.base_url,
                               max_retries=0) as client:
        params = api_protocol._parameters(config, messages, tools=tools)
        params.update(stream=True)
        if config.protocol == api.PROTOCOL_CHAT:
            params["stream_options"] = {"include_usage": True}
            request = client.chat.completions.create(**params)
            stream = await request
            preview = TextPreview(on_event, (config.api_key, config.base_url),
                                  discussion=discussion, hidden=hide_preview)
            content: list[str] = []
            reasoning: list[str] = []
            calls: dict[int, dict[str, list[str]]] = {}
            model = reason = ""
            usage = None
            async with stream:
                content_type = stream.response.headers.get("content-type", "").lower()
                if "text/event-stream" not in content_type:
                    # 兼容忽略 stream=true 的网关，复用本次响应而不重复请求。
                    data = json.loads(await stream.response.aread())
                    return ChatCompletion.construct(**data)
                async for chunk in stream:
                    token.raise_if_cancelled()
                    model = chunk.model or model
                    usage = chunk.usage or usage
                    for choice in chunk.choices or ():
                        if choice.index != 0:
                            continue
                        delta = choice.delta
                        if reason and (getattr(delta, "content", None)
                                       or getattr(delta, "tool_calls", None)):
                            raise IncompleteStream("模型在结束标记后继续输出，本次回复未完成")
                        reason = choice.finish_reason or reason
                        if delta is None:
                            continue
                        if getattr(delta, "function_call", None):
                            raise IncompleteStream("模型返回了不兼容的工具调用协议")
                        if delta.content:
                            content.append(delta.content)
                            if not calls:
                                preview.append(delta.content)
                        thought = getattr(delta, "reasoning_content", None)
                        if isinstance(thought, str):
                            reasoning.append(thought)
                        for part in delta.tool_calls or ():
                            index = part.index
                            if type(index) is not int or index < 0 or getattr(part, "type", None) not in (None, "function"):
                                raise IncompleteStream("模型返回了不兼容的工具调用协议")
                            call = calls.setdefault(index, {"id": [], "name": [], "arguments": []})
                            if part.id:
                                call["id"].append(part.id)
                            if part.function:
                                call["name"].append(part.function.name or "")
                                call["arguments"].append(part.function.arguments or "")
                            on_event(StreamEvent("tool_call_delta", index=index))
            if reason not in ("stop", "length", "content_filter", "tool_calls"):
                raise IncompleteStream("模型流式响应缺少有效的结束标记，本次回复未完成")
            if not calls:
                preview.finish()
            tool_calls = [{"id": "".join(c["id"]), "type": "function",
                           "function": {"name": "".join(c["name"]),
                                         "arguments": "".join(c["arguments"])}}
                          for _, c in sorted(calls.items())]
            message = {"role": "assistant", "content": "".join(content),
                       "tool_calls": tool_calls}
            if reasoning:
                message["reasoning_content"] = "".join(reasoning)
            return ChatCompletion.construct(
                model=model, usage=usage,
                choices=[{"index": 0, "message": message,
                          "finish_reason": reason}],
            )
        # Responses streaming is normalized to the same internal ChatCompletion shape.
        stream_request = client.responses.create(**params)
        stream = await stream_request if hasattr(stream_request, "__await__") else stream_request
        preview = TextPreview(on_event, (config.api_key, config.base_url),
                              discussion=discussion, hidden=hide_preview)
        content: list[str] = []
        calls: dict[str, dict[str, list[str]]] = {}
        response = None
        async for event in stream:
            token.raise_if_cancelled()
            kind = getattr(event, "type", "")
            if kind == "response.output_text.delta":
                content.append(event.delta)
                preview.append(event.delta)
            elif kind == "response.output_item.added":
                item = event.item
                if getattr(item, "type", "") == "function_call":
                    key = item.id
                    calls[key] = {"id": [getattr(item, "call_id", "")],
                                  "name": [getattr(item, "name", "")],
                                  "arguments": [], "done": False}
            elif kind == "response.function_call_arguments.delta":
                item = calls.setdefault(event.item_id, {"id": [], "name": [],
                                                        "arguments": [], "done": False})
                item["arguments"].append(event.delta)
                on_event(StreamEvent("tool_call_delta", index=len(calls) - 1))
            elif kind == "response.output_item.done":
                item = getattr(event, "item", None)
                key = getattr(item, "id", None) or getattr(event, "item_id", None)
                if key in calls:
                    calls[key]["done"] = True
            elif kind in ("response.completed", "response.incomplete", "response.failed"):
                response = getattr(event, "response", None)
                if kind != "response.completed":
                    raise IncompleteStream("Responses API 未完成本次流式响应")
        preview.finish()
        if response is None:
            raise IncompleteStream("Responses API 流式响应缺少完成事件")
        if any(not call["done"] for call in calls.values()):
            raise IncompleteStream("Responses API 工具调用缺少完成事件")
        tool_calls = [{"id": c["id"][0], "type": "function",
                       "function": {"name": c["name"][0],
                                     "arguments": "".join(c["arguments"])}}
                      for c in calls.values()]
        return ChatCompletion.construct(
            model=getattr(response, "model", ""), usage=getattr(response, "usage", None),
            choices=[{"index": 0, "message": {"role": "assistant",
                      "content": "".join(content), "tool_calls": tool_calls},
                      "finish_reason": "tool_calls" if tool_calls else "stop"}],
        )


async def _send(config: api.APIConfig, messages: list[dict], token: CancelToken,
                progress: Callable[[str], None] | None = None, *,
                tools: list[dict] | None = None, stream: bool = False,
                on_event: EventSink = ignore_event, discussion: bool = False,
                hide_preview: bool = False) -> ChatCompletion:
    token.raise_if_cancelled()
    async with api.AsyncOpenAI(api_key=config.api_key, base_url=config.base_url,
                               max_retries=0) as client:
        token.raise_if_cancelled()
        task = asyncio.create_task(
            _send_stream(config, messages, token, tools, on_event, discussion=discussion,
                         hide_preview=hide_preview) if stream
            else api_protocol.create_completion(client, config, messages, tools=tools))
        try:
            if progress:
                progress("正在请求模型")
            on_event(StreamEvent("request_sent"))
            deadline = time.monotonic() + REQUEST_TOTAL_TIMEOUT
            while not task.done():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RequestTimeoutError(
                        f"模型响应超时（超过 {int(REQUEST_TOTAL_TIMEOUT // 60)} 分钟）")
                await asyncio.wait({task}, timeout=min(0.1, remaining))
                token.raise_if_cancelled()
            return task.result()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


def _tool_rejection(exc: APIStatusError) -> bool:
    body = exc.body
    if isinstance(body, dict):
        body = body.get("error", body)
    if isinstance(body, dict):
        body = " ".join(str(body.get(key, "")) for key in ("code", "param", "message"))
    if exc.status_code not in (400, 422, 501) or not isinstance(body, str):
        return False
    body = body.lower()
    return (any(word in body for word in ("tool", "function call", "function_call"))
            and any(word in body for word in ("not support", "unsupported", "not implement",
                                              "not allowed", "unknown", "不支持")))


def _stream_rejection(exc: APIStatusError) -> bool:
    body = exc.body
    if isinstance(body, dict):
        body = body.get("error", body)
    if isinstance(body, dict):
        body = " ".join(str(body.get(key, "")) for key in ("code", "param", "message"))
    if exc.status_code not in (400, 422, 501) or not isinstance(body, str):
        return False
    body = body.lower()
    return (any(word in body for word in ("stream", "流式"))
            and any(word in body for word in ("not support", "unsupported", "not implement",
                                              "not allowed", "unknown", "不支持")))


async def _checked(request: Awaitable[ChatCompletion], *, tools: bool = False) -> ChatCompletion:
    try:
        return await request
    except (APITimeoutError, httpx.TimeoutException):
        raise ValueError("等待模型响应超时，远端可能仍在处理") from None
    except APIConnectionError:
        raise ValueError("无法连接模型服务，请检查网络和服务地址") from None
    except APIStatusError as exc:
        if _stream_rejection(exc):
            raise ValueError("服务不支持流式请求，请检查服务是否支持 SSE 流式响应") from None
        if tools and _tool_rejection(exc):
            raise ValueError("服务或模型不支持作品查阅工具。可关闭查阅工具后重新发送") from None
        reason = {
            400: "请求无法处理，请检查模型支持的参数及上下文长度",
            401: "鉴权失败，请检查 API 密钥",
            402: "账户余额不足，请检查服务商账户余额",
            403: "当前账户没有模型访问权限",
            404: "未找到接口或模型，请检查服务地址、接口协议与模型名称",
            413: "服务端拒绝过大的请求，请核对材料及模型上下文长度",
            429: "服务限流或配额不足，请检查服务商账户",
        }.get(exc.status_code, "模型服务请求失败")
        if tools and exc.status_code in (400, 422):
            reason = "服务拒绝讨论请求，请检查工具协议兼容性及上下文长度"
        raise ValueError(f"{reason}（HTTP {exc.status_code}）") from None
    except InvalidURL:
        raise ValueError("模型服务地址无效，请检查连接配置") from None
    except api_protocol.ProtocolError:
        raise
    except (RequestTimeoutError, IncompleteStream):
        raise
    except (OpenAIError, ValueError, TypeError):
        # SDK 的解析异常可能携带响应原文，不能把它交给界面或任务日志。
        raise ValueError("模型请求或响应格式异常，请检查服务的对话接口配置") from None


async def request_chat(config: api.APIConfig, messages: list[dict], token: CancelToken,
                       tools: list[dict] | None, *, stream: bool = False,
                       on_event: EventSink = ignore_event,
                       hide_preview: bool = False) -> ChatCompletion:
    return await _checked(_send(config, messages, token, tools=tools, stream=stream,
                                on_event=on_event, discussion=True,
                                hide_preview=hide_preview), tools=bool(tools))


def complete(config: api.APIConfig, messages: tuple[Message, ...], token: CancelToken, *,
             progress: Callable[[str], None] | None = None, stream: bool = False,
             on_event: EventSink = ignore_event) -> Reply:
    """只发预览所用的消息，服务密钥和地址不进入作品。"""
    if not messages or not messages[-1].content.strip():
        raise ValueError("提示词不能为空")
    token.raise_if_cancelled()
    payload = [{"role": m.role, "content": m.content} for m in messages]
    on_event(StreamEvent("stream_started")) if stream else None
    try:
        request = (_send(config, payload, token, progress, stream=stream, on_event=on_event)
                   if stream else _send(config, payload, token, progress))
        response = asyncio.run(_checked(request))
    except GenerationCancelled:
        if stream: on_event(StreamEvent("stream_cancelled"))
        raise
    except Exception:
        if stream: on_event(StreamEvent("stream_failed"))
        raise
    token.raise_if_cancelled()
    choices = getattr(response, "choices", None)
    first = choices[0] if isinstance(choices, list) and choices else None
    content = getattr(getattr(first, "message", None), "content", None)
    secrets = (config.api_key, config.base_url)
    text = clean_text(content, secrets) if isinstance(content, str) else ""
    usage = response_usage(response)
    estimate = None
    if usage.actual is None and text.strip():
        estimate = estimate_tokens("".join(m.content for m in messages)) + estimate_tokens(text)
    model = getattr(response, "model", None)
    reason = getattr(first, "finish_reason", None)
    record = RequestRecord(messages, config.provider, config.model,
                           clean_text(model, secrets) if isinstance(model, str) else "", usage,
                           clean_text(reason, secrets) if isinstance(reason, str) else "", estimate)
    if stream: on_event(StreamEvent("stream_completed" if not record.finish_reason in ("length", "content_filter") else "stream_failed"))
    return Reply(text, record)
