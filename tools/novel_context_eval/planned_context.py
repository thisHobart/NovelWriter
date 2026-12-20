"""实验性 AI 材料规划流程。

AI 只选择材料位置，原文始终由程序从 DiscussionSnapshot 读取。
该模块不接入桌面讨论流程。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import subprocess
from dataclasses import asdict, replace
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from time import perf_counter

from core.common import api_providers as api
from core.common.cancellation import CancelToken
from core.generation import discussion, text_model
from core.generation.discussion_context import DiscussionContext, build_context
from core.generation.discussion_tools import run_tool
from core.generation.novel import Message
from tools.novel_context_eval.cases import CASES, prepare

ROOT = Path(__file__).resolve().parents[2]

PLANNER_RULES = """你只负责选择回答问题所需的作品材料，不回答作者的问题。
只能从给出的材料索引中选择。请返回 JSON，不要使用 Markdown。
格式必须是：
{"selections":[{"stage":"chapters|parameters|world|characters|outline|scenes|chapters",
"chapter":整数或null,"first_line":整数,"last_line":整数,"reason":"用途","priority":整数}],
"need_more":false}
chapter 只用于正文。优先选择最小的必要范围，避免重复选择同一段。
如果已有索引不足以判断，need_more 设为 true，selections 可以为空。
"""


def digest(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def _terms(text: str) -> set[str]:
    words = set(re.findall(r"[A-Za-z0-9_]+", text.lower()))
    cjk = re.findall(r"[\u3400-\u9fff]", text)
    words.update(a + b for a, b in zip(cjk, cjk[1:]))
    return words


def material_index(snapshot, question: str) -> str:
    """先用轻量词项重叠缩小候选，再交给 AI 选择。

    这是实验保护措施，避免规划请求本身塞入整部作品。
    """
    terms = _terms(question)
    current = (snapshot.stage, snapshot.chapter)
    rows = []
    for doc in snapshot.documents:
        for first, last in doc.paragraphs():
            source = doc.source(first, last)
            text = doc.text[first:last].strip()
            if text:
                overlap = len(terms & _terms(text))
                rows.append((overlap, source.stage == current[0] and source.chapter == current[1], {
                    "stage": source.stage,
                    "chapter": source.chapter,
                    "first_line": source.first_line,
                    "last_line": source.last_line,
                    "text": text,
                }))
    groups = {}
    for row in rows:
        key = (row[2]["stage"], row[2]["chapter"])
        groups.setdefault(key, []).append(row)
    selected = []
    for group in groups.values():
        selected.extend(group[:4])
    rows.sort(key=lambda row: (row[1], row[0]), reverse=True)
    # 每章保留原文开头的少量段落，再加入全局高相关段落，避免跨章节链路被词面排序截断。
    selected.extend(rows[:120])
    unique = {}
    for row in selected:
        item = row[2]
        key = (item["stage"], item["chapter"], item["first_line"], item["last_line"])
        unique[key] = row
    # 先保留每章代表段落，再加入全局相关段落。不能在这里按总数截断，
    # 否则后面的章节会在规划前被整体丢弃。
    selected = list(unique.values())
    return json.dumps([row[2] for row in selected], ensure_ascii=False)


def parse_plan(text: str) -> dict:
    value = text.strip()
    if value.startswith("```"):
        value = value.split("\n", 1)[1].rsplit("```", 1)[0]
    try:
        plan = json.loads(value)
    except json.JSONDecodeError:
        start, end = value.find("{"), value.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("AI 材料规划不是有效 JSON") from None
        plan = json.loads(value[start:end + 1])
    if not isinstance(plan, dict) or not isinstance(plan.get("selections", []), list):
        raise ValueError("AI 材料规划缺少 selections 数组")
    return plan


def read_selections(snapshot, plan: dict):
    selected = []
    seen = set()
    for item in plan.get("selections", []):
        if not isinstance(item, dict):
            continue
        stage, chapter = item.get("stage"), item.get("chapter")
        first, last = item.get("first_line"), item.get("last_line")
        if not isinstance(stage, str) or not isinstance(first, int) or not isinstance(last, int):
            continue
        try:
            doc = snapshot.document(stage, chapter)
            source, text = doc.passage(first, last)
        except (ValueError, TypeError):
            continue
        key = (source.stage, source.chapter, source.first_line, source.last_line)
        if key in seen:
            continue
        seen.add(key)
        selected.append((source, text, str(item.get("reason", "")), item.get("priority", 999)))
    return sorted(selected, key=lambda row: (row[3] if isinstance(row[3], int) else 999, row[0].label))


def planner_messages(snapshot, session) -> tuple[Message, ...]:
    return (
        Message("system", PLANNER_RULES),
        Message("user", "【作者的问题】\n" + session.draft +
                "\n\n【当前讨论对象】\n" + snapshot.document(snapshot.stage, snapshot.chapter).location.label +
                "\n\n【材料候选索引】\n" + material_index(snapshot, session.draft)),
    )


STAGED_PLANNER_RULES = """你只负责制定首轮查阅计划，不回答作者的问题。
请返回 JSON，不要使用 Markdown。格式是：
{"queries":["连续原文关键词"],"reason":"为什么先查这些词"}
关键词应直接来自作者问题、引用或当前材料，最多 4 个，避免过于常见的单字。
后续查阅会根据搜索结果继续进行。
"""


def staged_planner_messages(snapshot, session) -> tuple[Message, ...]:
    current = snapshot.document(snapshot.stage, snapshot.chapter).location.label
    return (
        Message("system", STAGED_PLANNER_RULES),
        Message("user", "【作者的问题】\n" + session.draft +
                "\n\n【当前讨论对象】\n" + current +
                "\n\n【作品目录】\n" + snapshot.directory()),
    )


def parse_queries(text: str) -> list[str]:
    plan = parse_plan(text)
    queries = plan.get("queries", [])
    if not isinstance(queries, list):
        raise ValueError("AI 首轮查阅计划缺少 queries 数组")
    return list(dict.fromkeys(query.strip() for query in queries[:4]
                             if isinstance(query, str) and query.strip()))


def staged_retrieval(snapshot, queries: list[str]):
    selected = []
    seen = set()
    executed_queries = []

    def search(query: str):
        result = run_tool(snapshot, "search_work", {"query": query, "limit": 20}, CancelToken())
        executed_queries.append(query)
        return result

    for query in queries:
        result = search(query)
        if not result.data.get("matches"):
            # 规划模型常返回自然短语，而搜索工具需要连续原文关键词。
            # 仅在整句无命中时拆成二字词，避免扩大正常查询的结果集。
            for term in sorted(_terms(query), key=lambda value: (-len(value), value)):
                if len(term) >= 2 and term != query:
                    result = search(term)
                    if result.data.get("matches"):
                        break
        for item, source in zip(result.data.get("matches", []), result.sources):
            key = (source.stage, source.chapter, source.first_line, source.last_line)
            if key not in seen:
                seen.add(key)
                selected.append((source, item["text"], f"首轮搜索：{query}", 1))
    return selected, executed_queries


def append_selected(context: DiscussionContext, selected) -> DiscussionContext:
    if not selected:
        return context
    additions = ["【AI 规划后由程序读取的原文】"]
    for source, text, reason, _ in selected:
        additions.append(f"【{source.label}】\n{text}\n【材料用途】{reason}")
    user = context.messages[-1]
    messages = (*context.messages[:-1], replace(user, content=user.content + "\n\n" + "\n\n".join(additions)))
    return replace(context, messages=messages, allow_tools=True)


def run_case(name: str, config: api.APIConfig, strategy: str = "paragraph"):
    case = CASES[name]
    snapshot, session = prepare(case)
    planner_input = (planner_messages(snapshot, session) if strategy == "paragraph"
                     else staged_planner_messages(snapshot, session))
    plan_reply = text_model.complete(config, planner_input, CancelToken())
    plan = parse_plan(plan_reply.text)
    if strategy == "paragraph":
        selected = read_selections(snapshot, plan)
        executed_queries = []
    else:
        selected, executed_queries = staged_retrieval(snapshot, parse_queries(plan_reply.text))
    # AI 直接生成流程固定开启查阅工具，不读取右侧讨论区的开关状态。
    context = append_selected(build_context(snapshot, session, allow_tools=True), selected)
    started = perf_counter()
    result = discussion.discuss(config, context, CancelToken(),
                                policy=discussion.DIRECT_CONTEXT_TOOL_POLICY)
    elapsed = round(perf_counter() - started, 3)
    return {
        "case": name,
        "strategy": strategy,
        "executed_queries": executed_queries,
        "fixture": digest([asdict(snapshot), asdict(session), case.tools]),
        "planner": {"text": plan_reply.text, "usage": asdict(plan_reply.request.usage),
                    "estimate": plan_reply.request.estimated_total},
        "plan": plan,
        "selected": [{"source": source.label, "text": text, "reason": reason}
                     for source, text, reason, _ in selected],
        "answer": result.text,
        "error": result.error,
        "notice": result.notice,
        "seconds": elapsed,
        "answer_trace": asdict(result.trace),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append", choices=CASES, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--strategy", choices=("paragraph", "staged"), default="paragraph")
    args = parser.parse_args()
    config = api.get_config(api.DEFAULT_API_MODEL)
    args.output.mkdir(parents=True, exist_ok=False)
    run = {"commit": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain")),
           "started": datetime.now(timezone.utc).isoformat(), "cases": args.case,
           "planner": args.strategy, "tool_policy": "always_on"}
    print(run, flush=True)
    for name in args.case:
        record = {"run": run, **run_case(name, config, args.strategy)}
        path = args.output / f"{name}.json"
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(name, "planned", len(record["selected"]), "selected", flush=True)


if __name__ == "__main__":
    main()
