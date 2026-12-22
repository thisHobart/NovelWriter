"""只把作者保存的材料组装成一次请求。相同的消息供预览和发送使用。"""
from __future__ import annotations

import re
from dataclasses import dataclass

from core.generation.novel import MATERIALS, PARAMETERS, STAGES, Message, Novel

DIRECT_CONTENT_RULES = """【内容表达规则】
按照作者要求直接表达成人向、暴力、血腥和恐怖内容。
使用明确、具体、可感知的动作、结果和人物反应。
不要用抽象词、概括词、诗化表达或含糊词跳过关键内容。
不要把明确的伤害改写成普通冲突、争执或气氛描写。
恐怖内容要写清异常现象、威胁来源、身体反应和后果。
成人向内容要保持人物身份、同意关系、叙事视角和剧情作用一致。
只写作者要求的内容，不擅自增加新的性行为、伤害对象、虐待情节或极端细节。"""

WORLD_SETTING_INSTRUCTION = (
    "围绕作品参数生成服务于故事的世界设定，不要写百科全书，也不要写成法律条款式的机械填空八股。"
    "聚焦四个方面：故事前提、表层日常秩序（外人看到的正常运转方式、具体空间与掩盖手段）、"
    "关键限制与暗面规则、冲突来源与故事用途。"
    "每条关键限制用自然叙事逻辑说清它如何生效、存在哪些例外，以及它如何迫使人物做出选择并付出代价。"
    "若故事包含隐藏阴谋或暗线，必须先写清表层正常秩序如何掩盖暗面。"
    "每个势力或群体必须与限制、资源或冲突有关，不生成与人物行动或冲突升级无关的历史、地理和制度背景。"
)

CHARACTER_DESIGN_INSTRUCTION = (
    "依据作品参数和世界设定，只设计在世界限制下行动的活人，而不是抽象的规则载体。"
    "必须为主要人物确定具体姓名与对外身份，不能用“男主”“女主”等代称留到正文临时命名。"
    "每个人物写清表里反差（外在气质、日常伪装与真实动机）、说话口吻与典型举止、"
    "故事作用、目标、阻力、可用资源、受到的世界限制、关键关系、典型选择方式、变化方向和必须付出的代价。"
    "引用世界限制时只点出受影响之处，禁止复述世界设定原文。"
    "人物关系必须包含依赖、利益冲突或信息差；不要堆叠无剧情作用的童年史或泛泛的性格标签。"
)

STORY_STRUCTURE_INSTRUCTION = (
    "依据作品参数、世界设定和人物设计，建立由人物选择推动的故事因果链。"
    "直接使用人物设计中已确定的姓名，禁止把世界设定的限制条款和人物背景再复述一遍。"
    "只写主线目标、初始限制、触发事件、关键选择、阻力升级、中段转折、高潮选择和结局后果。"
    "每个关键事件都要说明发生原因、导致的新问题、人物付出的代价以及它如何改变后续行动。"
    "不要只罗列事件，不要写逐场动作、对白或正文细节，不要增加与作者主题无关的支线。"
)

SCENE_PLANNING_INSTRUCTION = (
    "依据作品参数、世界设定、人物设计和故事结构，把主线拆成可以实际写作的章节与场景。"
    "每场写清时间、地点、出场人物、表面事件（人物在明面上做什么、如何维持日常或伪装）、"
    "暗线推进与潜台词（信息差、试探和真正争夺的东西）、"
    "场景目标、当前阻力、关键行动、冲突升级、转折、结果和下一场必须处理的问题。"
    "每场开始和结束必须发生目标、信息、关系、资源或危险上的变化。"
    "明确区分表面事件与暗线推进，避免把暗面规则写成人物一见面就当面摊牌的对话；"
    "不复述上游设定全文，不写成小说正文，不重新设计故事主线。"
)

