"""在 TaskRunner 的工作线程里发出一次文字请求。"""
from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from httpx import InvalidURL
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAIError
from openai.types.chat import ChatCompletion

from core.common import api_protocol
from core.common import api_providers as api
from core.common.cancellation import CancelToken
from core.generation.novel import Message, RequestRecord, Usage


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


async def _send(config: api.APIConfig, messages: list[dict], token: CancelToken,
                progress: Callable[[str], None] | None = None, *,
                tools: list[dict] | None = None) -> ChatCompletion:
    token.raise_if_cancelled()
    async with api.AsyncOpenAI(api_key=config.api_key, base_url=config.base_url,
                               max_retries=0) as client:
        token.raise_if_cancelled()
        task = asyncio.create_task(api_protocol.create_completion(client, config, messages, tools=tools))
        try:
            if progress:
                progress("正在请求模型")
            while not task.done():
                await asyncio.wait({task}, timeout=0.1)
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


async def _checked(request: Awaitable[ChatCompletion], *, tools: bool = False) -> ChatCompletion:
    try:
        return await request
    except APITimeoutError:
        raise ValueError("等待模型响应超时，远端可能仍在处理") from None
    except APIConnectionError:
        raise ValueError("无法连接模型服务，请检查网络和服务地址") from None
    except APIStatusError as exc:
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
    except (OpenAIError, ValueError, TypeError):
        # SDK 的解析异常可能携带响应原文，不能把它交给界面或任务日志。
        raise ValueError("模型请求或响应格式异常，请检查服务的对话接口配置") from None


async def request_chat(config: api.APIConfig, messages: list[dict], token: CancelToken,
                       tools: list[dict] | None) -> ChatCompletion:
    return await _checked(_send(config, messages, token, tools=tools), tools=bool(tools))


def complete(config: api.APIConfig, messages: tuple[Message, ...], token: CancelToken, *,
             progress: Callable[[str], None] | None = None) -> Reply:
    """只发预览所用的消息，服务密钥和地址不进入作品。"""
    if not messages or not messages[-1].content.strip():
        raise ValueError("提示词不能为空")
    token.raise_if_cancelled()
    payload = [{"role": m.role, "content": m.content} for m in messages]
    response = asyncio.run(_checked(_send(config, payload, token, progress)))
    token.raise_if_cancelled()
    choices = getattr(response, "choices", None)
    first = choices[0] if isinstance(choices, list) and choices else None
    content = getattr(getattr(first, "message", None), "content", None)
    text = content if isinstance(content, str) else ""
    usage = response_usage(response)
    estimate = None
    if usage.actual is None and text.strip():
        estimate = estimate_tokens("".join(m.content for m in messages)) + estimate_tokens(text)
    model = getattr(response, "model", None)
    reason = getattr(first, "finish_reason", None)
    record = RequestRecord(messages, config.provider, config.model,
                           model if isinstance(model, str) else "", usage,
                           reason if isinstance(reason, str) else "", estimate)
    return Reply(text, record)
