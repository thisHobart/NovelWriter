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
from core.generation.text_model import complete
from core.generation.writing import build_messages

CONFIG = api.APIConfig("hosted-llm", "https://example.invalid/v1", "writer", "test-sensitive")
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
    config = api.APIConfig(provider, CONFIG.base_url, CONFIG.model, CONFIG.api_key)
    reply = complete(config, preview, CancelToken())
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


def test_cancel_before_network_and_during_wait(monkeypatch):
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
    with pytest.raises(GenerationCancelled):
        complete(CONFIG, PROMPT, token)
    assert factories == []
    token.reset()
    worker = Thread(target=lambda: (entered.wait(3), token.cancel()))
    worker.start()
    with pytest.raises(GenerationCancelled):
        complete(CONFIG, PROMPT, token)
    worker.join(3)
    assert entered.is_set() and cancelled.is_set() and len(factories) == 1