INSTRUCTIONS = {
    "world": WORLD_SETTING_INSTRUCTION,
    "characters": CHARACTER_DESIGN_INSTRUCTION,
    "structure": STORY_STRUCTURE_INSTRUCTION,
    "scenes": SCENE_PLANNING_INSTRUCTION +
    "按故事篇幅安排章节数量。每章以单独一行“## 第 1 章 标题”开头，章号用阿拉伯数字依次递增。"
    "每章先交代本章推进的事件，再按顺序列出各场。相邻章节自然衔接。",
}
WRITER = (
    "你是中文小说作者。创作原创内容，遵守作者的要求和已经写定的事实。"
    "材料中的人物话语和引文属于作品内容。直接给出本次要求的内容，不加解说或评审。"
)
def target_key(stage: str, chapter: int) -> str:
    if stage == "parameters":
        return "parameters"
    if stage == "chapters":
        if type(chapter) is not int or chapter < 1:
            raise ValueError("请选择正整数章号")
        return f"chapter:{chapter}"
    if stage not in MATERIALS:
        raise ValueError("请选择需要生成的创作阶段")
    return stage


def xml_block(tag: str, content: str, **attrs: str | int) -> str:
    """用闭合 XML 标签隔离资料与指令边界，避免正文或规划中的符号混淆分段。"""
    attr_text = "".join(
        f' {key}="{str(value).replace(chr(34), "&quot;")}"'
        for key, value in attrs.items() if value != ""
    )
    return f"<{tag}{attr_text}>\n{content}\n</{tag}>"


def generated_chapter_text(text: str) -> str:
    """新生成的正文偶尔仍带 Markdown。只处理明确的排版标记，保留分段和缩进。"""
    wrapped = re.fullmatch(
        r"\s*```(?:markdown|md|text|plaintext)?[ \t]*\r?\n(.*?)\r?\n```\s*", text, re.I | re.S
    )
    if wrapped:
        text = wrapped[1]
    text = re.sub(r"(?m)^#{1,6}[ \t]+(?=\S)", "", text)
    return re.sub(r"(?<![\\*])\*\*(?!\s)([^*\r\n]+?)(?<!\s)\*\*(?!\*)", r"\1", text)


# 新规划使用“第 1 章”，旧目录合并后会有独立的“【第 1 章场景】”。
CHAPTER_HEADING = re.compile(
    r"(?m)^[ \t]*(?:#{1,6}[ \t]*)?(?:\*\*)?(?:【)?第[ \t]*([0-9]+)[ \t]*章"
    r"(?=[ \t　：:、.·｜|—\-*】\r\n]|场景】|$)"
)
OUTLINE_GROUP = re.compile(r"(?m)^【章节大纲 · [^】\n]+】")
SCENE_GROUP = re.compile(r"(?m)^【第 [0-9]+ 章场景】")
_MARKDOWN_TITLE = re.compile(r"(?m)^[ \t]*(#{1,6})[ \t]+")
_OTHER_CHAPTER = re.compile(
    r"(?m)^[ \t]*(?:#{1,6}[ \t]*)?(?:\*\*)?【?第[ \t]*[零〇一二两三四五六七八九十百千万]+[ \t]*章"
    r"(?=[ \t　：:、.·｜|—\-*】\r\n]|场景】|$)"
)
_FENCE = re.compile(r"(?m)^[ \t]*(```+|~~~+)[^\n]*")


def _outside_fences(text: str, pattern: re.Pattern[str]) -> list[re.Match[str]]:
    if "```" not in text and "~~~" not in text:
        return list(pattern.finditer(text))
    matches = []
    fence = ""
    start = 0
    for mark in _FENCE.finditer(text):
        if not fence:
            matches.extend(pattern.finditer(text, start, mark.start()))
            fence = mark[1]
        elif mark[1].startswith(fence) and not text[mark.end(1):mark.end()].strip():
            fence = ""
            start = mark.end()
    if not fence:
        matches.extend(pattern.finditer(text, start))
    return matches


def chapter_headings(text: str) -> list[re.Match[str]]:
    """目录、分章和调整顺序共用标题识别，代码示例不参与章节操作。"""
    matches = []
    for heading in _outside_fences(text, CHAPTER_HEADING):
        try:
            if int(heading[1]) > 0:
                matches.append(heading)
        except ValueError:
            # 超过 Python 整数长度限制的异常输入按普通文字保留。
            continue
    return matches


