"""章节顺序、场景规划和历史引用。预览不改作品，应用只修改编辑缓冲。"""
from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass, replace
from itertools import accumulate
from operator import itemgetter
from uuid import uuid4

from core.generation.novel import DiscussionSource, DiscussionTurn, Novel
from core.generation.writing import SCENE_GROUP, PlanGroup, chapter_headings, plan_groups


def chapter_titles(text: str) -> dict[int, str]:
    """没有标题的编号章节也属于目录。"""
    titles: dict[int, str] = {}
    for match in chapter_headings(text):
        number = int(match[1])
        end = text.find("\n", match.end())
        title = text[match.end():end if end >= 0 else len(text)]
        if SCENE_GROUP.match(text, match.start()):
            title = ""
        if not titles.get(number):
            titles[number] = title.strip().strip("【】*# ").lstrip("：:、.·｜|—- ").strip()
    return titles


def chapter_numbers(book: Novel) -> list[int]:
    # 沿用首章入口和旧稿的稀疏章号。调整目录前不凭空补齐中间空章。
    return sorted({1, *book.chapters, *book.chapter_ids, *chapter_titles(book.texts["scenes"])})


def chapter_positions(book: Novel) -> dict[str, int]:
    """仅在本地解析。正数为当前章号，0 为已删除，缺失表示无法核实。"""
    positions = dict.fromkeys(book.deleted_chapter_ids, 0)
    positions.update({identity: number for number, identity in book.chapter_ids.items()})
    return positions


def location_label(source: DiscussionSource, positions: dict[str, int]) -> str:
    if source.chapter is None or (not positions and not source.chapter_id):
        return source.label
    current = positions.get(source.chapter_id)
    if current == source.chapter:
        return source.label
    if current is None:
        status = "当前位置待核对"
    elif current == 0:
        status = "原章已删除"
    else:
        status = f"现为第 {current} 章"
    return f"{source.label}（{status}）"


def bind_source(source: DiscussionSource | None, ids: dict[int, str]) -> DiscussionSource | None:
    if source is None or source.chapter is None or source.chapter_id or source.chapter not in ids:
        return source
    return replace(source, chapter_id=ids[source.chapter])


class PlanIndex:
    """同一份规划只拆分一次。公共说明、自由格式和跨章选段不归入任何一章。"""

    def __init__(self, text: str) -> None:
        self.lines = text.splitlines(keepends=True)
        ends = list(accumulate(map(len, self.lines)))
        self.sections = [
            (bisect_right(ends, match.start()) + 1, bisect_right(ends, stop - 1) + 1, int(match[1]))
            for group in plan_groups(text) for match, stop in group.sections
        ]

    def locate(self, source: DiscussionSource) -> DiscussionSource:
        if source.stage != "scenes" or not source.first_line or not source.last_line:
            return source
        index = bisect_right(self.sections, source.first_line, key=itemgetter(0)) - 1
        if index >= 0:
            _, last, chapter = self.sections[index]
            if source.last_line <= last:
                return replace(source, chapter=chapter)
        return source

    def legacy_quote(self, source: DiscussionSource | None, quote: str) -> DiscussionSource | None:
        """旧版规划引用可能只有行号。先在重排前核对该段原话，再确定章号。"""
        if (not source or source.stage != "scenes" or source.chapter is not None
                or not source.first_line or not source.last_line):
            return source
        selected = quote.partition("\n")[2].replace("\r\n", "\n").strip()
        passage = "".join(self.lines[source.first_line - 1:source.last_line]).replace("\r\n", "\n")
        return self.locate(source) if selected and selected in passage else source


def bind_turn(turn: DiscussionTurn, ids: dict[int, str], plan: PlanIndex | None = None) -> DiscussionTurn:
    """保留发生时的章号、行号和原话，只给可定位的来源附加身份。"""
    quote = plan.legacy_quote(turn.quote_source, turn.quote) if plan else turn.quote_source
    return replace(turn, chapter_id=turn.chapter_id or ids.get(turn.chapter),
                   quote_source=bind_source(quote, ids),
                   sources=tuple(bind_source(quote if s == turn.quote_source else s, ids) for s in turn.sources))


