# -*- coding: utf-8 -*-
"""Generation errors that are safe to show verbatim in the UI."""
from __future__ import annotations

from openai import APIStatusError


DEEPSEEK_BALANCE_REASON = "deepseek_insufficient_balance"
DEEPSEEK_BALANCE_TITLE = "DeepSeek 账户余额不足"
DEEPSEEK_BALANCE_DETAIL = "请在 DeepSeek 平台恢复账户余额，再从原生成入口重试。"


def is_deepseek_balance_error(error: BaseException) -> bool:
    return (isinstance(error, APIStatusError) and error.status_code == 402
            and error.request.url.host == "api.deepseek.com")


def is_saved_balance_error(message: str) -> bool:
    """Recognize the SDK message saved by earlier versions."""
    return message.startswith("Error code: 402 - ") and "Insufficient Balance" in message


class GenerationPipelineError(RuntimeError):
    """A generation step cannot continue and the message is user-facing."""


def fail(title: str, message: str) -> None:
    """Stop the current stage with the exact message shown by the task runner."""
    prefix = f"{title}：" if title else ""
    raise GenerationPipelineError(f"{prefix}{message}")
