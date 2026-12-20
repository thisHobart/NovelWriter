"""Persistent desktop settings; environment variables remain a fallback.

Model-service addresses, keys, models and protocols live under ``providers``. A feature may keep
its own section next to them through read_section and write_section and checks it itself.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

from .api_providers import DEFAULT_PROTOCOL, APIConfig, _validate_url, checked_protocol

VARIABLES = {
    "hosted-llm": ("HOSTED_LLM_BASE_URL", "HOSTED_LLM_API_KEY", "HOSTED_LLM_MODEL"),
    "deepseek": (None, "DEEPSEEK_API_KEY", "DEEPSEEK_MODEL"),
    "qwen": ("DASHSCOPE_BASE_URL", "DASHSCOPE_API_KEY", "QWEN_MODEL"),
}
DEFAULT_URLS = {
    "hosted-llm": "http://127.0.0.1:8000/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
}
DEFAULT_MODELS = {"hosted-llm": "", "deepseek": "deepseek-flash", "qwen": "qwen-plus"}


def settings_file() -> Path:
    from .api_providers import environment_file
    return environment_file().with_name("llm_settings.json")


def _read() -> dict:
    try:
        content = settings_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"version": 1, "providers": {}}
    document = json.loads(content)
    if (not isinstance(document, dict) or document.get("version") != 1
            or not isinstance(document.get("providers"), dict)):
        raise ValueError("模型配置文件 llm_settings.json 格式不正确")
    for provider, values in document["providers"].items():
        if not isinstance(values, dict) or any(
            not isinstance(values.get(name), str) for name in ("base_url", "api_key", "model")
        ):
            raise ValueError("模型配置文件 llm_settings.json 字段格式不正确")
    return document


def provider_overrides(provider: str) -> dict[str, str]:
    values = _read()["providers"].get(provider, {})
    result = {variable: values[field] for variable, field in
              zip(VARIABLES[provider], ("base_url", "api_key", "model"))
              if variable and field in values}
    result["protocol"] = checked_protocol(values.get("protocol", DEFAULT_PROTOCOL))
    return result


def read_section(name: str) -> object:
    """Another section of the settings file, left to whoever owns it to check."""
    return _read().get(name)


def write_section(name: str, value: object) -> None:
    document = _read()
    document[name] = value
    _write(document)


def form_values(provider: str) -> dict[str, str]:
    from .api_providers import get_config
    variables = VARIABLES[provider]
    effective = dict(os.environ)
    effective.update(provider_overrides(provider))
    base_url = effective.get(variables[0], "").strip() if variables[0] else ""
    if provider == "hosted-llm" and not base_url and effective.get("HOSTED_LLM_URL"):
        try:
            base_url = get_config(provider, {"HOSTED_LLM_MODEL": "preview"}).base_url
        except ValueError:
            base_url = effective.get("HOSTED_LLM_URL", "")
    return {
        "base_url": base_url or DEFAULT_URLS[provider],
        "api_key": effective.get(variables[1], "").strip(),
        "model": effective.get(variables[2], "").strip() or DEFAULT_MODELS[provider],
        "protocol": effective["protocol"],
    }


def validate_provider(provider: str, base_url: str, api_key: str, model: str,
                      protocol: str = DEFAULT_PROTOCOL,
                      *, require_model: bool = True) -> APIConfig:
    """Validate the form itself, without reading or changing saved settings."""
    if provider not in VARIABLES:
        raise ValueError("请选择支持的服务商")
    values = {"base_url": base_url.strip(), "api_key": api_key.strip(), "model": model.strip()}
    if any(any(character in value for character in "\r\n\x00") for value in values.values()):
        raise ValueError("配置内容不能包含换行或空字符")
    values["base_url"] = _validate_url(values["base_url"], "接口地址")
    if provider == "deepseek" and values["base_url"] != DEFAULT_URLS[provider]:
        raise ValueError("DeepSeek 官方使用固定接口地址")
    if require_model and not values["model"]:
        raise ValueError("请填写模型名称")
    if provider != "hosted-llm" and not values["api_key"]:
        raise ValueError("请填写 API 密钥")
    return APIConfig(provider, values["base_url"], values["model"], values["api_key"] or "not-needed",
                     protocol)


def saved_values(provider: str, base_url: str, api_key: str, model: str,
                 protocol: str = DEFAULT_PROTOCOL) -> dict[str, str]:
    """The service fields as they are stored, after checking the form."""
    config = validate_provider(provider, base_url, api_key, model, protocol)
    return {"base_url": config.base_url, "api_key": api_key.strip(), "model": config.model,
            "protocol": config.protocol}


def save_provider(provider: str, base_url: str, api_key: str, model: str,
                  protocol: str = DEFAULT_PROTOCOL, *,
                  named: tuple[list[dict[str, str]], str | None] | None = None) -> None:
    """Commit the selected service and any named drafts in one file replacement."""
    values = saved_values(provider, base_url, api_key, model, protocol)
    document = _read()
    document["providers"][provider] = values
    if named is not None:
        _set_named_services(document, *named)
    _write(document)


NAMED_SERVICES = "named_services"
NAME_LIMIT = 40


def named_services() -> dict | None:
    """Third-party services the person named themselves, or None before the first save.

    ``{"active": name or None, "items": [{"name", "base_url", "api_key", "model", "protocol"}]}``. The
    active one is also what ``providers["hosted-llm"]`` holds, so every caller keeps using it.
    """
    section = read_section(NAMED_SERVICES)
    if section is None:
        return None
    items = section.get("items") if isinstance(section, dict) else None
    active = section.get("active") if isinstance(section, dict) else None
    fields = ("name", "base_url", "api_key", "model")
    if (not isinstance(items, list) or not (active is None or isinstance(active, str))
            or any(not isinstance(item, dict) or any(
                not isinstance(item.get(name), str) for name in fields) for item in items)):
        raise ValueError("模型配置文件 llm_settings.json 里的服务商列表格式不正确")
    return {"active": active, "items": [
        {**{name: item[name] for name in fields},
         "protocol": checked_protocol(item.get("protocol", DEFAULT_PROTOCOL))} for item in items
    ]}


def check_service_name(name: str, taken: list[str] | tuple[str, ...] = ()) -> str:
    name = name.strip()
    if not name:
        raise ValueError("请填写服务商名称")
    if any(character in name for character in "\r\n\x00"):
        raise ValueError("服务商名称不能包含换行或空字符")
    if len(name) > NAME_LIMIT:
        raise ValueError(f"服务商名称最多 {NAME_LIMIT} 个字")
    if name in taken:
        raise ValueError(f"已有名为「{name}」的服务商")
    return name


def checked_named_services(items: list[dict[str, str]], active: str | None) -> dict:
    """The list as it is stored, after checking every name and address; writes nothing."""
    stored: list[dict[str, str]] = []
    for item in items:
        name = check_service_name(item["name"], [entry["name"] for entry in stored])
        try:
            config = validate_provider("hosted-llm", item["base_url"], item["api_key"],
                                       item["model"], item.get("protocol", DEFAULT_PROTOCOL),
                                       require_model=False)
        except ValueError as exc:
            raise ValueError(f"「{name}」：{exc}") from None
        stored.append({"name": name, "base_url": config.base_url,
                       "api_key": item["api_key"].strip(), "model": config.model,
                       "protocol": config.protocol})
    names = [entry["name"] for entry in stored]
    return {"active": active if active in names else None, "items": stored}


def _set_named_services(document: dict, items: list[dict[str, str]], active: str | None) -> None:
    section = checked_named_services(items, active)
    document[NAMED_SERVICES] = section
    # Saving while an official provider is selected can also commit a named draft.
    for item in section["items"]:
        if item["name"] == section["active"] and item["model"]:
            document["providers"]["hosted-llm"] = {k: v for k, v in item.items() if k != "name"}
            break


def save_named_services(items: list[dict[str, str]], active: str | None) -> None:
    document = _read()
    _set_named_services(document, items, active)
    _write(document)


def _write(document: dict) -> None:
    path = settings_file()
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".llm_settings-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(document, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            failure = sys.exception()
            try:
                temporary.unlink(missing_ok=True)
            except OSError as cleanup_error:
                if failure is None:
                    raise
                failure.add_note(f"清理临时配置文件失败：{type(cleanup_error).__name__}: {cleanup_error}")
