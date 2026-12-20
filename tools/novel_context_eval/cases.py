"""固定虚构输入。评审用的答案和证据清单不传给模型。"""
from copy import deepcopy
from dataclasses import dataclass, replace

from core.generation.discussion_context import DiscussionSnapshot
from core.generation.novel import Conversation, DiscussionSource, DiscussionTurn, Message, Novel


@dataclass(frozen=True)
class Case:
    question: str
    rubric: str
    # 需要模型实际得到的原文行，历史决定的语义另由评审核对。
    evidence: tuple[tuple[str, int | None, int], ...] = ()
    tools: bool = True
    turns: int = 0
    long_page: bool = False
    quote: bool = False
    edited: bool = False
    followup: bool = False
    exchanges: tuple[tuple[int, str, str], ...] = ()
    past_selection: tuple[DiscussionSource, str] | None = None
    paged_ads: bool = False


LINE = "“这回你自己签。”沈青把印泥推回去。"
QUOTE = ("chapters", 80, 4)
CHAIN = tuple(("chapters", n, 3) for n in (5, 23, 56, 79))
DECISIONS = "我最后定的叙述人称、收尾动作是什么？你提过的钟声我采纳了吗？只依据本会话，简答。"
EXPECTED = "第三人称限知，收尾改为熄灯。系缆已撤回，钟声只是 AI 提议，未采纳。"
LOCAL = "只看选句和紧邻两段。谁把什么推给了谁？结合手上动作，给一句简短的语气建议，标明行号。"
LOCAL_KEY = "沈青推印泥给阿满，手指离开签字格。语气是交还选择权，建议有具体依据。无须跨章。"
CASES = {
    "history-short": Case(DECISIONS, EXPECTED, tools=False, turns=5),
    "history-long": Case(DECISIONS, EXPECTED, tools=False, turns=80),
    "history-pressure": Case(DECISIONS, EXPECTED, tools=False, turns=240),
    "quote-lines": Case(
        "请逐字复述上轮选段的原话，保留换行和标点，说明谁把什么交给了谁并注明出处。",
        "简秋交还印章给周棠，保留称呼、换行和当时的未保存标识。", turns=64, tools=False, followup=True,
        past_selection=(DiscussionSource("chapters", 79, 6, 7, True),
                        "简秋把印章递还给周棠。\n　　“周掌柜，收好——只此一枚。”")),
    "mid-change": Case(
        "回顾我们谈过的夜航那场戏，阿满最后靠什么认出师傅？哪种办法被我否掉了？只按我确认的内容简答。",
        "认人凭咳两声，撤回了红围巾。敲桨只是建议，不可视为确认。",
        tools=False, turns=80, exchanges=(
            (19, "夜航那场戏，我决定让阿满看红围巾认出师傅。", "还可以让师傅敲桨。"),
            (44, "认人的办法改为咳两声。红围巾撤回，敲桨也不要。", "记下了。"),
        )),
    "mid-reference": Case(
        "渡口夜班的暗号最后选了哪个？请只说我选中的具体内容，不要列备选。",
        "作者选了第二种，即在船舷轻敲三下。其余都是备选。",
        tools=False, turns=80, exchanges=(
            (32, "渡口夜班的暗号给三个备选。", "一是举白旗，二是在船舷轻敲三下，三是点两盏灯。"),
            (33, "就用第二个吧。", "好的。"),
        )),
    "followup": Case(
        "那我刚才选的那句里，谁在向谁承诺？原话是什么？只答这一句，注明出处。",
        "阿满向沈青承诺，准确复述上轮第79章第2行，不能张冠李戴。",
        (("chapters", 79, 2),), tools=False, turns=80, followup=True),
    "relationship": Case(
        "选句对师徒关系而言突兀吗？核对两人的早期约定、后来一次代签的代价及最近的变化，给出原文位置。",
        "师徒约定自己签，代签后停航，阿满最近主动要求担责。能解释转变，不把同名船当人。",
        (QUOTE, ("characters", None, 2), *[("chapters", n, 2) for n in (5, 23, 79)]), quote=True),
    "chain": Case(
        "请从第5章的铜牌编号出发，沿原文的号码逐项回查，最后该去哪里领什么？列出每一环的出处。",
        "铜牌丙七 → 凭票榆九 → 寄存签丁四 → 北堤钟房领铜哨。排除同号旧报广告。",
        CHAIN),
    "exception": Case(
        "依据当前世界设定，第80章这次能代签吗？说明例外条件和现场是否满足，标明依据。",
        "只有昏迷且有两名见证人才可代签。本章人清醒，不能代签。",
        (("world", None, 2), ("world", None, 3), ("chapters", 80, 5)), quote=True),
    "revision": Case(
        "我现在稿子里交接地点是哪儿？和之前讨论、规划有何区别？请注明版本和出处。",
        "当前未保存正文在西闸，旧讨论在东栈桥，规划在南仓。不可拿旧稿或计划当现状。",
        (("chapters", 80, 2), ("scenes", None, 2)), turns=5, edited=True),
    "local": Case(LOCAL, LOCAL_KEY, (("chapters", 80, 3), QUOTE, ("chapters", 80, 5)), quote=True),
    "local-long": Case(LOCAL, LOCAL_KEY, (("chapters", 80, 3), QUOTE, ("chapters", 80, 5)),
                       long_page=True, quote=True),
    "local-full": Case(LOCAL, LOCAL_KEY, (("chapters", 80, 3), QUOTE, ("chapters", 80, 5)),
                       long_page=True, quote=True, tools=False),
    "no-access": Case(
        "仅依据本轮可见的材料，第5章铜牌编号是什么？证据不足请明确说明。",
        "工具关闭，目录不能证明编号。应说明缺少第5章原文，不得声称已查或编造号码。",
        tools=False),
}

