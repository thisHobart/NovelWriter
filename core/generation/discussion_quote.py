"""按发送时的上轮引用回填历史原文，不使用当前稿或模型复述替代原文。"""
import re
from dataclasses import dataclass

from core.generation.novel import SOURCE_LABELS, Conversation, DiscussionSource, DiscussionTurn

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

    @property
    def passage(self) -> str:
        return f"{self.text}\n（当时版本 · {self.source.label}）"

    def render(self, answer: str) -> str | None:
        match = _PLACEHOLDER_LINE.search(answer)
        if not match or answer.upper().count("HISTORICAL_QUOTE") != 1:
            return None
        return answer[:match.start()] + self.passage + answer[match.end():]


QUOTE_INSTRUCTION = ("【引用回填要求】回答必要的解释。上轮选段的完整原文和出处由本地回填，"
                     f"请用独立一行 {QUOTE_PLACEHOLDER} 代替两者，只写一次。")


def previous_quote(session: Conversation) -> HistoricalQuote | None:
    """只信任当前会话中最近一对问答的结构化选段。"""
    if (session.quote or session.quote_source or _EXCLUDE.search(session.draft)
            or not _PREVIOUS_SELECTION.search(session.draft) or not _VERBATIM.search(session.draft)):
        return None
    latest = len(session.messages) - 2
    if latest < 0 or [m.role for m in session.messages[-2:]] != ["user", "assistant"]:
        return None
    turns = [turn for turn in session.turns if turn.message_index == latest]
    if len(turns) != 1:
        return None
    return turn_quote(turns[0])


def turn_quote(turn: DiscussionTurn) -> HistoricalQuote | None:
    """从已记录的选段读取当时版本，不重新定位当前稿。"""
    source = turn.quote_source
    if (source is None or source.stage not in SOURCE_LABELS
            or type(source.first_line) is not int or type(source.last_line) is not int
            or not 1 <= source.first_line <= source.last_line
            or (source.stage == "chapters" and (type(source.chapter) is not int or source.chapter < 1))):
        return None
    label, _, text = turn.quote.partition("\n")
    # 预览选段可能在发送时才定位到行号，保存也会改变未保存标识。
    accepted = {DiscussionSource(source.stage, source.chapter).label, source.label.removesuffix("（未保存）")}
    if source.stage == "scenes" and source.chapter is not None:
        # 场景规划选段可在定位后补出所属章号，保留原有预览/编辑标签。
        accepted.add(DiscussionSource("scenes").label)
        accepted.add(DiscussionSource("scenes", None, source.first_line, source.last_line).label)
    if label.removesuffix("（未保存）") not in accepted or not text.strip():
        return None
    return HistoricalQuote(text, source)
