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
SOURCE_LABELS = {**STAGES, "prose_style": "正文文笔风格"}
PARAMETERS = {
    "idea": "创作想法及要求",
    "novel_title": "作品标题",
    "genre": "题材",
    "story_length": "故事篇幅",
    "theme": "主题",
    "tone": "基调",
}

# 文笔目标独立于六个通用参数。正文生成直接使用，讨论按需查阅。
DEFAULT_PROSE_STYLE = """语言风格 · 措辞自然准确，多用具体动词，少堆形容词。
句式结构 · 长短句交替，紧张处收短，回忆时舒展。
描写方式 · 写视角人物此刻留意的声音、动作和物件。
情绪表达 · 让停顿、下意识的动作和选择透露情绪。
对话风格 · 保留各人的口吻，让关系和处境影响措辞。
叙述节奏 · 细写关键抉择，略写重复过程，给转折留足篇幅。
修辞偏好 · 比喻取自人物熟悉的事物，避免意象堆叠。
段落习惯 · 换人说话或动作重心转移时分段，避免逐句换行。
禁用表达 · 不套用“时间仿佛静止了”“命运的齿轮开始转动”。
AI 痕迹控制 · 不复述对白含义，不逐段点评，不在章末强行升华。"""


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
    chapter_id: str | None = None

    @property
    def label(self) -> str:
        label = SOURCE_LABELS[self.stage]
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
    chapter_id: str | None = None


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
class DiscussionAccess:
    """查阅申请的处理结果。允许后，仅系统消息和工具定义发生变化。"""

    decision: str
    system: str = ""
    tools: str = "[]"


@dataclass(frozen=True)
class DiscussionTrace:
    messages: tuple[Message, ...]
    provider: str
    model: str
    tools: str
    options: str
    rounds: tuple[DiscussionRound, ...]
    attempted: int
    access: DiscussionAccess | None = None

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
    prose_style: str = DEFAULT_PROSE_STYLE
    prose_style_enabled: bool = True
    # 章号是当前阅读位置。首次调整目录时为原有章节建立稳定身份。
    chapter_ids: dict[int, str] = field(default_factory=dict)
    deleted_chapter_ids: list[str] = field(default_factory=list)

    @property
    def active_prose_style(self) -> str:
        return self.prose_style if self.prose_style_enabled else ""

    def affected_by_edits(self, saved: Novel) -> list[str]:
        """只在保存时提示已有下游材料，不修改它们或创建状态记录。"""
        earlier_edit = self.parameters != saved.parameters
        affected = []
        for key in MATERIALS:
            if earlier_edit and self.texts[key].strip():
                affected.append(STAGES[key])
            earlier_edit |= self.texts[key] != saved.texts[key]
        if (earlier_edit or self.active_prose_style != saved.active_prose_style) and any(
            text.strip() for text in self.chapters.values()
        ):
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

    def record_discussion(self, trace: DiscussionTrace, *, complete: bool,
                          counted_rounds: int = 0) -> None:
        # 在等待作者决定前，首个请求的实测或缺失用量已经计入作品。
        for reply in trace.rounds[counted_rounds:]:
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
            recent = "Token 暂无完整用量"
        else:
            return "Token 暂无记录"
        total = f"{self.total_tokens:,}" if self.total_tokens or not self.missing_usage else "—"
        suffix = "（不含缺失）" if self.missing_usage else ""
        return f"{recent}  ·  作品累计 {total}{suffix}"
