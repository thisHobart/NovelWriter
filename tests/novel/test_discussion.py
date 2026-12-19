"""验收快照隔离、查阅协议与完整讨论的持久化。"""
import json
from copy import deepcopy
from dataclasses import asdict

import httpx
import pytest
from openai import AsyncOpenAI

from core.common import api_providers as api
from core.common.cancellation import CancelToken
from core.generation import discussion
from core.generation.discussion_context import DiscussionSnapshot, build_context
from core.generation.discussion_tools import run_tool
from core.generation.novel import (
    Conversation,
    DiscussionSource,
    DiscussionTurn,
    Message,
    Novel,
    RequestRecord,
    Usage,
)
from core.generation.novel_store import FILENAME, ProjectFile
from core.generation.writing import chapter_plan

CONFIG = api.APIConfig("hosted-llm", "https://example.invalid/v1", "writer", "private-test-key")


@pytest.fixture
def books():
    saved = Novel(chapters={1: "退票\r\n沈宁走回渡口。\r\n灯灭了。\r\n", 2: "她朝渡口喊。"})
    saved.parameters["idea"] = "归船"
    saved.texts["world"] = "只有渡口能退票。"
    saved.texts["scenes"] = ("全书说明\r\n## 第 1 章 退票\r\n找值班人。\r\n## 第 2 章 归船\r\n归船。\r\n"
                            "【第 1 章场景】\r\n在灯灭前停下。")
    edit = deepcopy(saved)
    edit.chapters[1] = "退票\r\n沈宁走回渡口。\r\n灯亮了。\r\n"
    return saved, edit


@pytest.mark.parametrize("allow_tools", [False, True])
def test_discussion_keeps_intent_and_quote_context_in_both_modes(books, allow_tools):
    saved, edit = books
    session = Conversation(messages=[Message("user", "上一个问题"), Message("assistant", "建议改叫江岸")],
                           draft="现在呢？", quote="正文创作\n灯亮了。")
    edit.conversations.append(Conversation(draft="另一会话私稿"))
    snapshot = DiscussionSnapshot.copy(edit, saved, "chapters", 1)
    context = build_context(snapshot, session, allow_tools=allow_tools)
    edit.chapters[1] = "发送后替换"
    edit.texts["world"] = "发送后规则"
    session.draft = "发送后问题"
    assert context.messages[1:-1] == tuple(session.messages)
    assert context.question == "现在呢？"
    current = context.messages[-1].content
    assert all(text in current for text in ("作品材料目录", "第 1 章正文（未保存）", "现在呢？", "创作想法及要求：归船",
                                            "第 1 章正文 · 第 3 行（未保存）", "沈宁走回渡口"))
    assert current.count("灯亮了") == 1
    assert ("找值班人" in current) == (not allow_tools)
    assert ("在灯灭前停下" in current) == (not allow_tools)
    assert all(text not in current for text in (
        "她朝渡口喊", "只有渡口", "另一会话私稿", "发送后",
    ))
    assert "灯亮了" in snapshot.document("chapters", 1).text
    blank = build_context(snapshot, Conversation(), allow_tools=False, preview=True)
    assert "【作者的问题】" not in blank.messages[-1].content
    assert all(text in blank.messages[-1].content for text in (
        "归船", "找值班人", "在灯灭前停下", "沈宁走回渡口", "灯亮了",
    ))
    with pytest.raises(ValueError, match="问题"):
        build_context(snapshot, Conversation(), allow_tools=False)


def test_discussion_omits_unlimited_genre_but_keeps_other_parameters():
    book = Novel()
    book.parameters["idea"] = "归船"
    context = build_context(DiscussionSnapshot.copy(book, book, "parameters", None),
                            Conversation(draft="检查参数"), allow_tools=False)
    message = context.messages[-1].content
    assert "题材：不限" not in message
    assert all(value in message for value in ("创作想法及要求：归船", "故事篇幅：短篇小说", "基调：自然流畅"))


def test_discussion_marks_filtered_parameter_edit_as_unsaved():
    saved = Novel()
    edit = deepcopy(saved)
    edit.parameters["genre"] = ""
    snapshot = DiscussionSnapshot.copy(edit, saved, "parameters", None)
    assert snapshot.document("parameters").unsaved


def test_discussion_keeps_last_legacy_quote_for_followups(books):
    saved, _ = books
    old_message = Message("user", "【引用选段】\n上一轮的原文\n\n【作者的问题】\n上一轮的问题")
    reply = Message("assistant", "上一轮的回答")
    session = Conversation(messages=[old_message, reply], draft="新问题")
    snapshot = DiscussionSnapshot.copy(saved, saved, "chapters", 1)
    context = build_context(snapshot, session, allow_tools=True)
    assert "上一轮的原文" in context.messages[1].content and "上一轮的问题" in context.messages[1].content
    assert context.messages[2] == reply
    assert session.messages == [old_message, reply]


