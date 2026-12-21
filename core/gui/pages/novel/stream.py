"""每个小说任务各有一个缓冲区。工作线程只写入增量，Qt 主线程按节奏取走。"""
from __future__ import annotations

from threading import Lock

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot

from core.common.cancellation import CancelToken
from core.generation.streaming import EventSink, StreamEvent

REFRESH_MS = 50
TERMINAL_KINDS = ("stream_completed", "stream_failed", "stream_cancelled")

TOOL_LABELS = {
    "get_work_overview": "查看作品目录",
    "read_material": "查阅阶段材料",
    "read_chapter": "阅读章节正文",
    "read_chapter_plan": "查看章节规划",
    "search_work": "搜索相关内容",
    "read_passage": "读取原文片段",
}


def phase_label(event: StreamEvent) -> str:
    if event.kind in ("tool_started", "tool_progress"):
        return f"正在{TOOL_LABELS.get(event.tool, '查阅作品')}…"
    if event.kind == "tool_completed":
        return "查阅完成，继续思考…" if event.executed else "查阅未完成"
    return {
        "stream_started": "正在准备请求",
        "request_sent": "已发送，等待模型响应",
        "text_delta": "正在接收回复…",
        "tool_call_delta": "正在准备查阅…",
    }.get(event.kind, "")


def activity_label(event: StreamEvent) -> str:
    if event.search:
        counts = event.search
        text = f"已搜索 {counts.documents} 份材料，找到 {counts.paragraphs} 个匹配段落"
        if event.kind == "tool_progress":
            if not counts.documents:
                return f"正在搜索第 1 份材料…\n已找到 {counts.paragraphs} 个匹配段落"
            return f"正在搜索相关内容…\n{text}"
        if counts.returned != counts.paragraphs:
            text += f"，本页返回 {counts.returned} 段"
        return text
    if event.kind == "tool_completed" and event.executed:
        return "已" + TOOL_LABELS.get(event.tool, "查阅作品")
    return phase_label(event)


class StreamRelay(QObject):
    """首片及阶段切换主动唤醒，连续文字和搜索计数共用定时器。

    Qt 繁忙时同一任务最多排队一次唤醒。不会为每个分片排队信号，也不依赖
    下一个分片抵达才刷新。任务结束时由主线程同步收尾，迟到的唤醒不再生效。
    """

    _ready = Signal()

    def __init__(self, parent: QObject, token: CancelToken, update: EventSink,
                 *, interval_ms: int = REFRESH_MS) -> None:
        super().__init__(parent)
        self._token = token
        self._update = update
        self._lock = Lock()
        self._last = ""
        self._pending: list[StreamEvent] = []
        self._text: list[str] = []
        self._queued = self._closed = False
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self.flush)
        self._ready.connect(self.flush, Qt.QueuedConnection)

    def _merge_text(self) -> None:
        if self._text:
            self._pending.append(StreamEvent("text_delta", text="".join(self._text)))
            self._text.clear()

    def push(self, event: StreamEvent) -> None:
        """只在工作线程调用。工具参数分片只需通知一次状态变化。"""
        with self._lock:
            if self._closed or self._token.cancelled or self._last in TERMINAL_KINDS:
                return
            kind = event.kind
            changed = self._last != kind
            if kind == "text_delta":
                self._text.append(event.text)
            elif kind == "tool_call_delta" and not changed:
                return
            else:
                if kind in ("stream_failed", "stream_cancelled"):
                    self._text.clear()
                self._merge_text()
                if kind == "tool_progress" and not changed and self._pending:
                    self._pending[-1] = event
                else:
                    self._pending.append(event)
            self._last = kind
            if self._queued or not changed or kind == "tool_progress":
                return
            self._queued = True
        self._ready.emit()

    @Slot()
    def flush(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._merge_text()
            batch, self._pending = self._pending, []
            self._queued = False
            ticking = self._last in ("text_delta", "tool_started", "tool_progress")
        if ticking and not self._timer.isActive():
            self._timer.start()
        elif not ticking:
            self._timer.stop()
        if not self._token.cancelled:
            for event in batch:
                self._update(event)

    def close(self) -> None:
        self.flush()
        with self._lock:
            self._closed = True
        self._timer.stop()
        self.deleteLater()
