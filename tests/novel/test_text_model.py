"""用真实 SDK 和内存传输核对请求，禁止发起网络调用。"""
import asyncio
import json
from threading import Event, Thread

import httpx
import pytest
from openai import AsyncOpenAI

from core.common import api_providers as api
from core.common.cancellation import CancelToken, GenerationCancelled
from core.generation.novel import Message, Novel, Usage
from core.generation import text_model
from core.generation.text_model import complete
from core.generation.writing import build_messages

CONFIG = api.APIConfig("hosted-llm", "https://example.invalid/v1", "writer", "test-sensitive", "chat")
PROMPT = (Message("system", "系统"), Message("user", "写作"))


def mock_service(monkeypatch, handler):
    calls = []

    def factory(**kwargs):
        calls.append(kwargs)
        return AsyncOpenAI(http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                           **kwargs)

    monkeypatch.setattr(api, "AsyncOpenAI", factory)
    return calls


def answer(text="  模型结果\n", reason="stop", usage=None):
    return httpx.Response(200, json={
        "id": "sample", "created": 0, "model": "actual-writer", "object": "chat.completion",
        "choices": [{"index": 0, "finish_reason": reason,
                     "message": {"role": "assistant", "content": text}}],
        "usage": usage,
    })


@pytest.mark.parametrize("provider,flags", [
    ("hosted-llm", {}), ("qwen", {"enable_thinking": False}),
    ("deepseek", {"thinking": {"type": "disabled"}}),
])
def test_actual_request_is_the_preview_no_token_ceiling_or_automatic_retries(monkeypatch, provider, flags):
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return answer(usage={"prompt_tokens": 10, "completion_tokens": 7, "total_tokens": 17})

    factories = mock_service(monkeypatch, respond)
    book = Novel(provider=provider)
    book.parameters["idea"] = "退最后一张票"
    preview = build_messages(book, "world")
    config = api.APIConfig(provider, CONFIG.base_url, CONFIG.model, CONFIG.api_key, "chat")
    events = []
    reply = complete(config, preview, CancelToken(), progress=events.append)
    assert events == ["正在请求模型"]
    assert len(factories) == 1 and factories[0]["max_retries"] == 0
    assert requests == [{"model": "writer", "messages": [
        {"role": "system", "content": preview[0].content},
        {"role": "user", "content": preview[1].content},
    ], **flags}]
    assert reply.request.messages == preview and reply.text == "  模型结果\n"
    assert reply.request.usage == Usage(10, 7, 17) and not reply.notice
    assert reply.request.returned_model == "actual-writer" and reply.request.model == "writer"
    book.record("world", reply.request)
    assert "输入 10" in book.usage_label() and "作品累计 17" in book.usage_label()
    assert CONFIG.api_key not in repr(book) and CONFIG.base_url not in repr(book)


def test_responses_protocol_uses_input_store_false_and_normalizes_reply(monkeypatch):
    requests = []

    def respond(request):
        assert request.url.path == "/v1/responses"
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "resp-1", "object": "response", "created_at": 1, "status": "completed",
            "model": "actual-responses", "output": [{
                "type": "message", "id": "msg-1", "role": "assistant",
                "content": [{"type": "output_text", "text": "模型结果", "annotations": []}],
            }], "usage": {"input_tokens": 10, "output_tokens": 7, "total_tokens": 17},
        })

    mock_service(monkeypatch, respond)
    config = api.APIConfig(CONFIG.provider, CONFIG.base_url, CONFIG.model, CONFIG.api_key)
    events = []
    reply = complete(config, PROMPT, CancelToken(), progress=events.append)
    assert events == ["正在请求模型"]
    assert requests == [{"model": "writer", "input": [
        {"role": "system", "content": "系统"}, {"role": "user", "content": "写作"},
    ], "store": False}]
    assert reply.text == "模型结果" and reply.request.usage == Usage(10, 7, 17)
    assert reply.request.returned_model == "actual-responses"