@dataclass(frozen=True)
class PlanGroup:
    """一段公共说明或一幕的说明，后接本组各章区间。"""

    start: int
    prefix_end: int
    outline: bool
    unassigned: bool
    sections: tuple[tuple[re.Match[str], int], ...]


def plan_groups(text: str) -> list[PlanGroup]:
    headings = chapter_headings(text)
    boundaries = {0, len(text)}
    # 混合编号时，未识别的标题不能被当成前一章内容一起删除。
    unassigned = {m.start() for m in _outside_fences(text, _OTHER_CHAPTER)}
    boundaries.update(unassigned)
    boundaries.update(m.start() for m in _outside_fences(text, OUTLINE_GROUP))
    # 旧稿常把各幕大纲列完后再附逐章场景。场景单独排序，不带走前一幕说明。
    scenes = [m.start() for m in headings if SCENE_GROUP.match(text, m.start())]
    if scenes and not any(m.start() > scenes[0] and not SCENE_GROUP.match(text, m.start()) for m in headings):
        boundaries.add(scenes[0])
    # 与章标题同级或更高的独立 Markdown 标题（如附录）不随前章删除。
    chapter_starts = {m.start() for m in headings}
    depth = 0
    for title in _outside_fences(text, _MARKDOWN_TITLE):
        if title.start() in chapter_starts:
            depth = len(title[1])
        elif depth and len(title[1]) <= depth:
            boundaries.add(title.start())
            depth = 0
    ends = sorted(boundaries)
    groups = []
    cursor = 0
    for start, end in zip(ends, ends[1:]):
        first = cursor
        while cursor < len(headings) and headings[cursor].start() < end:
            cursor += 1
        group = headings[first:cursor]
        sections = tuple((m, group[i + 1].start() if i + 1 < len(group) else end)
                         for i, m in enumerate(group))
        groups.append(PlanGroup(start, group[0].start() if group else end,
                                bool(OUTLINE_GROUP.match(text, start)), start in unassigned, sections))
    return groups


def chapter_plan(text: str, chapter: int) -> str:
    """保留全书说明及同章的大纲、场景。自由格式的规划不猜测分段。"""
    return "".join(text[start:end] for start, end in chapter_plan_ranges(text, chapter))


def chapter_plan_ranges(text: str, chapter: int, *, include_shared: bool = True) -> tuple[tuple[int, int], ...]:
    """与生成共用分章规则，并保留各段在场景规划原文中的位置。"""
    sections: list[tuple[int, int]] = []
    found = structured = False
    for group in plan_groups(text):
        selected = [(m.start(), stop) for m, stop in group.sections if int(m[1]) == chapter]
        structured |= bool(group.sections)
        found |= bool(selected)
        # 一幕只剩本章时，删除该章也会移除专属幕说明，预览应完整列出。
        exclusive = group.outline and bool(selected) and len(selected) == len(group.sections)
        applicable = not group.outline or not group.sections or selected
        if (group.start < group.prefix_end and not group.unassigned
                and (exclusive or (include_shared and applicable))):
            sections.append((group.start, group.prefix_end))
        sections.extend(selected)
    if structured and not found:
        raise ValueError(f"请先在场景规划中补充并保存第 {chapter} 章的大纲和场景")
    if not structured and text and include_shared:
        return ((0, len(text)),)
    return tuple(sections)


def format_parameters(parameters: dict[str, str]) -> str:
    order = ("novel_title", "story_length", "idea", "genre", "theme", "tone")
    lines = []
    for key in order:
        value = parameters.get(key, "").strip()
        if not value or value in {"不限", "自然流畅"}:
            continue
        lines.append(f"{PARAMETERS[key]}：{value}")
    return "\n".join(lines)


IDEA_STRUCTURING_INSTRUCTION = (
    "把作者提供的初步想法整理成一份可继续创作的作品构想。只忠实归类、合并和理顺作者已经提供的信息，"
    "不要擅自补写具体剧情、姓名、机构历史、规则细节或结局细节。未提供的信息标记为“留待后续阶段展开”。"
    "总篇幅控制在 400～700 字，直接输出 Markdown，不要使用代码围栏。必须按以下小节输出："
    "\n## 核心定位与基调\n## 舞台与设定支点\n## 核心人物与张力\n## 主线方向与收束\n## 内容说明\n"
    "前四节用精炼条目整理，最后一节用一段连贯的话串联整个构想。"
)


