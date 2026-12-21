"""一次写作或讨论的临时事件。事件不属于作品，也不携带工具参数和推理。"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

EventKind = Literal[
    "stream_started", "request_sent", "text_delta", "tool_call_delta",
    "tool_started", "tool_progress", "tool_completed",
    "stream_completed", "stream_failed", "stream_cancelled",
]


@dataclass(frozen=True, slots=True)
class SearchProgress:
    documents: int
    hits: int
    paragraphs: int
    returned: int


@dataclass(frozen=True, slots=True)
class StreamEvent:
    kind: EventKind
    text: str = ""
    tool: str = ""
    index: int = 0
    search: SearchProgress | None = None
    executed: bool = False


EventSink = Callable[[StreamEvent], None]


def ignore_event(_event: StreamEvent) -> None:
    pass


def clean_text(text: str, secrets: tuple[str, ...]) -> str:
    text = text.encode("utf-8", errors="replace").decode()
    for secret in secrets:
        if secret and secret != "not-needed":
            text = text.replace(secret, "[已隐藏]")
    return text


class TextPreview:
    """每个模型响应独立过滤显示副本。最终文字由完整响应校验后提供。"""

    def __init__(self, emit: EventSink, secrets: tuple[str, ...], *, discussion: bool,
                 hidden: bool = False) -> None:
        self._emit = emit
        self._secrets = tuple(s for s in secrets if s and s != "not-needed")
        self._check_prefix = discussion
        self._hidden = hidden or emit is ignore_event
        self._tail = ""

    def append(self, piece: str) -> None:
        if self._hidden:
            return
        text = self._tail + piece
        if self._check_prefix:
            # 只有可能成为申请的 JSON 需要等完整响应。普通 Markdown 围栏可逐步显示。
            start = text.lstrip()
            if start.startswith("```"):
                start = start[3:]
                if "json".startswith(start.lower()):
                    self._tail = text
                    return
                if start.lower().startswith("json"):
                    start = start[4:]
                start = start.lstrip()
            if not start or start in ("`", "``"):
                self._tail = text
                return
            if start.startswith("{"):
                self._hidden = True
                return
            self._check_prefix = False
        # 连接信息可能横跨多个分片。只暂存仍可能组成敏感值的末尾。
        text = clean_text(text, self._secrets)
        # 不把 Windows 的换行拆成两次插入，否则 QTextCursor 会多换一行。
        keep = 1 if text.endswith("\r") else 0
        for secret in self._secrets:
            for size in range(min(len(text), len(secret) - 1), keep, -1):
                if text.endswith(secret[:size]):
                    keep = size
                    break
        self._tail = text[len(text) - keep:]
        if len(text) > keep:
            self._emit(StreamEvent("text_delta", text=text[:len(text) - keep]))

    def finish(self) -> None:
        if self._tail and not self._hidden:
            self._emit(StreamEvent("text_delta", text=self._tail))
        self._tail = ""