@pytest.mark.parametrize("status,part,details,notice", [
    ("incomplete", {"type": "output_text", "text": "半章"}, "max_output_tokens", "不完整"),
    ("incomplete", {"type": "output_text", "text": "部分"}, "content_filter", "过滤"),
    ("completed", {"type": "refusal", "refusal": "不能完成"}, None, "过滤"),
    ("completed", {"type": "output_text", "text": ""}, None, "未返回文字"),
])
def test_responses_incomplete_or_refused_text_is_not_reported_as_success(monkeypatch, status, part, details, notice):
    config = api.APIConfig(CONFIG.provider, CONFIG.base_url, CONFIG.model, CONFIG.api_key)
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={
            "object": "response", "status": status, "id": "r", "model": "writer",
            "output": [{"type": "message", "role": "assistant", "content": [part]}],
            "incomplete_details": {"reason": details} if details else None,
            "usage": {"total_tokens": 7},
        })

    mock_service(monkeypatch, respond)
    result = complete(config, PROMPT, CancelToken())
    assert len(requests) == 1 and notice in result.notice
    assert result.text == part.get("text", "") and result.request.usage.actual == 7


@pytest.mark.parametrize("status", [200, 404])
def test_failed_responses_call_never_retries_with_chat_or_exposes_raw_error(monkeypatch, status):
    config = api.APIConfig(CONFIG.provider, CONFIG.base_url, CONFIG.model, CONFIG.api_key)
    paths = []

    def respond(request):
        paths.append(request.url.path)
        return httpx.Response(status, json={
            "object": "response", "status": "failed", "output": [],
            "error": {"code": "server_error", "message": CONFIG.api_key},
        })

    mock_service(monkeypatch, respond)
    with pytest.raises(ValueError) as error:
        complete(config, PROMPT, CancelToken())
    assert paths == ["/v1/responses"]
    assert CONFIG.api_key not in str(error.value)
    assert ("未完成" if status == 200 else "404") in str(error.value)


def test_responses_protocol_normalizes_function_call_and_function_output(monkeypatch):
    responses = [
        {"id": "resp-1", "object": "response", "created_at": 1, "status": "completed",
         "model": "writer", "output": [{"type": "function_call", "id": "fc-1",
         "call_id": "call-1", "name": "lookup", "arguments": "{}"}]},
        {"id": "resp-2", "object": "response", "created_at": 1, "status": "completed",
         "model": "writer", "output": [{"type": "message", "id": "msg-2", "role": "assistant",
         "content": [{"type": "output_text", "text": "查到了", "annotations": []}]}]},
    ]
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=responses[len(requests) - 1])

    mock_service(monkeypatch, respond)
    config = api.APIConfig(CONFIG.provider, CONFIG.base_url, CONFIG.model, CONFIG.api_key, "responses")
    tools = [{"type": "function", "function": {"name": "lookup", "description": "查找",
              "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}]
    first = asyncio.run(text_model.request_chat(config, [{"role": "user", "content": "查找"}],
                                                CancelToken(), tools))
    call = first.choices[0].message.tool_calls[0]
    second = asyncio.run(text_model.request_chat(config, [
        {"role": "user", "content": "查找"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": call.id, "type": "function",
         "function": {"name": call.function.name, "arguments": call.function.arguments}}]},
        {"role": "tool", "tool_call_id": call.id, "content": "结果"},
    ], CancelToken(), tools))
    assert call.function.name == "lookup" and call.function.arguments == "{}"
    assert second.choices[0].message.content == "查到了"
    assert requests[1]["input"][-1] == {"type": "function_call_output", "call_id": call.id, "output": "结果"}


@pytest.mark.parametrize("usage,expected", [
    (None, Usage()),
    ({"prompt_tokens": 5}, Usage(5, None, None)),
    ({"total_tokens": 13}, Usage(None, None, 13)),
    ({"prompt_tokens": 1, "completion_tokens": 0}, Usage(1, 0, None)),
    ({"prompt_tokens": -1}, Usage()),
])
def test_missing_usage_never_blocks_text_or_counts_as_zero(monkeypatch, usage, expected):
    mock_service(monkeypatch, lambda _: answer(usage=usage))
    reply = complete(CONFIG, PROMPT, CancelToken())
    assert reply.text.strip() == "模型结果" and reply.request.usage == expected
    book = Novel()
    book.record("world", reply.request)
    if expected.actual is None:
        assert "未提供" in book.usage_label() and "累计 0" not in book.usage_label()
        assert book.missing_usage == 1
        assert "估算" in book.usage_label() and book.total_tokens == 0
    else:
        assert book.total_tokens == expected.actual
        assert "估算" not in book.usage_label()


@pytest.mark.parametrize("text,reason,note", [
    ("", "stop", "未返回文字"), (None, "content_filter", "过滤"),
    ("一半", "length", "不完整"),
])
def test_empty_or_incomplete_response_is_not_retried(monkeypatch, text, reason, note):
    calls = []
    mock_service(monkeypatch, lambda request: calls.append(request) or answer(text, reason, {"total_tokens": 17}))
    result = complete(CONFIG, PROMPT, CancelToken())
    assert len(calls) == 1 and note in result.notice
    assert result.request.usage.actual == 17 and result.text == (text or "")


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 429, 500])
def test_error_never_retries_or_exposes_key(monkeypatch, status):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(status, json={"error": {"message": CONFIG.api_key}})

    mock_service(monkeypatch, respond)
    with pytest.raises(ValueError, match=str(status)) as exc:
        complete(CONFIG, PROMPT, CancelToken())
    assert CONFIG.api_key not in str(exc.value)
    assert len(calls) == 1


