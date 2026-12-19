"""Extract whole author/assistant pairs for the offline history experiment."""

import re
from dataclasses import replace

from core.generation.discussion_context import DiscussionContext
from core.generation.novel import Message

_DECISION = re.compile(r"(?:我|我们)(?:决定|选定|定下|采纳|确认|定)|就定|定稿|撤回|取消|改为|改成|改用|不再采用")
_NOTE = Message("assistant", "【历史摘录说明】历史仅为摘录。不要推断未提供的信息。")
_RECENT_PAIRS = 4
_OLD_PAIRS = 8


def _author_question(content: str) -> str:
    _, marker, question = content.partition("\n【当时的问题】\n")
    if marker and content.startswith(("【当时的讨论对象】", "【上轮引用原文】")):
        return question
    return content


def _bigrams(text: str) -> set[str]:
    return {word[i:i + 2] for word in re.findall(r"[^\W_]+", text.casefold())
            for i in range(len(word) - 1)}


def compact_history(ctx: DiscussionContext) -> DiscussionContext:
    """Keep recent turns verbatim and select relevant earlier turns in source order."""
    history = ctx.messages[1:-1]
    if len(history) <= 2 * (_RECENT_PAIRS + _OLD_PAIRS) or len(history) % 2:
        return ctx
    pairs = list(zip(history[::2], history[1::2]))
    if any(user.role != "user" or reply.role != "assistant" for user, reply in pairs):
        return ctx

    question_terms = _bigrams(ctx.question)
    earlier = pairs[:-_RECENT_PAIRS]
    candidates = []
    for index, (user, _) in enumerate(earlier[1:], 1):
        author_question = _author_question(user.content)
        decision = bool(_DECISION.search(author_question))
        overlap = len(question_terms & _bigrams(author_question))
        if decision or overlap:
            candidates.append((decision, overlap, index))

    chosen = sorted(candidates, reverse=True)[:_OLD_PAIRS - 1]
    indices = [0, *sorted(index for _, _, index in chosen)]
    retained = [earlier[index] for index in indices] + pairs[-_RECENT_PAIRS:]
    messages = tuple(message for pair in retained for message in pair)
    return replace(ctx, messages=(ctx.messages[0], _NOTE, *messages, ctx.messages[-1]))
