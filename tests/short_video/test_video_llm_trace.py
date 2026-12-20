"""Full console diagnostics stay opt-in, redact credentials and preserve requests."""

import json

import httpx
import pytest
from openai import AsyncOpenAI

from core.common import api_providers
from core.short_video.v2 import llm, llm_trace


def test_trace_is_silent_by_default(monkeypatch, capsys):
    monkeypatch.delenv("NOVELWRITER_LLM_TRACE", raising=False)
    calls = []
    sender = llm.ScriptLLM("offline", transport=lambda prompt: calls.append(prompt) or "回复",
                           trace_context=lambda: pytest.fail("disabled trace evaluated context"))
    assert sender("请求正文") == "回复"
    assert calls == ["请求正文"]
    captured = capsys.readouterr()
    assert captured.err == captured.out == ""


def test_trace_redacts_active_keys_fields_and_endpoint_credentials(monkeypatch, capsys, caplog):
    monkeypatch.setenv("NOVELWRITER_LLM_TRACE", "1")
    monkeypatch.setattr(llm_trace, "_secrets", set())
    llm_trace.trace_event("TEST", {"api_key": "metadata-key"}, {
        "nested": [{"Authorization": "Bearer header-key", "api-key": "field-key"}],
        "text": "known-secret",
    }, secrets=("known-secret",))
    llm_trace.trace_event("FOLLOWUP", {}, "known-secret remains redacted")
    captured = capsys.readouterr().err
    assert "[REDACTED]" in captured
    assert all(key not in captured for key in ["metadata-key", "header-key", "field-key", "known-secret"])
    assert "LLM_TRACE" not in caplog.text
    assert llm_trace.endpoint_label("https://user:password@example.test:444/v1?api_key=secret#fragment") == "https://example.test:444/v1"


@pytest.mark.parametrize("failure", [OSError("console unavailable"), ValueError("closed console"), UnicodeError("bad encoding")])
def test_console_failure_does_not_fail_or_repeat_request(monkeypatch, failure):
    class BrokenConsole:
        def write(self, _):
            raise failure

    monkeypatch.setenv("NOVELWRITER_LLM_TRACE", "1")
    monkeypatch.setattr(llm_trace.sys, "stderr", BrokenConsole())
    calls = []
    sender = llm.ScriptLLM("offline", transport=lambda prompt: calls.append(prompt) or "回复")
    assert sender("请求") == "回复" and calls == ["请求"]


def test_real_sdk_trace_shows_usage_truncation_and_masks_actual_api_key(monkeypatch, capsys):
    monkeypatch.setenv("NOVELWRITER_LLM_TRACE", "1")
    key = "test-active-api-key"
    monkeypatch.setattr(api_providers, "get_config", lambda _: api_providers.APIConfig(
        "offline", "https://example.test/v1", "trace-model", key, "chat"))
    monkeypatch.setattr(api_providers, "request_options", lambda _: {})
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        assert request.headers["authorization"] == "Bearer " + key
        return httpx.Response(200, json={
            "id": "mock", "object": "chat.completion", "created": 1, "model": "trace-model",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "partial " + key}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        })

    def client(**kwargs):
        return AsyncOpenAI(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    monkeypatch.setattr(api_providers, "AsyncOpenAI", client)
    assert llm.ScriptLLM("offline")("exact prompt " + key) == "partial " + key
    captured = capsys.readouterr().err
    assert key not in captured and "[REDACTED]" in captured
    assert '"finish_reason": "length"' in captured and '"total_tokens": 15' in captured
    assert calls[0]["messages"] == [{"role": "user", "content": "exact prompt " + key}]
    # A conversation goes out as its own messages, rules and earlier turns included.
    conversation = [
        {"role": "system", "content": "## 通用要求\n- 只回答问题。"},
        {"role": "user", "content": "上一问"},
        {"role": "assistant", "content": "上一答"},
        {"role": "user", "content": "这一问"},
    ]
    llm.ScriptLLM("offline")(conversation)
    assert calls[1]["messages"] == conversation
    assert '"message_roles": [' in capsys.readouterr().err
    for bad in ([], [{"role": "tool", "content": "x"}], [{"role": "user", "content": None}]):
        with pytest.raises(llm.WorkspaceError, match="消息格式无效"):
            llm.ScriptLLM("offline")(bad)
    assert len(calls) == 2


def test_responses_tools_and_usage_work_with_tracing_and_evaluation(monkeypatch, capsys):
    from tools.shot_chat_eval.capture import Capture

    config = api_providers.APIConfig("hosted-llm", "https://example.test/v1", "vision", "local-key")
    monkeypatch.setenv("NOVELWRITER_LLM_TRACE", "1")
    monkeypatch.setattr(api_providers, "get_config", lambda _: config)
    requests = []
    call = {"type": "function_call", "call_id": "search-1", "name": "list_project_images",
            "arguments": '{"count_only":true}'}

    def handler(request):
        assert request.url.path == "/v1/responses"
        requests.append(json.loads(request.content))
        output = [dict(call, id="fc-1")] if len(requests) == 1 else [{
            "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "有两张。"}],
        }]
        return httpx.Response(200, json={
            "id": "resp", "object": "response", "model": "vision", "status": "completed",
            "output": output, "usage": {"input_tokens": 7, "output_tokens": 5, "total_tokens": 12},
        })

    monkeypatch.setattr(api_providers, "AsyncOpenAI", lambda **options: AsyncOpenAI(
        **options, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))))
    sender = llm.ScriptLLM("hosted-llm", network_retries=0)
    tools = [{"type": "function", "function": {"name": "list_project_images",
              "parameters": {"type": "object", "properties": {"count_only": {"type": "boolean"}}}}}]
    messages = [{"role": "user", "content": "有几张图片？"}]
    capture = Capture(5, config.api_key, direct=False)
    with capture.installed():
        first = sender.with_tools(messages, tools)
        assert first["tool_calls"] == [{"id": "search-1", "type": "function", "function": {
            "name": call["name"], "arguments": call["arguments"],
        }}]
        result = {"role": "tool", "tool_call_id": "search-1", "content": '{"total":2}'}
        second = sender.with_tools([*messages, first, result], tools)
    assert second == {"role": "assistant", "content": "有两张。"}
    assert len(requests) == len(capture.requests) == 2 and capture.tools[0]["sent_to_model"]
    assert capture.requests[0]["response"]["usage"]["total_tokens"] == 12
    assert requests[1]["input"] == [*messages, call, {
        "type": "function_call_output", "call_id": "search-1", "output": result["content"],
    }]
    assert '"total_tokens": 12' in capsys.readouterr().err


def test_transport_error_is_traced_without_retry_for_local_failure(monkeypatch, capsys):
    monkeypatch.setenv("NOVELWRITER_LLM_TRACE", "1")
    calls = []

    def send(prompt):
        calls.append(prompt)
        raise ValueError("invalid provider response")

    with pytest.raises(ValueError, match="invalid provider response"):
        llm.ScriptLLM("offline", transport=send)("原始请求")
    captured = capsys.readouterr().err
    assert "LLM_TRACE REQUEST" in captured and "LLM_TRACE API_ERROR" in captured
    assert "invalid provider response" in captured and calls == ["原始请求"]