def test_unexpected_model_response_fields_do_not_damage_a_saved_work(monkeypatch, tmp_path):
    from core.generation.novel_store import ProjectFile

    def respond(_):
        data = answer("正文").json()
        data["model"] = {"details": "格式错误"}
        data["choices"][0]["finish_reason"] = ["stop"]
        return httpx.Response(200, json=data)

    mock_service(monkeypatch, respond)
    reply = complete(CONFIG, PROMPT, CancelToken())
    assert reply.text == "正文" and not reply.request.returned_model and not reply.request.finish_reason
    book = Novel()
    book.record("world", reply.request)
    ProjectFile.new(tmp_path).save(book)
    assert ProjectFile.open(tmp_path)[1] == book


def test_sdk_parse_error_never_exposes_raw_response(monkeypatch):
    async def broken(*args):
        raise ValueError(f"malformed response containing {CONFIG.api_key}")

    monkeypatch.setattr("core.generation.text_model._send", broken)
    with pytest.raises(ValueError, match="格式异常") as info:
        complete(CONFIG, PROMPT, CancelToken())
    assert CONFIG.api_key not in str(info.value)


@pytest.mark.parametrize("protocol", ["responses", "chat"])
def test_cancel_before_network_and_during_wait(monkeypatch, protocol):
    config = api.APIConfig(CONFIG.provider, CONFIG.base_url, CONFIG.model, CONFIG.api_key, protocol)
    entered, cancelled = Event(), Event()

    async def slow(request):
        entered.set()
        try:
            await asyncio.sleep(15)
        finally:
            cancelled.set()

    factories = mock_service(monkeypatch, slow)
    token = CancelToken()
    token.cancel()
    events = []
    with pytest.raises(GenerationCancelled):
        complete(config, PROMPT, token, progress=events.append)
    assert factories == [] and not events
    token.reset()
    worker = Thread(target=lambda: (entered.wait(3), token.cancel()))
    worker.start()
    with pytest.raises(GenerationCancelled):
        complete(config, PROMPT, token)
    worker.join(3)
    assert entered.is_set() and cancelled.is_set() and len(factories) == 1