def test_directory_lists_real_headings_without_code_or_plain_opening_sentences(books):
    saved, edit = books
    edit.texts["world"] = "# 世界\n## 渡船规则\n内容留给工具。\n~~~text\n# 错误标题\n~~~\n### 例外"
    edit.chapters[2] = "第二章　潮起\n这是后续的秘密。"
    edit.chapters[3] = "清晨，雾升起来了。"
    snapshot = DiscussionSnapshot.copy(edit, saved, "world", None)
    text = build_context(snapshot, Conversation(draft="核对规则"), allow_tools=True).messages[-1].content
    assert "第 2 行 · 渡船规则" in text and "第 7 行 · 例外" in text
    assert "第 1 行 · 第二章　潮起" in text and "第 2 章 归船" in text
    assert all(x not in text for x in ("错误标题", "后续的秘密", "清晨", "内容留给工具"))
    assert text.count("创作想法及要求：归船") == 1


def test_search_returns_unique_paragraphs_and_paginates_by_paragraph(books):
    saved, edit = books
    edit.texts["world"] = (
        "## 渡口规则\n渡口只卖纸票，渡口不收现金。\n除非值班员同意。\n\n"
        "- 渡口例外一\n- 渡口例外二\n"
    )
    snapshot = DiscussionSnapshot.copy(edit, saved, "world", None)

    def page(offset, query="渡口"):
        return run_tool(snapshot, "search_work",
                        dict(stage="world", query=query, offset=offset, limit=2), CancelToken())

    first = page(0)
    assert first.data["next_offset"] == 2
    assert [m["text"] for m in first.data["matches"]] == [
        "## 渡口规则", "渡口只卖纸票，渡口不收现金。\n除非值班员同意。"]
    assert [(s.first_line, s.last_line) for s in first.sources] == [(1, 1), (2, 3)]
    second = page(2)
    assert second.data["next_offset"] is None
    assert [m["text"] for m in second.data["matches"]] == ["- 渡口例外一", "- 渡口例外二"]
    assert page(0, "一\n- 渡口").data["matches"][0]["text"] == "- 渡口例外一\n- 渡口例外二"


def test_cross_page_quote_prefers_selected_occurrence_and_validates_it(books, tmp_path):
    saved, edit = books
    edit.chapters[1] = "开头\n答应。\n\n这次呢？\n\n答应。\n\n他点头。\n结尾"
    session = edit.conversations[0]
    session.quote_source = DiscussionSource("chapters", 1, 6, 6, True)
    session.quote = session.quote_source.label + "\n答应。"
    session.draft = "这句话自然吗？"
    project = ProjectFile.new(tmp_path)
    project.save(edit)
    _, reopened = ProjectFile.open(tmp_path)
    assert reopened.conversations[0].quote_source == session.quote_source

    def context():
        return build_context(DiscussionSnapshot.copy(edit, saved, "world", None), session, allow_tools=True)

    result = context()
    text = result.messages[-1].content
    assert result.quote_source == session.quote_source
    assert "这次呢？" in text and "他点头。" in text and text.count("答应。") == 1
    assert "开头" not in text and "结尾" not in text
    assert DiscussionSource("chapters", 1, 4, 8, True) in result.sources
    edit.chapters[1] = "答应。\n不应带入此处\n答应。"
    text = context().messages[-1].content
    assert "无法唯一定位" in text and "不应带入此处" not in text and "答应。" in text


def test_markdown_quote_and_history_retain_positions_without_replaying_all_quotes(books):
    saved, edit = books
    edit.texts["characters"] = "# 沈宁\n- **目标：**回家\n- **阻力**：雨大\n- 后面的秘密"
    session = Conversation(quote="人物设计（未保存）\n目标：回家", draft="这个目标呢？")
    snapshot = DiscussionSnapshot.copy(edit, saved, "characters", None)
    result = build_context(snapshot, session, allow_tools=True)
    assert result.quote_source == DiscussionSource("characters", None, 2, 2, True)
    assert "雨大" in result.messages[-1].content and "后面的秘密" not in result.messages[-1].content
    session.turns.append(DiscussionTurn(0, "characters", None, session.quote, result.sources, result.quote_source))
    session.messages.extend([Message("user", session.draft), Message("assistant", "可以。")])
    session.quote = ""
    session.draft = "那上一句呢？"
    history = build_context(snapshot, session, allow_tools=True).messages[1].content
    assert "目标：回家" in history and "人物设计 · 第 2 行" in history
    session.messages.extend([Message("user", session.draft), Message("assistant", "继续。")])
    earlier = build_context(snapshot, session, allow_tools=True).messages[1].content
    assert "目标：回家" not in earlier and "人物设计 · 第 2 行" in earlier