def ensure_chapter(book: Novel, number: int) -> bool:
    """已启用身份的作品，手写或新规划产生的章节也分配新身份。"""
    if (book.chapter_ids or book.deleted_chapter_ids) and number not in book.chapter_ids:
        book.chapter_ids[number] = uuid4().hex
        return True
    return False


_CHINESE = "零一二三四五六七八九"
_BODY_TITLE = re.compile(
    r"^\s*(?:#{1,6}[ \t]*)?(?:\*\*)?【?第[ \t]*([零〇一二两三四五六七八九十百千万0-9]+)[ \t]*章"
    r"(?=[ \t　：:、.·｜|—\-*】\r\n]|$)"
)


def _chinese(number: int) -> str:
    """用原章号反向核对常见中文章标题，无法确认时保留原文。"""
    if number >= 10000:
        return ""
    text = ""
    for digit, unit in zip(f"{number:04}", "千百十 "):
        if digit != "0":
            text += _CHINESE[int(digit)] + unit.strip()
        elif text and not text.endswith("零"):
            text += "零"
    return text.rstrip("零").replace("一十", "十", 1) if 10 <= number < 20 else text.rstrip("零")


def _renumber(text: str, match: re.Match[str], value: str) -> str:
    return text[:match.start(1)] + value + text[match.end(1):]


def _number_text(original: str, number: int) -> str:
    return str(number).zfill(len(original)) if original.startswith("0") else str(number)


def _body(text: str, old: int, new: int) -> str:
    if old == new or not (match := _BODY_TITLE.match(text)):
        return text
    digits = match[1]
    if digits.lstrip("0") == str(old):
        return _renumber(text, match, _number_text(digits, new))
    if digits.replace("〇", "零").replace("两", "二") == _chinese(old) and _chinese(new):
        return _renumber(text, match, _chinese(new))
    return text


def _reorder_plan(text: str, groups: list[PlanGroup], mapping: dict[int, int | None]) -> str:
    """分幕大纲的说明留在原组。只替换标题数字，段内章号和自由格式内容由作者核对。"""
    pieces = []
    for group in groups:
        prefix = text[group.start:group.prefix_end]
        blocks = []
        separators = []
        for match, stop in group.sections:
            old = int(match[1])
            new = mapping[old]
            original = text[match.start():stop]
            block = original.rstrip("\r\n")
            separators.append(original[len(block):])
            if new is None:
                continue
            if old != new:
                left, right = match.start(1) - match.start(), match.end(1) - match.start()
                block = block[:left] + _number_text(match[1], new) + block[right:]
            blocks.append((new, block))
        # 一个旧幕组全部移除时，不能把它的说明当作全书公共说明。
        if not blocks and group.sections and group.outline:
            continue
        pieces.append(prefix)
        if any(a[0] > b[0] for a, b in zip(blocks, blocks[1:])):
            blocks.sort(key=lambda item: item[0])
        # 换行属于位置而非章节。把末章移到中间时要分行，移回后不增加末尾空行。
        for i, (_, block) in enumerate(blocks):
            pieces.extend((block, separators[-1] if i == len(blocks) - 1 else separators[i]))
    return "".join(pieces)


