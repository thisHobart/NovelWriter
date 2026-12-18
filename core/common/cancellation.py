"""后台任务的协作式停止令牌。

界面发出停止请求，工作线程在安全点检查令牌。调用方负责处理已经返回的内容。
停止本地等待不代表远端已经停止。
"""

from __future__ import annotations

import threading
from typing import Optional


class GenerationCancelled(RuntimeError):
    """Raised at a safe point when the user asked to stop generation."""


class CancelToken:
    """A cancel flag that can be shared between the UI and a worker thread."""

    def __init__(self, event: Optional[threading.Event] = None):
        self._event = event or threading.Event()

    @property
    def event(self) -> threading.Event:
        return self._event

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def cancel(self) -> None:
        self._event.set()

    def reset(self) -> None:
        self._event.clear()

    def raise_if_cancelled(self, message: str = "生成已被用户取消") -> None:
        if self.cancelled:
            raise GenerationCancelled(message)


def raise_if_cancelled(token: Optional["CancelToken"], message: str = "生成已被用户取消") -> None:
    """Convenience for the common `token may be None` case."""
    if token is not None:
        token.raise_if_cancelled(message)
