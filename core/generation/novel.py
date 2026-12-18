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


@dataclass
class Conversation:
    title: str = "新会话"
    messages: list[Message] = field(default_factory=list)
    draft: str = ""
    quote: str = ""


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
            return "Token " + show(self.total)
        return f"Token  输入 {show(self.prompt)}  输出 {show(self.completion)}  合计 {show(self.actual)}"


@dataclass(frozen=True)
class RequestRecord:
    messages: tuple[Message, ...]
    provider: str
    model: str
    returned_model: str
    usage: Usage
    finish_reason: str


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

    def record(self, key: str, request: RequestRecord) -> None:
        self.requests[key] = request
        self.last_request = key
        actual = request.usage.actual
        if actual is None:
            self.missing_usage += 1
        else:
            self.total_tokens += actual

    def usage_label(self) -> str:
        if not self.last_request:
            return "Token 暂无记录"
        recent = self.requests[self.last_request].usage.label()
        total = f"{self.total_tokens:,}" if self.total_tokens or not self.missing_usage else "—"
        suffix = "（不含缺失）" if self.missing_usage else ""
        return f"{recent}  ·  作品累计 {total}{suffix}"