@dataclass(frozen=True)
class ChapterChange:
    """旧章号到新章号的对照。删除映射至 None，新增独立于原有映射。"""

    mapping: dict[int, int | None]
    added: int | None
    focus: int
    original_plan: str
    plan: str
    review: str
    original_chapters: dict[int, str]
    original_ids: dict[int, str]
    original_deleted: tuple[str, ...]

    def apply(self, book: Novel) -> None:
        if (self.original_plan != book.texts["scenes"] or self.original_chapters != book.chapters
                or self.original_ids != book.chapter_ids or self.original_deleted != tuple(book.deleted_chapter_ids)):
            raise ValueError("章节或规划已变化，请重新预览")
        initial = not book.chapter_ids and not book.deleted_chapter_ids
        ids = {n: book.chapter_ids.get(n) or uuid4().hex for n in self.mapping}
        chapters = {}
        active = {}
        deleted = list(book.deleted_chapter_ids)
        for old, new in self.mapping.items():
            if new is None:
                deleted.append(ids[old])
                continue
            active[new] = ids[old]
            if old in book.chapters:
                chapters[new] = _body(book.chapters[old], old, new)
        if self.added is not None:
            active[self.added] = uuid4().hex
            chapters[self.added] = ""

        # 整体重建键，防止交换章节时覆盖另一条请求。历史消息及工具返回保持原样。
        requests = {}
        recent = book.last_request
        for key, record in book.requests.items():
            destination = key
            if match := re.fullmatch(r"chapter:([1-9][0-9]*)", key):
                number = int(match[1])
                new = self.mapping.get(number)
                if new is None:
                    destination = "removed-chapter:" + (ids.get(number) or uuid4().hex)
                else:
                    destination = f"chapter:{new}"
            if destination in requests:
                raise ValueError("章节请求记录冲突，未调整目录")
            requests[destination] = record
            if key == book.last_request:
                recent = destination

        if initial:
            # 首次调整时只绑定原作品中实际存在的正文或可识别规划。以后不再按旧章号猜测。
            known = {n: ids[n] for n in book.chapters.keys() | chapter_titles(self.original_plan).keys()}
            plan = PlanIndex(self.original_plan)
            for session in book.conversations:
                quote = plan.legacy_quote(session.quote_source, session.quote)
                session.quote_source = bind_source(quote, known)
                session.turns = [bind_turn(turn, known, plan) for turn in session.turns]
        book.chapters = dict(sorted(chapters.items()))
        book.chapter_ids = dict(sorted(active.items()))
        book.deleted_chapter_ids = deleted
        book.texts["scenes"] = self.plan
        book.requests = requests
        book.last_request = recent


def preview_change(book: Novel, operation: str, number: int, target: int | None = None) -> ChapterChange:
    """插入位置为新章最终章号，移动目标为目录中已有的位置。"""
    numbers = chapter_numbers(book)
    if type(number) is not int or number < 1:
        raise ValueError("请选择有效章号")
    added = None
    focus = number
    mapping: dict[int, int | None] = {n: n for n in numbers}
    if operation == "insert":
        if number not in mapping and number - 1 not in mapping:
            raise ValueError("请在已有章节之前或之后插入")
        mapping = {n: n + (n >= number) for n in numbers}
        added = number
    elif number not in mapping:
        raise ValueError("目录中没有该章")
    elif operation == "move":
        if type(target) is not int or target not in mapping or number == target:
            raise ValueError("请选择不同的目标位置")
        order = numbers.copy()
        order.remove(number)
        order.insert(numbers.index(target), number)
        mapping = {old: new for old, new in sorted(zip(order, numbers))}
        focus = target
    elif operation == "delete":
        mapping = {n: None if n == number else n - (n > number) for n in numbers}
        remaining = [n for n in mapping.values() if n is not None]
        focus = next((n for n in remaining if n >= number), max(remaining, default=1))
    else:
        raise ValueError("未知章节操作")
    original = book.texts["scenes"]
    review = ""
    groups = plan_groups(original)
    if original.strip() and not any(group.sections for group in groups):
        review = "自由格式规划无法按章匹配，已保留原文。请核对场景规划。"
    elif any(group.unassigned for group in groups):
        review = "规划中混用了不同的章号格式。中文数字分章的片段已保留，需手动核对。"
    elif any(group.outline for group in groups):
        review = "旧稿的分幕说明与章纲保持关联，跨幕移动后请核对分幕安排。"
    plan = _reorder_plan(original, groups, mapping) if any(k != v for k, v in mapping.items()) else original
    return ChapterChange(mapping, added, focus, original, plan, review, book.chapters.copy(),
                         book.chapter_ids.copy(), tuple(book.deleted_chapter_ids))
