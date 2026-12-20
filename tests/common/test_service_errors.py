"""不依赖旧版小说生成器的服务、连接及配置保护测试。"""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import httpx
import pytest
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI

from core.common import api_probe, api_providers, api_settings


def api_failure(kind):
    request = httpx.Request("POST", "https://example.test/v1/chat/completions")
    if kind == "connection":
        return APIConnectionError(request=request)
    if kind == "timeout":
        return APITimeoutError(request=request)
    if isinstance(kind, int):
        response = httpx.Response(kind, request=request)
        return APIStatusError("service failure", response=response, body=None)
    return kind("internal defect")


@pytest.mark.parametrize("kind", [AttributeError, "timeout", 401])
@pytest.mark.parametrize("protocol", ["responses", "chat"])
def test_connection_probe_exposes_original_sdk_or_program_error(monkeypatch, kind, protocol):
    failure = api_failure(kind)
    client_factory = MagicMock()
    client = client_factory.return_value.__enter__.return_value
    endpoint = client.responses if protocol == "responses" else client.chat.completions
    endpoint.create.side_effect = failure
    monkeypatch.setattr(api_providers, "OpenAI", client_factory)
    config = api_providers.APIConfig("hosted-llm", "https://example.test/v1", "test-model", "test-key", protocol)

    with pytest.raises(type(failure)) as caught:
        api_probe.probe_connection(config)

    assert caught.value is failure
    assert client.chat.completions.create.call_count + client.responses.create.call_count == 1
    assert client_factory.call_args.kwargs["max_retries"] == 0


@pytest.mark.parametrize("protocol", ["responses", "chat"])
def test_probe_endpoint_body_and_usage_follow_the_form(monkeypatch, protocol):
    sent = []

    def respond(request):
        sent.append((request.url.path, json.loads(request.content)))
        if protocol == "responses":
            return httpx.Response(200, json={
                "id": "resp-1", "model": "actual", "object": "response", "status": "completed",
                "output": [{"type": "message", "role": "assistant",
                            "content": [{"type": "output_text", "text": "OK"}]}],
                "usage": {"input_tokens": 5, "output_tokens": 1},
            })
        return httpx.Response(200, json={
            "id": "chat-1", "model": "actual", "object": "chat.completion",
            "choices": [{"message": {"role": "assistant", "content": "OK"}}],
            "usage": {"total_tokens": 6},
        })

    monkeypatch.setattr(api_providers, "OpenAI", lambda **options: OpenAI(
        http_client=httpx.Client(transport=httpx.MockTransport(respond)), **options))
    config = api_providers.APIConfig("hosted-llm", "https://example.test/v1", "writer", "key", protocol)
    probe = api_probe.probe_connection(config)
    assert probe.returned_model == "actual" and probe.total_tokens == 6
    if protocol == "responses":
        assert sent == [("/v1/responses", {"model": "writer", "input": "Reply OK",
                                           "max_output_tokens": 16, "store": False})]
    else:
        assert sent == [("/v1/chat/completions", {"model": "writer", "max_tokens": 2,
                                                 "messages": [{"role": "user", "content": "Reply OK"}]})]


def test_configuration_distinguishes_missing_corrupt_and_unreadable_files(tmp_path, monkeypatch):
    path = tmp_path / "llm_settings.json"
    monkeypatch.setattr(api_settings, "settings_file", lambda: path)
    assert api_settings._read() == {"version": 1, "providers": {}}
    path.write_text("invalid JSON", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        api_settings._read()
    failure = PermissionError("configuration access denied")
    monkeypatch.setattr(Path, "read_text", Mock(side_effect=failure))
    with pytest.raises(PermissionError) as caught:
        api_settings._read()
    assert caught.value is failure


def test_atomic_configuration_save_preserves_the_primary_error_even_if_cleanup_fails(tmp_path, monkeypatch):
    path = tmp_path / "llm_settings.json"
    path.write_text('{"version": 1, "providers": {}}', encoding="utf-8")
    monkeypatch.setattr(api_settings, "settings_file", lambda: path)
    failure = PermissionError("replace denied")
    monkeypatch.setattr(api_settings.os, "replace", Mock(side_effect=failure))
    monkeypatch.setattr(Path, "unlink", Mock(side_effect=PermissionError("cleanup denied")))

    with pytest.raises(PermissionError) as caught:
        api_settings.save_provider("hosted-llm", "https://example.test/v1", "", "test-model")

    assert caught.value is failure
    assert "cleanup denied" in failure.__notes__[0]
    assert json.loads(path.read_text(encoding="utf-8")) == {"version": 1, "providers": {}}


def test_short_video_sdk_request_has_no_application_deadline(monkeypatch):
    import asyncio

    from core.short_video.v2.llm import ScriptLLM

    config = api_providers.APIConfig("hosted-llm", "https://example.test/v1", "test-model", "test-key", "chat")
    client_factory = MagicMock()
    client = client_factory.return_value.__aenter__.return_value
    client.chat.completions.create = AsyncMock(return_value=SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="generated"))],
    ))
    monkeypatch.setattr(api_providers, "get_config", lambda provider: config)
    monkeypatch.setattr(api_providers, "AsyncOpenAI", client_factory)
    monkeypatch.setattr(asyncio, "wait_for", Mock(side_effect=AssertionError("unexpected application deadline")))
    record = Mock()

    assert ScriptLLM("hosted-llm", record=record)("prompt") == "generated"

    assert "timeout" not in client_factory.call_args.kwargs
    assert client_factory.call_args.kwargs["max_retries"] == 0
    record.assert_called_once_with("prompt", "generated", None)