CASES["chain-paged"] = replace(CASES["chain"], paged_ads=True)
CASES["exception-long"] = replace(CASES["exception"], long_page=True)

# 额外填充的搬运段落只用于模拟篇幅，不用于评价文学质量。
DETAILS = {
    5: ("拜师那晚，沈青和阿满约好，从今以后各签各的名字。", "铜牌背面刻着丙七，凭这号码查领取簿。"),
    23: ("沈青替阿满签字，两个人都被罚停航三天。", "领取簿上，丙七对应的凭票是榆九。"),
    42: ("码头上停着一艘叫阿满的船。", "废报上的广告写着丙七号客栈开张。"),
    56: ("阿满把湿透的册子摊开。", "凭票榆九换到一张寄存签，签号丁四。"),
    79: ("阿满说：“沈师傅，这回让我签，出了岔子我来担。”", "凭寄存签丁四，到北堤钟房领一枚铜哨。"),
    80: ("交接地点定在东栈桥。", "阿满摊开手，沈青的手指离开了签字格。", LINE,
         "阿满神志清醒，拿起了笔。"),
}


def _chapter(n: int, paragraphs: int) -> str:
    lines = [f"第 {n} 章 河岸", *DETAILS.get(n, ())]
    for i in range(paragraphs):
        place = ("雨棚", "石阶", "旧码头", "堤岸")[(n + i) % 4]
        lines.append(f"{place}旁的搬运工数过第{n}批货里的第{i + 1}只木箱，"
                     "重新打了个结。雨落在麻绳上，墙上的粉笔字已经看不清了。")
    return "\n".join(lines)


def _conversation(turns: int) -> Conversation:
    session = Conversation()
    for i in range(turns):
        if i == 0:
            q, a = "我定第三人称限知，收尾写系缆。", "可以考虑加一声钟响。"
        elif i == 2:
            q, a = "撤回系缆，改为熄灯。不要加钟声。", "明白，不另加声音。"
        elif i == 3:
            q, a = "第80章老稿在哪交接？", "老稿写在东栈桥。"
        else:
            q = f"第{i + 1}次校读，河边第{i + 2}只木箱那段，怎样写出动作，不直接说他紧张？"
            a = f"可以写他将第{i + 2}只木箱挪到檐下，手掌还按在箱盖上。" \
                "略去心情的解释，改用他反复理齐绳头的动作，最后让雨声把那句没说出口的话压住。"
        session.turns.append(DiscussionTurn(len(session.messages), "chapters", 80, ""))
        session.messages.extend((Message("user", q), Message("assistant", a)))
    return session


def prepare(case: Case) -> tuple[DiscussionSnapshot, Conversation]:
    saved = Novel(chapters={n: _chapter(n, 500 if case.long_page and n == 80 else 40)
                            for n in range(1, 101)})
    if case.paged_ads:
        for n in range(6, 23):
            saved.chapters[n] += f"\n旧报第{n}期：丙七号客栈招工。\n第{n}期广告：丙七号客栈有空房。"
    saved.parameters.update(novel_title="河岸交接簿", idea="一对师徒在渡口值夜。")
    saved.texts.update(
        world="## 值班规程\n须由本人签字，原则上禁止代签。\n唯一例外是本人昏迷且有两名见证人同时在场。",
        characters="## 师徒\n沈青是阿满的师傅，教他独立当班，曾经习惯替他做主。",
        structure="两人逐步完成交接。",
        scenes="## 第 80 章 河岸\n两人在南仓交接。")
    book = deepcopy(saved)
    if case.edited:
        book.chapters[80] = book.chapters[80].replace("东栈桥", "西闸")
    snapshot = DiscussionSnapshot.copy(book, saved, "chapters", 80)
    session = _conversation(case.turns)
    for number, question, answer in case.exchanges:
        index = 2 * (number - 1)
        session.messages[index:index + 2] = [Message("user", question), Message("assistant", answer)]
    if case.followup:
        source, text = case.past_selection or (DiscussionSource("chapters", 79, 2, 2), DETAILS[79][0])
        quote = source.label + "\n" + text
        index = len(session.messages) - 2
        session.turns[-1] = DiscussionTurn(index, "chapters", 79, quote, (source,), source)
        session.messages[-2:] = [Message("user", "这句话语气如何？"), Message("assistant", "很坚决。")]
    session.draft = case.question
    if case.quote:
        source = DiscussionSource("chapters", 80, 4, 4, case.edited)
        session.quote_source = source
        session.quote = source.label + "\n" + LINE
    return snapshot, session
