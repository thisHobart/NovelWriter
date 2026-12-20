"""查阅关闭时的文字申请协议。模型只能提出建议，不能授予工具权限。"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from threading import Lock
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.generation.discussion_context import DiscussionContext

ACCESS_RULES = (
    "查阅工具已关闭。资料足够时直接用自然语言回答，不输出 JSON。"
    "只有回答关键问题确实需要目录中尚未提供的作品原文时，先向作者申请本轮查阅。"
    "只纠正错字、提出创意、作者明确要求只看已有资料或目录中没有所需材料时，不申请。"
    "申请时只返回如下 JSON 对象，四项内容均用简短的非空中文字符串："
    '{"type":"request_work_access","answer":"仅凭已有资料可以给出的回答或判断局限",'
    '"missing":"尚不能确认的事实","materials":"建议查阅的具体材料或章节","reason":"为何需要核对这些原文"}。'
    "answer 供作者不允许查阅时直接使用，不含申请或追问。若有引用回填要求，在 answer 内保留占位行。"
    "不要编造缺失事实、声称已查阅或自行调用工具。"
)


@dataclass(eq=False)
class AccessRequest:
    answer: str
    missing: str
    materials: str
    reason: str
    _context: DiscussionContext | None = field(repr=False)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)

    @property
    def needs_style(self) -> bool:
        return any(key in self.materials for key in ("文笔风格", "文风", "prose_style"))

    @property
    def limited_answer(self) -> str:
        return f"{self.answer}\n\n尚不能确认：{self.missing}"

    def revoke_style(self) -> DiscussionContext:
        """等待其他材料授权时也可收回文风权限，不重读作品或扩大本轮权限。"""
        with self._lock:
            if self._context is None:
                raise ValueError("本轮查阅申请已处理")
            self._context = replace(self._context, snapshot=replace(self._context.snapshot, prose_style=None))
            return self._context

    def take_context(self) -> DiscussionContext:
        """一次决定只能消费一次原始上下文，不能换成另一个作品或修改后的快照。"""
        with self._lock:
            if self._context is None:
                raise ValueError("本轮查阅申请已处理")
            context, self._context = self._context, None
            return context


def parse_access_request(text: str, context: DiscussionContext, clean: Callable[[str], str]) -> AccessRequest | None:
    """仅识别整条回复中的保留对象，保留普通讨论里的 JSON 示例和自然语言。"""
    raw = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", raw, re.I | re.S)
    if fenced:
        raw = fenced[1]
    if not raw.startswith("{") or '"request_work_access"' not in raw:
        return None

    def unique(pairs: list[tuple]) -> dict:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError
        return result

    message = "查阅申请格式不完整，未启用工具。可在请求记录中核对原始回复。"
    try:
        data = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise ValueError(message) from None
    if data.pop("type", None) != "request_work_access":
        return None
    if set(data) != {"answer", "missing", "materials", "reason"} or not all(
        isinstance(value, str) and value.strip() for value in data.values()
    ):
        raise ValueError(message)
    # JSON 转义可能在解码后才产生无效字符，沿用回复的清理规则。
    return AccessRequest(_context=context, **{key: clean(value.strip()) for key, value in data.items()})
