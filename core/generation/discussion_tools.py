"""模型工具只能访问发送时复制的当前作品。"""
from __future__ import annotations

import json
import re
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import asdict, dataclass
from operator import itemgetter

from core.common.cancellation import CancelToken
from core.generation.discussion_context import DiscussionSnapshot
from core.generation.novel import MATERIALS, SOURCE_LABELS, STAGES, DiscussionSource
from core.generation.streaming import SearchProgress

MATERIAL_KEYS = ("parameters", *MATERIALS, "prose_style")
STAGE = {"type": "string", "enum": list(STAGES)}
MATERIAL = {"type": "string", "enum": list(MATERIAL_KEYS)}
POSITIVE = {"type": "integer", "minimum": 1}
CHAPTER = {**POSITIVE, "description": "正整数章号；用于正文时必填"}
QUERY = {"type": "string", "minLength": 1, "description": "连续原文关键词，可含换行，忽略大小写"}
OFFSET = {"type": "integer", "minimum": 0, "description": "跳过前多少个去重段落，默认 0"}
LIMIT = {"type": "integer", "minimum": 1, "maximum": 100, "description": "每页段落数，默认 20"}

TOOLS = {
    "get_work_overview": ("查看当前作品目录、材料规模及未保存状态。", {}, ()),
    "read_material": ("读取一份材料的完整原文和位置。正文文笔风格用 prose_style，独立于作品参数。",
                      {"stage": MATERIAL}, ("stage",)),
    "read_chapter": ("读取指定章的全部实际正文和位置。",
                     {"chapter": CHAPTER}, ("chapter",)),
    "read_chapter_plan": ("读取指定章的大纲、场景和相关公共说明，返回场景规划原文位置。",
                          {"chapter": CHAPTER}, ("chapter",)),
    "search_work": (
        "在材料和所有章节全文中按字面查找关键词，返回去重后的完整段落和行号。可筛选阶段或某章正文，"
        "有 next_offset 时可继续查找，也可用 read_passage 读上下文。",
        {"query": QUERY, "stage": STAGE, "chapter": CHAPTER, "offset": OFFSET, "limit": LIMIT}, ("query",),
    ),
    "read_passage": (
        "按原文行号取连续片段。可以扩大行号范围读取上下文。规划来源请用 scenes 及其原文行号。",
        {"stage": STAGE, "chapter": CHAPTER, "first_line": POSITIVE, "last_line": POSITIVE},
        ("stage", "first_line", "last_line"),
    ),
}


def tool_specs(snapshot: DiscussionSnapshot | None = None) -> list[dict]:
    allowed = set(snapshot.allowed_stages) if snapshot and snapshot.allowed_stages else set(MATERIAL_KEYS) | {"chapters"}
    specs = []
    for name, (description, properties, required) in TOOLS.items():
        if name in ("read_chapter", "read_chapter_plan") and "chapters" not in allowed:
            continue
        if name == "read_material" and snapshot is not None and snapshot.prose_style is None:
            description = "读取一份材料的完整原文和位置。"
        if name == "read_material":
            material_stages = [stage for stage in MATERIAL_KEYS if stage in allowed and stage != "prose_style"]
            if snapshot is not None and snapshot.prose_style is not None and "prose_style" in allowed:
                material_stages.append("prose_style")
            if not material_stages:
                continue
            properties = {"stage": {"type": "string", "enum": material_stages}}
        elif name in ("search_work", "read_passage"):
            stages = [stage for stage in STAGES if stage in allowed]
            if not stages:
                continue
            properties = dict(properties)
            properties["stage"] = {"type": "string", "enum": stages}
        specs.append({"type": "function", "function": {"name": name, "description": description, "parameters": {
            "type": "object", "properties": properties, "required": list(required), "additionalProperties": False,
        }}})
    return specs


def _ensure_allowed(snapshot: DiscussionSnapshot, name: str, args: dict) -> None:
    if not snapshot.allowed_stages:
        return
    if name in ("read_chapter", "read_chapter_plan"):
        if "chapters" not in snapshot.allowed_stages:
            raise ValueError("当前生成阶段不能读取正文或章节规划")
        return
    stage = args.get("stage")
    if stage is not None and stage not in snapshot.allowed_stages:
        raise ValueError("当前生成阶段不能读取指定材料")


def parse_arguments(raw: str) -> dict:
    def object_pairs(pairs: list[tuple]) -> dict:
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("工具参数含重复字段")
        return obj

    def invalid_constant(_value: str) -> None:
        raise ValueError("工具参数须为标准 JSON")

    try:
        args = json.loads(raw, object_pairs_hook=object_pairs, parse_constant=invalid_constant)
    except (ValueError, RecursionError):
        raise ValueError("工具参数须为字段唯一的 JSON 对象") from None
    if not isinstance(args, dict):
        raise ValueError("工具参数须为 JSON 对象")
    return args


