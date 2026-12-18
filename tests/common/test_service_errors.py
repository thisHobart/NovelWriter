"""不依赖旧版小说生成器的服务、连接及配置保护测试。"""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import httpx
import pytest
from openai import APIConnectionError, APIStatusError, APITimeoutError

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
def test_connection_probe_exposes_original_sdk_or_program_error(monkeypatch, kind):
    failure = api_failure(kind)
    client_factory = MagicMock()
    client = client_factory.return_value.__enter__.return_value
    client.chat.completions.create.side_effect = failure
    monkeypatch.setattr(api_providers, "OpenAI", client_factory)
    config = api_providers.APIConfig("hosted-llm", "https://example.test/v1", "test-model", "test-key")

    with pytest.raises(type(failure)) as caught:
        api_probe.probe_connection(config)

    assert caught.value is failure
    assert client.chat.completions.create.call_count == 1
    assert client_factory.call_args.kwargs["max_retries"] == 0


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

    config = api_providers.APIConfig("hosted-llm", "https://example.test/v1", "test-model", "test-key")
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
