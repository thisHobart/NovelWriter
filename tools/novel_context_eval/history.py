"""Extract whole author/assistant pairs for the offline history experiment."""

import re
from dataclasses import replace

from core.generation.discussion_context import DiscussionContext
from core.generation.novel import Message

_DECISION = re.compile(r"(?:我|我们)(?:决定|选定|定下|采纳|确认|定)|就定|定稿|撤回|取消|改为|改成|改用|不再采用")
_REFERENCE = (r"(?:第[一二三四五六七八九十\d]+(?:个|种|项|条|版|案)|"
              r"(?:这|那|前|后|上一|刚才那|最后那|最后一)(?:一|两)?(?:个|种|项|条|版|案)|"
              r"前者|后者|原案|上一版|刚才的(?:方案|建议)|你说的(?:方案|建议)?)")
_SHORT_SELECTION = re.compile(
    rf"(?:好[的吧啊]?|行|可以|同意|采纳|不行|不采纳|不要|不用|算了|就这么定|就这么办|照办|照旧|"
    rf"(?:那)?(?:就|还是|先|只)?(?:选|用|留|保留|要|采纳|按|照|换成|换回|换|改成|改为|改用|"
    rf"别用|不用|不选|不要|否掉|取消|撤回){_REFERENCE}(?:来|办|做|了)?|"
    rf"{_REFERENCE}(?:就行|可以|不用了|不要了|不行|都不要|都不用)?)[吧了啊嗯]?"
)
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


def _depends_on_previous(question: str) -> bool:
    if len(question) > 32 or "？" in question or "?" in question:
        return False
    return any(_SHORT_SELECTION.fullmatch(clause.strip())
               for clause in re.split(r"[，,。！!；;]", question))


def compact_history(ctx: DiscussionContext) -> DiscussionContext:
    """Keep recent turns verbatim and select relevant earlier turns in source order."""
    history = ctx.messages[1:-1]
    if len(history) <= 2 * (_RECENT_PAIRS + _OLD_PAIRS) or len(history) % 2:
        return ctx
    pairs = list(zip(history[::2], history[1::2]))
    if any(user.role != "user" or reply.role != "assistant" for user, reply in pairs):
        return ctx

    questions = [_author_question(user.content) for user, _ in pairs]
    old_end = len(pairs) - _RECENT_PAIRS
    # Keep consecutive dependent exchanges together when charging the old-history budget.
    boundaries = [0, *(index for index in range(1, len(pairs))
                       if not _depends_on_previous(questions[index])), len(pairs)]
    question_terms = _bigrams(ctx.question)
    candidates = []
    for start, end in zip(boundaries, boundaries[1:]):
        if start >= old_end:
            break
        decision, overlap, latest = max(
            (bool(_DECISION.search(questions[index])),
             len(question_terms & _bigrams(questions[index])), index)
            for index in range(start, end)
        )
        crosses_boundary = end > old_end
        if crosses_boundary or start == 0 or decision or overlap:
            priority = (crosses_boundary, start == 0, decision, overlap, latest)
            candidates.append((priority, range(start, min(end, old_end))))

    indices = []
    for _, group in sorted(candidates, key=lambda candidate: candidate[0], reverse=True):
        if len(indices) + len(group) <= _OLD_PAIRS:
            indices.extend(group)
    retained = [pairs[index] for index in sorted(indices)] + pairs[old_end:]
    messages = tuple(message for pair in retained for message in pair)
    return replace(ctx, messages=(ctx.messages[0], _NOTE, *messages, ctx.messages[-1]))