def test_six_tools_resolve_full_text_and_positions(books):
    saved, edit = books
    snapshot = DiscussionSnapshot.copy(edit, saved, "chapters", 1)

    def read(name, **args):
        return run_tool(snapshot, name, args, CancelToken())

    assert "第 1 章正文（未保存）" in read("get_work_overview").data["directory"]
    assert read("read_material", stage="world").data["passages"][0]["text"] == saved.texts["world"]
    assert read("read_chapter", chapter=1).data["passages"][0]["text"] == edit.chapters[1]
    plan = read("read_chapter_plan", chapter=1)
    assert "".join(p["text"] for p in plan.data["passages"]) == chapter_plan(edit.texts["scenes"], 1)
    assert [(p.first_line, p.last_line) for p in plan.sources] == [(1, 1), (2, 3), (6, 7)]
    first = read("search_work", query="渡口", limit=2)
    assert [(s.stage, s.chapter) for s in first.sources] == [("world", None), ("chapters", 1)]
    assert first.data["next_offset"] == 2
    last = read("search_work", query="渡口", offset=2)
    assert [(s.stage, s.chapter) for s in last.sources] == [("chapters", 2)]
    assert last.data["next_offset"] is None
    passage = read("read_passage", stage="chapters", chapter=1, first_line=2, last_line=3)
    assert passage.data["passages"][0]["text"] == "沈宁走回渡口。\r\n灯亮了。\r\n"
    assert passage.sources[0].label == "第 1 章正文 · 第 2–3 行（未保存）"
    for name, args in (
        ("read_material", {"stage": "../other"}),
        ("read_material", {"stage": "world", "path": "secret.txt"}),
        ("read_chapter", {"chapter": True}),
        ("read_chapter", {"chapter": 99}),
        ("read_chapter_plan", {"chapter": 99}),
        ("read_passage", {"stage": "chapters", "first_line": 1, "last_line": 2}),
        ("read_passage", {"stage": "world", "first_line": 2, "last_line": 1}),
        ("search_work", {"query": " ", "limit": 2}),
        ("search_work", {"query": "渡口", "chapter": 1, "stage": "world"}),
        ("write_chapter", {"chapter": 1, "text": "不可写"}),
    ):
        with pytest.raises(ValueError):
            read(name, **args)


def _answer(text=None, *, calls=(), usage=None, reasoning=None):
    message = {"role": "assistant", "content": text}
    if calls:
        message["tool_calls"] = [{"id": id_, "type": "function", "function": {"name": name, "arguments": args}}
                                 for id_, name, args in calls]
    if reasoning:
        message["reasoning_content"] = reasoning
    return httpx.Response(200, json={
        "id": "sample", "created": 1, "model": "writer-v2", "object": "chat.completion",
        "choices": [{"index": 0, "finish_reason": "tool_calls" if calls else "stop", "message": message}],
        "usage": usage,
    })


def _server(monkeypatch, replies):
    requests = []

    async def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        reply = replies[len(requests) - 1]
        return await reply() if callable(reply) else reply

    def client(**kwargs):
        assert kwargs["max_retries"] == 0
        return AsyncOpenAI(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))

    monkeypatch.setattr(api, "AsyncOpenAI", client)
    return requests


