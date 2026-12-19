"""小说的可编辑内容、实际发送的消息和模型用量，不依赖界面或服务连接。"""
from __future__ import annotations

from dataclasses import dataclass, field

from core.common.api_providers import DEFAULT_API_MODEL

STAGES = {
    "parameters": "作品参数",
    "world": "世界设定",
    "characters": "人物设计",
    "structure": "故事结构",
    "scenes": "场景规划",
    "chapters": "正文创作",
}
MATERIALS = ("world", "characters", "structure", "scenes")
PARAMETERS = {
    "idea": "创作想法及要求",
    "novel_title": "作品标题",
    "genre": "题材",
    "story_length": "故事篇幅",
    "theme": "主题",
    "tone": "基调",
}


def defaults() -> dict[str, str]:
    return dict(idea="", novel_title="", genre="不限", story_length="短篇小说",
                theme="", tone="自然流畅")


@dataclass(frozen=True)
class Message:
    role: str
    content: str

    def __post_init__(self) -> None:
        if self.role not in ("user", "assistant", "system") or not isinstance(self.content, str):
            raise ValueError("消息的角色或正文格式不正确")


@dataclass(frozen=True)
class DiscussionSource:
    stage: str
    chapter: int | None = None
    first_line: int | None = None
    last_line: int | None = None
    unsaved: bool = False

    @property
    def label(self) -> str:
        label = STAGES[self.stage]
        if self.chapter is not None:
            chapter = f"第 {self.chapter} 章"
            label = chapter + "正文" if self.stage == "chapters" else f"{label} · {chapter}"
        if self.first_line is not None:
            lines = str(self.first_line)
            if self.last_line != self.first_line:
                lines += f"–{self.last_line}"
            label += f" · 第 {lines} 行"
        return label + ("（未保存）" if self.unsaved else "")


@dataclass(frozen=True)
class DiscussionTurn:
    message_index: int
    stage: str
    chapter: int | None
    quote: str
    sources: tuple[DiscussionSource, ...] = ()
    quote_source: DiscussionSource | None = None


@dataclass
class Conversation:
    title: str = "新会话"
    messages: list[Message] = field(default_factory=list)
    draft: str = ""
    quote: str = ""
    turns: list[DiscussionTurn] = field(default_factory=list)
    quote_source: DiscussionSource | None = None


@dataclass(frozen=True)
class Usage:
    """服务没有返回的字段保持为空，不把估算值计入实测合计。"""

    prompt: int | None = None
    completion: int | None = None
    total: int | None = None

    @property
    def actual(self) -> int | None:
        if self.total is not None:
            return self.total
        if self.prompt is not None and self.completion is not None:
            return self.prompt + self.completion
        return None

    def label(self) -> str:
        def show(n: int | None) -> str:
            return f"{n:,}" if n is not None else "未提供"

        if self.prompt is None and self.completion is None:
            return "Token 未提供" if self.total is None else f"接口 Token 合计 {self.total:,}"
        return f"接口 Token  输入 {show(self.prompt)}  输出 {show(self.completion)}  合计 {show(self.actual)}"


@dataclass(frozen=True)
class RequestRecord:
    messages: tuple[Message, ...]
    provider: str
    model: str
    returned_model: str
    usage: Usage
    finish_reason: str
    estimated_total: int | None = None

    def usage_label(self) -> str:
        label = self.usage.label()
        if self.usage.actual is None and self.estimated_total is not None:
            label += f" · 估算 {self.estimated_total:,}"
        return label


@dataclass(frozen=True)
class ToolExchange:
    call_id: str
    name: str
    arguments: str
    result: str
    executed: bool


@dataclass(frozen=True)
class DiscussionRound:
    returned_model: str = ""
    finish_reason: str = ""
    usage: Usage = field(default_factory=Usage)
    estimated_total: int | None = None
    text: str = ""
    calls: tuple[ToolExchange, ...] = ()

    def usage_label(self) -> str:
        label = self.usage.label()
        if self.estimated_total is not None:
            label += f" · 估算 {self.estimated_total:,}"
        return label


@dataclass(frozen=True)
class DiscussionTrace:
    messages: tuple[Message, ...]
    provider: str
    model: str
    tools: str
    options: str
    rounds: tuple[DiscussionRound, ...]
    attempted: int

    def usage_label(self) -> str:
        actual = [r.usage.actual for r in self.rounds if r.usage.actual is not None]
        estimated = [r.estimated_total for r in self.rounds if r.estimated_total is not None]
        missing = self.attempted - len(actual)
        text = f"{self.attempted} 次请求"
        text += f" · 接口 Token 合计 {sum(actual):,}" if actual else " · 接口 Token 未提供"
        if missing:
            text += f" · {missing} 次缺实测总量"
        if estimated:
            text += f" · 其中 {len(estimated)} 次估算合计 {sum(estimated):,}"
        return text


@dataclass
class Novel:
    parameters: dict[str, str] = field(default_factory=defaults)
    provider: str = DEFAULT_API_MODEL
    texts: dict[str, str] = field(default_factory=lambda: dict.fromkeys(MATERIALS, ""))
    chapters: dict[int, str] = field(default_factory=dict)
    conversations: list[Conversation] = field(default_factory=lambda: [Conversation()])
    # 每个写作对象只保留最近请求，不另存稿件版本。
    requests: dict[str, RequestRecord] = field(default_factory=dict)
    last_request: str = ""
    total_tokens: int = 0
    missing_usage: int = 0
    last_discussion: DiscussionTrace | None = None

    def affected_by_edits(self, saved: Novel) -> list[str]:
        """只在保存时提示已有下游材料，不修改它们或创建状态记录。"""
        earlier_edit = self.parameters != saved.parameters
        affected = []
        for key in MATERIALS:
            if earlier_edit and self.texts[key].strip():
                affected.append(STAGES[key])
            earlier_edit |= self.texts[key] != saved.texts[key]
        if earlier_edit and any(text.strip() for text in self.chapters.values()):
            affected.append(STAGES["chapters"])
        elif self.chapters:
            last = max(self.chapters)
            if any(n < last and self.chapters.get(n) != saved.chapters.get(n)
                   for n in self.chapters.keys() | saved.chapters.keys()):
                affected.append("后续章节")
        return affected

    def record(self, key: str, request: RequestRecord) -> None:
        self.requests[key] = request
        self.last_request = key
        self._count_usage(request.usage)

    def _count_usage(self, usage: Usage) -> None:
        actual = usage.actual
        if actual is None:
            self.missing_usage += 1
        else:
            self.total_tokens += actual

    def record_discussion(self, trace: DiscussionTrace, *, complete: bool) -> None:
        for reply in trace.rounds:
            self._count_usage(reply.usage)
        self.missing_usage += trace.attempted - len(trace.rounds)
        if complete:
            self.last_discussion = trace
            self.last_request = "discussion"

    def usage_label(self, discussion: DiscussionTrace | None = None) -> str:
        if discussion is None and self.last_request == "discussion":
            discussion = self.last_discussion
        if discussion is not None:
            recent = discussion.usage_label()
        elif self.last_request:
            recent = self.requests[self.last_request].usage_label()
        elif self.missing_usage or self.total_tokens:
            recent = "Token 暂无完整请求记录"
        else:
            return "Token 暂无记录"
        total = f"{self.total_tokens:,}" if self.total_tokens or not self.missing_usage else "—"
        suffix = "（不含缺失）" if self.missing_usage else ""
        return f"{recent}  ·  作品累计 {total}{suffix}"
