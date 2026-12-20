"""Render a verified historical selection locally in the quote experiment."""

import re
from dataclasses import dataclass, replace

from core.generation.discussion import DiscussionResult
from core.generation.discussion_context import DiscussionContext, _history
from core.generation.novel import STAGES, Conversation, DiscussionSource, Message

QUOTE_PLACEHOLDER = "[[HISTORICAL_QUOTE]]"
_PLACEHOLDER_LINE = re.compile(rf"(?m)^{re.escape(QUOTE_PLACEHOLDER)}(?=\r?$)")
_PREVIOUS_SELECTION = re.compile(
    r"(?:上(?:一)?轮|上次|刚才|此前|之前)(?:的|我)?(?:选|引用|圈|标出|那[句段])"
)
_VERBATIM = re.compile(
    r"(?:原话|原文)(?:究竟|到底)?(?:是什么|怎么说|怎么写|是啥)"
    r"|(?:逐字|一字不(?:差|漏)|原样|照原文)(?:地)?(?:复述|引用|贴|抄|写|复制|列|给|还原|展示)"
    r"|(?:复述|贴出|抄录|列出|给出|引用|展示|告诉我).{0,16}(?:原话|原文)"
    r"|(?:原文|原话).{0,6}(?:贴出来|列出来|给我|复述一遍)|照录"
)
_EXCLUDE = re.compile(
    r"(?:不要|不用|无需|不必|别|禁止|避免|请勿).{0,8}(?:原话|原文|逐字|引用|复述|贴|抄|照录)"
    r"|只(?:要|需|给|说|看|分析|列出)(?:我)?(?:行号|位置|出处|语气|意思|大意)"
)


@dataclass(frozen=True)
class HistoricalQuote:
    text: str
    source: DiscussionSource


def anchor_quote(ctx: DiscussionContext, session: Conversation) -> tuple[DiscussionContext, HistoricalQuote | None]:
    """Enable backfill only for the previous user's structured, visible selection."""
    if (ctx.quote or ctx.quote_source or _EXCLUDE.search(ctx.question)
            or not _PREVIOUS_SELECTION.search(ctx.question)
            or not _VERBATIM.search(ctx.question)):
        return ctx, None
    latest = next((i for i in range(len(session.messages) - 1, -1, -1)
                   if session.messages[i].role == "user"), None)
    if latest is None:
        return ctx, None
    turns = [turn for turn in session.turns if turn.message_index == latest]
    if len(turns) != 1:
        return ctx, None
    turn = turns[0]
    source = turn.quote_source
    if (source is None or source.stage not in STAGES
            or type(source.first_line) is not int or type(source.last_line) is not int
            or not 1 <= source.first_line <= source.last_line
            or (source.stage == "chapters" and (type(source.chapter) is not int or source.chapter < 1))):
        return ctx, None
    label, _, text = turn.quote.partition("\n")
    # Match the generated history message. The payload comes from the structured turn.
    if label != source.label or not text.strip() or _history(session)[latest] not in ctx.messages[1:-1]:
        return ctx, None

    instruction = (f"\n\n【引用回填要求】回答必要的解释。上轮选段的完整原文和出处由本地回填，"
                   f"请用独立一行 {QUOTE_PLACEHOLDER} 代替两者，只写一次。")
    current = Message("user", ctx.messages[-1].content + instruction)
    return replace(ctx, messages=(*ctx.messages[:-1], current)), HistoricalQuote(text, source)


def render_quote(result: DiscussionResult, quote: HistoricalQuote | None) -> tuple[str, str]:
    """Return display text and quote status without changing the model response."""
    answer = result.text
    if quote is None:
        return answer, "not_applicable"
    if result.error or result.notice or result.cancelled or not answer.strip():
        return answer, "incomplete_response"
    match = _PLACEHOLDER_LINE.search(answer)
    if not match or answer.upper().count("HISTORICAL_QUOTE") != 1:
        return answer, "invalid_placeholder"
    rendered = f"{quote.text}\n（当时版本 · {quote.source.label}）"
    return answer[:match.start()] + rendered + answer[match.end():], "rendered"