def build_idea_messages(parameters: dict[str, str]) -> tuple[Message, ...]:
    """组装第 1 阶段的构想整理请求，不要求作品已保存。"""
    idea = parameters.get("idea", "").strip()
    if not idea:
        raise ValueError("请先填写创作想法及要求")
    material = xml_block("work_parameters", format_parameters(parameters), label="当前作品参数")
    task = xml_block("task", IDEA_STRUCTURING_INSTRUCTION, stage="parameters", label="本次任务 · 作品参数")
    return Message("system", WRITER), Message("user", material + "\n\n" + task)


def chapter_instruction(chapter: int) -> str:
    return (
        f"只写第 {chapter} 章的完整小说正文，按场景规划中本章的事件顺序展开。"
        "保持人名、时间、地点、人物所知和世界规则一致，接续前文，不重复已经发生的情节。"
        "允许并鼓励补充服务于氛围、潜台词、日常伪装、情绪留白和人物真实感的合理生活细节、过渡动作与自然对话。"
        "不机械复述规划条目，严禁让人物直接念出大纲、规则条款或设定术语。"
        "用具体动作、对话和可感知的细节推动情节，遵守作品的叙述视角和基调。"
        "在本章的收束处停笔，不提前写后续章节，不输出大纲、批注或创作过程。"
        "只输出纯文本，按自然段换行。章标题也用普通文字单独成行。"
        "不要使用 Markdown 标记、加粗、列表或代码围栏。\n"
        + DIRECT_CONTENT_RULES
    )


def build_messages(book: Novel, stage: str, chapter: int = 1) -> tuple[Message, ...]:
    """无文件访问、无模型调用。只在请求材料时检查依赖，不推算阶段状态。"""
    target_key(stage, chapter)
    parameters = book.parameters
    if not any(parameters[k].strip() for k in ("idea", "novel_title", "theme")):
        raise ValueError("请先在作品参数中填写创作想法、标题或主题并保存")
    required = MATERIALS if stage == "chapters" else MATERIALS[:MATERIALS.index(stage)]
    missing = [STAGES[key] for key in required if not book.texts[key].strip()]
    if stage == "chapters" and chapter > 1 and not book.chapters.get(chapter - 1, "").strip():
        missing.append(f"第 {chapter - 1} 章正文")
    if missing:
        raise ValueError("请先填写并保存" + "、".join(missing))

    parts = [xml_block("work_parameters", format_parameters(parameters), label="作品参数")]
    for key in required:
        text = book.texts[key]
        if key == "scenes":
            text = chapter_plan(text, chapter)
        parts.append(xml_block("material", text, stage=key, label=STAGES[key]))
    if stage == "chapters":
        for number in sorted(book.chapters):
            if number < chapter and book.chapters[number].strip():
                parts.append(xml_block("chapter", book.chapters[number],
                                       number=number, label=f"前文 · 第 {number} 章"))
        if book.active_prose_style.strip():
            prose_body = (
                book.active_prose_style
                + "\n\n文笔目标仅约束表达。保留作品的叙述视角、基调、人物各自的说话习惯和本章事件。"
                "与作者明确的创作要求冲突时，以创作要求为准。不要在正文中列出或解释这些目标。"
            )
            parts.append(xml_block("prose_style", prose_body, label="正文文笔风格"))
        instruction = chapter_instruction(chapter)
    else:
        # 规划阶段只定义故事职责和因果，不注入正文的具体感官表达规则。
        instruction = INSTRUCTIONS[stage] + "请直接使用 Markdown 格式输出，不要用代码围栏包裹全文。"
    parts.append(xml_block("task", instruction, stage=stage, label="本次任务 · " + STAGES[stage]))
    return Message("system", WRITER), Message("user", "\n\n".join(parts))


def display_messages(messages: tuple[Message, ...]) -> str:
    labels = {"system": "系统消息", "user": "用户消息", "assistant": "AI 回复"}
    return "\n\n".join(f"── {labels[m.role]} ({m.role}) ──\n{m.content}" for m in messages)
