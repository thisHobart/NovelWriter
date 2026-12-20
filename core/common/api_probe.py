"""One small, non-retrying request against an explicit configuration snapshot."""
from __future__ import annotations

from dataclasses import dataclass
from time import monotonic

from . import api_providers as api
from .api_protocol import create_completion_sync

PROBE_MAX_TOKENS = 2
RESPONSES_PROBE_MAX_TOKENS = 16
PROBE_TIMEOUT = 15.0


@dataclass(frozen=True)
class ProbeResult:
    returned_model: str
    elapsed: float
    total_tokens: int | None


def probe_connection(config: api.APIConfig) -> ProbeResult:
    started = monotonic()
    limit = RESPONSES_PROBE_MAX_TOKENS if config.protocol == api.PROTOCOL_RESPONSES else PROBE_MAX_TOKENS
    # No saved/environment configuration lookup and no automatic retries.
    with api.OpenAI(api_key=config.api_key, base_url=config.base_url,
                    timeout=PROBE_TIMEOUT, max_retries=0) as client:
        response = create_completion_sync(client, config, "Reply OK", max_tokens=limit)
    choices = getattr(response, "choices", None)
    content = getattr(getattr(choices[0], "message", None), "content", None) if choices else None
    if not isinstance(content, str) or not content.strip():
        raise ValueError(f"接口已响应但未返回文本，请检查协议和模型是否支持普通文本调用（测试输出上限为 {limit} tokens）。")
    usage = getattr(response, "usage", None)
    total = getattr(usage, "total_tokens", None)
    if total is None:
        prompt = getattr(usage, "prompt_tokens", None)
        output = getattr(usage, "completion_tokens", None)
        if type(prompt) is int and type(output) is int:
            total = prompt + output
    return ProbeResult(getattr(response, "model", "") or config.model,
                       monotonic() - started, total if isinstance(total, int) else None)