def validate_arguments(name: str, args: dict) -> None:
    if name not in TOOLS:
        raise ValueError("未知工具")
    _, properties, required = TOOLS[name]
    if any(key not in properties for key in args) or any(key not in args for key in required):
        raise ValueError("工具参数字段缺失或包含未知字段")
    for key, value in args.items():
        rule = properties[key]
        if rule["type"] == "integer":
            if type(value) is not int or value < rule["minimum"] or value > rule.get("maximum", value):
                raise ValueError(f"{key} 超出允许的整数范围")
        elif type(value) is not str or (key == "query" and not value.strip()):
            raise ValueError(f"{key} 须为非空字符串")
        elif "enum" in rule and value not in rule["enum"]:
            raise ValueError(f"{key} 不是有效的阶段标识")
    if name in ("search_work", "read_passage"):
        stage, chapter = args.get("stage"), args.get("chapter")
        if chapter is not None and stage not in ("chapters", None):
            raise ValueError("chapter 只能用于正文")
        if name == "read_passage" and stage == "chapters" and chapter is None:
            raise ValueError("读取正文片段时须指定 chapter")


@dataclass(frozen=True)
class ToolResult:
    data: dict
    sources: tuple[DiscussionSource, ...] = ()
    search: SearchProgress | None = None


def tool_action(name: str, args: dict) -> str:
    """只用校验过的范围生成中文动作。搜索词、原文和协议字段不进入进度。"""
    if name == "get_work_overview":
        return "查看作品目录"
    if name == "read_material":
        return "查阅" + SOURCE_LABELS[args["stage"]]
    chapter = args.get("chapter")
    if name == "read_chapter":
        return f"查阅第 {chapter} 章正文"
    if name == "read_chapter_plan":
        return f"查看第 {chapter} 章规划"
    scope = f"第 {chapter} 章正文" if chapter else SOURCE_LABELS.get(args.get("stage"), "作品内容")
    if name == "search_work":
        return "搜索" + scope
    if name == "read_passage":
        first, last = args["first_line"], args["last_line"]
        lines = str(first) if first == last else f"{first}–{last}"
        return f"读取{scope}第 {lines} 行"
    return "查阅作品"


def _source(source: DiscussionSource) -> dict:
    data = asdict(source)
    data.pop("chapter_id")
    return {**data, "label": source.label}


def _passages(parts: tuple[tuple[DiscussionSource, str], ...]) -> ToolResult:
    return ToolResult(
        {"passages": [{"source": _source(source), "text": text} for source, text in parts]},
        tuple(source for source, _ in parts),
    )


def _search(snapshot: DiscussionSnapshot, args: dict, token: CancelToken,
            on_progress: Callable[[SearchProgress], None] | None = None) -> ToolResult:
    query = args["query"]
    pattern = re.compile(re.escape(query), re.IGNORECASE)
    limit, offset = args.get("limit", 20), args.get("offset", 0)
    chapter = args.get("chapter")
    stage = args.get("stage", "chapters" if chapter is not None else None)
    if chapter is not None:
        snapshot.document("chapters", chapter)
    matches = []
    sources = []
    documents = hits = paragraphs = 0

    def counts() -> SearchProgress:
        return SearchProgress(documents, hits, paragraphs, len(matches))
    for doc in snapshot.documents:
        token.raise_if_cancelled()
        if (stage is not None and doc.stage != stage) or (chapter is not None and doc.chapter != chapter):
            continue
        if not doc.text:
            continue
        spans = None
        previous = None
        for match in pattern.finditer(doc.text):
            token.raise_if_cancelled()
            hits += 1
            if spans is None:
                spans = doc.paragraphs()
            first = bisect_right(spans, match.start(), key=itemgetter(0)) - 1
            last = bisect_right(spans, match.end() - 1, key=itemgetter(0)) - 1
            start = spans[first][0] if first >= 0 else match.start()
            end = max(match.end(), spans[last][1]) if last >= 0 else match.end()
            if (start, end) != previous:
                previous = start, end
                paragraphs += 1
                if offset < paragraphs <= offset + limit:
                    source = doc.source(start, end)
                    matches.append({"source": _source(source), "text": doc.text[start:end].rstrip("\r\n")})
                    sources.append(source)
            if on_progress and hits % 20 == 0:
                on_progress(counts())
        documents += 1
        if on_progress:
            on_progress(counts())
    token.raise_if_cancelled()
    more = offset + limit if paragraphs > offset + limit else None
    return ToolResult({"matches": matches, "next_offset": more}, tuple(sources), counts())


def run_tool(snapshot: DiscussionSnapshot, name: str, args: dict, token: CancelToken, *,
             on_progress: Callable[[SearchProgress], None] | None = None) -> ToolResult:
    token.raise_if_cancelled()
    validate_arguments(name, args)
    _ensure_allowed(snapshot, name, args)
    if name == "get_work_overview":
        current = snapshot.document(snapshot.stage, snapshot.chapter)
        return ToolResult({"current": current.location.label, "directory": snapshot.directory()})
    if name == "search_work":
        return _search(snapshot, args, token, on_progress)
    if name == "read_chapter_plan":
        return _passages(snapshot.outline(args["chapter"]))
    stage = "chapters" if name == "read_chapter" else args["stage"]
    doc = snapshot.document(stage, args.get("chapter"))
    if not doc.text.strip():
        raise ValueError(f"{doc.location.label}暂无内容")
    if name == "read_passage":
        return _passages((doc.passage(args["first_line"], args["last_line"]),))
    return _passages(((doc.source(0, len(doc.text)), doc.text),))