def test_multi_call_and_round_http_protocol_no_tool_replay_in_new_turn(books, monkeypatch, tmp_path):
    saved, edit = books
    requests = _server(monkeypatch, [
        _answer(calls=(("a", "read_material", '{"stage":"world"}'), ("b", "search_work", '{"query":"渡口"}')),
                usage={"total_tokens": 31}, reasoning="internal secret chain"),
        _answer(calls=(("c", "read_passage", '{"stage":"chapters","chapter":1,"first_line":2,"last_line":3}'),)),
        _answer("灯亮了，见第 1 章第 3 行。", usage={"prompt_tokens": 30, "completion_tokens": 10}),
    ])
    old_request = RequestRecord((Message("user", "生成素材"),), CONFIG.provider, CONFIG.model, "", Usage(1, 2), "stop")
    edit.record("world", old_request)
    session = edit.conversations[0]
    session.draft, session.quote = "核对渡口及灯光", "正文创作\n灯亮了。"
    context = build_context(DiscussionSnapshot.copy(edit, saved, "parameters", None), session, allow_tools=True)
    events = []
    result = discussion.discuss(CONFIG, context, CancelToken(), lambda text, _: events.append(text))
    assert not result.error and "灯亮了" in result.text and len(requests) == 3
    assert "正在搜索相关内容…" in events and "正在思考中…" in events
    assert all(len(r["tools"]) == 6 and "max_tokens" not in r for r in requests)
    assert requests[0]["messages"] == [asdict(m) for m in context.messages]
    assert "只有渡口能退票。" not in str(requests[0]["messages"])
    assert [m["role"] for m in requests[1]["messages"]] == ["system", "user", "assistant", "tool", "tool"]
    calls = requests[1]["messages"][-3]
    assert calls["reasoning_content"] == "internal secret chain"
    assert [call["id"] for call in calls["tool_calls"]] == ["a", "b"]
    assert [m["tool_call_id"] for m in requests[1]["messages"][-2:]] == ["a", "b"]
    assert "只有渡口能退票。" in requests[1]["messages"][-2]["content"]
    assert "灯亮了" in requests[2]["messages"][-1]["content"]
    assert result.trace.rounds[1].usage.actual is None and result.trace.rounds[1].estimated_total > 0
    assert "接口 Token 合计 71" in result.trace.usage_label() and "1 次估算" in result.trace.usage_label()

    session.turns.append(DiscussionTurn(0, "parameters", None, context.quote, result.sources))
    session.messages.extend((Message("user", context.question), Message("assistant", result.text)))
    session.quote, session.draft = "", "为什么？"
    edit.record_discussion(result.trace, complete=True)
    project = ProjectFile.new(tmp_path)
    project.save(edit)
    assert edit.requests == {"world": old_request} and edit.total_tokens == 74 and edit.missing_usage == 1
    stored = (tmp_path / FILENAME).read_text(encoding="utf-8")
    assert all(secret not in stored for secret in (CONFIG.api_key, CONFIG.base_url, "internal secret chain"))
    reopened = ProjectFile.open(tmp_path)[1]
    assert reopened == edit
    rendered = discussion.trace_text(reopened.last_discussion)
    assert "tool_call_id=a" in rendered and "灯亮了" in rendered and "内部推理" not in rendered
    followup = build_context(DiscussionSnapshot.copy(edit, edit, "world", None),
                             reopened.conversations[0], allow_tools=False)
    assert not followup.allow_tools and len(followup.messages) == 4
    assert "核对渡口及灯光" in followup.messages[1].content
    assert "灯亮了" in followup.messages[1].content and "read_passage" not in str(followup.messages)
    assert reopened.conversations[0].turns[0].quote == context.quote


def test_strict_arguments_then_repeated_calls_stop_without_another_request(monkeypatch):
    tool = ("read_material", '{"stage":"world","stage":"chapters"}')
    requests = _server(monkeypatch, [_answer(calls=(("a", *tool),)), _answer(calls=(("b", *tool),))])
    work = Novel()
    context = build_context(DiscussionSnapshot.copy(work, work, "parameters", None),
                            Conversation(draft="规则？"), allow_tools=True)
    result = discussion.discuss(CONFIG, context, CancelToken())
    assert len(requests) == 2 and "反复" in result.error and not result.text
    assert "字段唯一" in requests[1]["messages"][-1]["content"]
    assert not any(call.executed for reply in result.trace.rounds for call in reply.calls)


@pytest.mark.parametrize("tools", [False, True])
def test_tool_rejection_or_plain_discussion_does_not_retry(monkeypatch, tools):
    response = httpx.Response(400, json={"error": {"message": f"Tools not supported {CONFIG.api_key}"}})
    requests = _server(monkeypatch, [response if tools else _answer("普通回复")])
    work = Novel()
    context = build_context(DiscussionSnapshot.copy(work, work, "parameters", None),
                            Conversation(draft="聊小说"), allow_tools=tools)
    result = discussion.discuss(CONFIG, context, CancelToken())
    assert len(requests) == 1 and ("tools" in requests[0]) == tools and result.trace.attempted == 1
    if tools:
        assert "不支持作品查阅工具" in result.error and CONFIG.api_key not in result.error
    else:
        assert result.text == "普通回复" and not result.error


def test_loop_limit_and_cancel_before_followup(monkeypatch):
    monkeypatch.setattr(discussion, "MAX_TOOL_ROUNDS", 1)
    replies = [
        _answer(calls=(("a", "get_work_overview", "{}"),)),
        _answer(calls=(("b", "read_material", '{"stage":"world"}'),)),
    ]
    requests = _server(monkeypatch, replies)
    work = Novel()
    context = build_context(DiscussionSnapshot.copy(work, work, "parameters", None),
                            Conversation(draft="规则？"), allow_tools=True)
    result = discussion.discuss(CONFIG, context, CancelToken())
    assert len(requests) == 2 and "轮数上限" in result.error
    assert result.trace.rounds[0].calls[0].executed and not result.trace.rounds[1].calls[0].executed
    requests.clear()
    token = CancelToken()

    def cancel_after_read(text, _):
        if text.startswith(("正在查阅", "正在查看", "正在阅读", "正在搜索", "正在读取")):
            token.cancel()

    result = discussion.discuss(CONFIG, context, token, cancel_after_read)
    assert result.cancelled and len(requests) == 1 and result.trace.rounds[0].calls[0].executed
