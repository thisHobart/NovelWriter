"""仅对本次发送的历史问答做摘录。保留对话顺序、角色和相邻的作者确认。"""

import re

from core.generation.novel import Message
from core.generation.text_model import estimate_tokens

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
# 历史只占讨论上下文的一小部分。这个预算来自历史摘录实验，按本地估算公式计算，
# 不代表服务商的上下文上限。当前页和工具结果仍单独计算。
HISTORY_TOKEN_BUDGET = 12_000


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


def _tokens(messages: list[Message]) -> int:
    return sum(4 + estimate_tokens(message.content) for message in messages)


def compact_history(history: list[Message], question: str,
                    budget: int | None = HISTORY_TOKEN_BUDGET) -> list[Message]:
    """按不可拆分的问答组选择历史，预算只影响本次请求，不改原会话。

    最近几轮始终保留。旧历史优先保留首轮、作者决定、当前问题相关轮次和
    短确认所依赖的前一轮。预算不足时跳过整组，避免留下没有上下文的确认。
    """
    if len(history) % 2:
        return history
    if len(history) <= 2 * _RECENT_PAIRS:
        return history
    if len(history) <= 2 * (_RECENT_PAIRS + _OLD_PAIRS):
        if budget is None or _tokens(history) <= budget:
            return history
    pairs = list(zip(history[::2], history[1::2]))
    if any(user.role != "user" or reply.role != "assistant" for user, reply in pairs):
        return history

    questions = [_author_question(user.content) for user, _ in pairs]
    old_end = len(pairs) - _RECENT_PAIRS
    # 相邻的短确认和它依赖的问答一起计入旧历史预算。
    boundaries = [0, *(index for index in range(1, len(pairs))
                       if not _depends_on_previous(questions[index])), len(pairs)]
    question_terms = _bigrams(question)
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
    retained = [pair for pair in pairs[old_end:]]
    used = _tokens([_NOTE, *(message for pair in retained for message in pair)])
    available = None if budget is None else max(0, budget - used)
    for _, group in sorted(candidates, key=lambda candidate: candidate[0], reverse=True):
        candidate = [message for index in group for message in pairs[index]]
        if len(indices) + len(group) <= _OLD_PAIRS and (
                available is None or _tokens(candidate) <= available):
            indices.extend(group)
            if available is not None:
                available -= _tokens(candidate)
    retained = [pairs[index] for index in sorted(indices)] + retained
    return [_NOTE, *(message for pair in retained for message in pair)]
