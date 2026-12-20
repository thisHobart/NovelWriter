"""Send one non-streaming request using the selected text protocol."""
from __future__ import annotations

from openai import AsyncOpenAI, OpenAI
from openai.types.chat import ChatCompletion
from openai.types.completion_usage import CompletionUsage

from . import api_providers as api


class ProtocolError(ValueError):
    """A local error that can be shown without exposing the raw service response."""


def responses_tools(tools: list[dict] | None) -> list[dict] | None:
    if not tools:
        return None
    converted = []
    for item in tools:
        function = item.get("function", item)
        # Several tools take optional filters. Responses otherwise makes them required.
        converted.append({"type": "function", "name": function["name"],
                          "description": function.get("description", ""),
                          "parameters": function.get("parameters", {}),
                          "strict": function.get("strict", False)})
    return converted


def _input_content(content: str | list[dict]) -> str | list[dict]:
    if not isinstance(content, list):
        return content
    parts = []
    for part in content:
        if part["type"] == "text":
            parts.append({"type": "input_text", "text": part["text"]})
        elif part["type"] == "image_url":
            image = part["image_url"]
            parts.append({"type": "input_image", "image_url": image["url"],
                          "detail": image.get("detail", "auto")})
        else:
            raise ProtocolError("当前接口不支持此消息内容类型")
    return parts


def responses_input(messages: list[dict]) -> list[dict]:
    result = []
    for message in messages:
        role = message.get("role")
        if role == "tool":
            result.append({"type": "function_call_output", "call_id": message["tool_call_id"],
                           "output": message.get("content", "")})
            continue
        calls = message.get("tool_calls") or []
        if not calls or message.get("content"):
            result.append({"role": role, "content": _input_content(message.get("content", ""))})
        for call in calls:
            function = call["function"]
            result.append({"type": "function_call", "call_id": call["id"],
                           "name": function["name"], "arguments": function["arguments"]})
    return result


def responses_completion(response: object) -> ChatCompletion:
    """Keep the SDK message, tool and usage interfaces used by both workspaces."""
    status = getattr(response, "status", None)
    if status not in (None, "completed", "incomplete") or getattr(response, "error", None):
        raise ProtocolError("Responses API 未完成请求，请检查模型服务状态")
    output = getattr(response, "output", None)
    if not isinstance(output, list):
        raise ProtocolError("未收到 Responses API 格式的回复，请检查接口协议")
    texts: list[str] = []
    calls = []
    filtered = False
    incomplete = status == "incomplete"
    for item in output:
        item_type = getattr(item, "type", "")
        if getattr(item, "status", None) in ("incomplete", "in_progress"):
            incomplete = True
        if item_type == "message":
            for content in getattr(item, "content", None) or ():
                kind = getattr(content, "type", "")
                if kind == "refusal":
                    filtered = True
                elif kind == "output_text" and isinstance(text := getattr(content, "text", None), str):
                    texts.append(text)
        elif item_type == "function_call":
            call_id = getattr(item, "call_id", None)
            name = getattr(item, "name", None)
            arguments = getattr(item, "arguments", None)
            if not all(isinstance(v, str) and v.strip() for v in (call_id, name, arguments)):
                raise ProtocolError("模型返回了不完整的工具调用")
            calls.append({"type": "function", "id": call_id,
                          "function": {"name": name, "arguments": arguments}})
    details = getattr(response, "incomplete_details", None)
    if filtered or getattr(details, "reason", None) == "content_filter":
        reason = "content_filter"
    elif incomplete:
        reason = "length"
    else:
        reason = "tool_calls" if calls else "stop"
    usage = getattr(response, "usage", None)
    if usage is not None:
        # Compatible services may report only the total, or only the two components.
        fields = {"prompt_tokens": "input_tokens", "completion_tokens": "output_tokens",
                  "total_tokens": "total_tokens"}
        usage = CompletionUsage.model_construct(**{
            key: value for key, field in fields.items()
            if type(value := getattr(usage, field, None)) is int and value >= 0
        })
    message = {"role": "assistant", "content": "".join(texts) or None, "tool_calls": calls or None}
    return ChatCompletion(
        id=getattr(response, "id", None) or "", object="chat.completion",
        created=int(getattr(response, "created_at", None) or 0),
        model=getattr(response, "model", None) or "", usage=usage,
        choices=[{"index": 0, "message": message, "finish_reason": reason}],
    )


def _parameters(config: api.APIConfig, messages: list[dict] | str, *,
                tools: list[dict] | None = None, max_tokens: int | None = None,
                temperature: float | None = None, json_object: bool = False) -> dict:
    responses = config.protocol == api.PROTOCOL_RESPONSES
    params = {"model": config.model, "extra_body": api.request_options(config.provider)}
    if responses:
        params.update(input=messages if isinstance(messages, str) else responses_input(messages),
                      store=False)
    else:
        params["messages"] = [{"role": "user", "content": messages}] if isinstance(messages, str) else messages
    if tools:
        params["tools"] = responses_tools(tools) if responses else tools
    if max_tokens is not None:
        params["max_output_tokens" if responses else "max_tokens"] = max_tokens
    if temperature is not None:
        params["temperature"] = temperature
    if json_object:
        if responses:
            params["text"] = {"format": {"type": "json_object"}}
        else:
            params["response_format"] = {"type": "json_object"}
    return params


async def create_completion(client: AsyncOpenAI, config: api.APIConfig,
                            messages: list[dict], *, tools: list[dict] | None = None,
                            max_tokens: int | None = None, temperature: float | None = None) -> ChatCompletion:
    params = _parameters(config, messages, tools=tools, max_tokens=max_tokens, temperature=temperature)
    if config.protocol == api.PROTOCOL_RESPONSES:
        return responses_completion(await client.responses.create(**params))
    return await client.chat.completions.create(**params)


def create_completion_sync(client: OpenAI, config: api.APIConfig,
                           messages: list[dict] | str, *, max_tokens: int,
                           temperature: float | None = None, json_object: bool = False) -> ChatCompletion:
    params = _parameters(config, messages, max_tokens=max_tokens, temperature=temperature,
                         json_object=json_object)
    if config.protocol == api.PROTOCOL_RESPONSES:
        return responses_completion(client.responses.create(**params))
    return client.chat.completions.create(**params)
