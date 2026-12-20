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
from core.generation.discussion_tools import run_tool, tool_action, validate_arguments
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

CONFIG = api.APIConfig("hosted-llm", "https://example.invalid/v1", "writer", "private-test-key", "chat")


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


@pytest.mark.parametrize("name,args,action", [
    ("get_work_overview", {}, "查看作品目录"),
    ("read_material", {"stage": "world"}, "查阅世界设定"),
    ("read_material", {"stage": "prose_style"}, "查阅正文文笔风格"),
    ("read_material", {"stage": "characters"}, "查阅人物设计"),
    ("read_chapter", {"chapter": 3}, "查阅第 3 章正文"),
    ("read_chapter_plan", {"chapter": 5}, "查看第 5 章规划"),
    ("search_work", {"query": "私密搜索词"}, "搜索作品内容"),
    ("search_work", {"query": "私密搜索词", "stage": "structure"}, "搜索故事结构"),
    ("search_work", {"query": "私密搜索词", "chapter": 4}, "搜索第 4 章正文"),
    ("read_passage", {"stage": "scenes", "first_line": 8, "last_line": 8}, "读取场景规划第 8 行"),
    ("read_passage", {"stage": "chapters", "chapter": 11, "first_line": 5, "last_line": 9},
     "读取第 11 章正文第 5–9 行"),
])
def test_lookup_progress_names_only_the_action_and_scope(name, args, action):
    validate_arguments(name, args)
    assert tool_action(name, args) == action


def test_lookup_progress_distinguishes_empty_results_and_skipped_calls(books, monkeypatch):
    saved, edit = books
    requests = _server(monkeypatch, [
        _answer(calls=(("a", "search_work", '{"query":"私密搜索词"}'),
                       ("b", "read_chapter", '{"chapter":99}'),
                       ("c", "read_chapter", '{"chapter":99}'),
                       ("d", "unknown_tool", '{"query":"私密搜索词"}'))),
        _answer("没有找到依据。"),
    ])
    context = build_context(DiscussionSnapshot.copy(edit, saved, "parameters", None),
                            Conversation(draft="找到线索了吗？"), allow_tools=True)
    events, results = [], []
    result = discussion.discuss(CONFIG, context, CancelToken(), lambda text, _: events.append(text),
                                on_lookup=results.append)
    assert len(requests) == 2 and not result.error
    assert results == ["已搜索作品内容 · 未找到匹配内容", "查阅第 99 章正文未成功",
                       "查阅第 99 章正文 · 已跳过重复查阅", "查阅请求无效，未执行"]
    assert events.count("正在查阅第 99 章正文…") == 1
    assert all(s not in str(events + results) for s in
               ("私密搜索词", "unknown_tool", "read_chapter", "search_work", "query", CONFIG.api_key))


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
    result = discussion.discuss(CONFIG, context, CancelToken(), lambda text, _: events.append(text),
                                on_lookup=events.append)
    assert not result.error and "灯亮了" in result.text and len(requests) == 3
    assert events == [
        "正在思考，判断是否需要查阅…", "正在查阅世界设定…", "已查阅世界设定",
        "正在搜索作品内容…", "已搜索作品内容 · 找到 3 处",
        "正在结合查阅结果继续思考…", "正在读取第 1 章正文第 2–3 行…",
        "已读取第 1 章正文第 2–3 行", "正在结合查阅结果继续思考…", "正在整理最终回答…",
    ]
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
    followup = build_context(DiscussionSnapshot.copy(edit, edit, "world", None),
                             reopened.conversations[0], allow_tools=False)
    assert not followup.allow_tools and len(followup.messages) == 4
    assert "核对渡口及灯光" in followup.messages[1].content
    assert "灯亮了" in followup.messages[1].content and "read_passage" not in str(followup.messages)
    assert reopened.conversations[0].turns[0].quote == context.quote


def test_responses_discussion_sends_multiple_results_by_call_id_and_reports_chinese_actions(books, monkeypatch):
    saved, edit = books
    config = api.APIConfig(CONFIG.provider, CONFIG.base_url, CONFIG.model, CONFIG.api_key)
    context = build_context(DiscussionSnapshot.copy(edit, saved, "parameters", None),
                            Conversation(draft="核对第一章和世界规则"), allow_tools=True)
    calls = [
        {"type": "function_call", "call_id": "call-a", "name": "read_material",
         "arguments": '{"stage":"world"}'},
        {"type": "function_call", "call_id": "call-b", "name": "read_chapter",
         "arguments": '{"chapter":1}'},
    ]
    requests = _server(monkeypatch, [
        httpx.Response(200, json={
            "id": "r1", "object": "response", "status": "completed", "model": "writer",
            "output": [{"type": "reasoning", "summary": []},
                       *[dict(call, id=f"fc-{i}") for i, call in enumerate(calls)]],
            "usage": {"total_tokens": 11},
        }),
        httpx.Response(200, json={
            "id": "r2", "object": "response", "status": "completed", "model": "writer",
            "output": [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": "渡口可以退票。"},
                {"type": "output_text", "text": "第一章灯亮了。"},
            ]}],
            "usage": {"input_tokens": 20, "output_tokens": 10},
        }),
    ])
    actions = []
    result = discussion.discuss(config, context, CancelToken(), on_lookup=actions.append)
    assert not result.error and result.text == "渡口可以退票。第一章灯亮了。"
    assert actions == ["已查阅世界设定", "已查阅第 1 章正文"]
    assert [reply.usage.actual for reply in result.trace.rounds] == [11, 30]
    assert len(requests) == 2
    assert all(r["store"] is False and "messages" not in r and "stream" not in r for r in requests)
    search = next(t for t in requests[0]["tools"] if t["name"] == "search_work")
    assert search["strict"] is False and search["parameters"]["required"] == ["query"]
    sent = requests[1]["input"]
    assert sent[:-4] == requests[0]["input"] and sent[-4:-2] == calls
    assert [(m["type"], m["call_id"]) for m in sent[-2:]] == [
        ("function_call_output", "call-a"), ("function_call_output", "call-b"),
    ]
    assert "只有渡口能退票。" in sent[-2]["output"] and "灯亮了" in sent[-1]["output"]


def test_incomplete_responses_tool_call_never_reads_the_work(books, monkeypatch):
    saved, edit = books
    config = api.APIConfig(CONFIG.provider, CONFIG.base_url, CONFIG.model, CONFIG.api_key)
    context = build_context(DiscussionSnapshot.copy(edit, saved, "parameters", None),
                            Conversation(draft="查看第一章"), allow_tools=True)
    requests = _server(monkeypatch, [httpx.Response(200, json={
        "id": "r1", "object": "response", "model": "writer", "status": "incomplete",
        "incomplete_details": {"reason": "max_output_tokens"},
        "output": [{"type": "function_call", "name": "read_chapter", "call_id": "a",
                    "arguments": '{"chapter":1}'}],
    })])
    actions = []
    result = discussion.discuss(config, context, CancelToken(), on_lookup=actions.append)
    assert "截断" in result.error and not actions and len(requests) == 1
    assert not result.trace.rounds[0].calls[0].executed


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

    def cancel_before_read(text, _):
        if text == "正在查看作品目录…":
            token.cancel()

    result = discussion.discuss(CONFIG, context, token, cancel_before_read)
    assert result.cancelled and len(requests) == 1 and not result.trace.rounds[0].calls[0].executed
    requests.clear()
    token.reset()
    result = discussion.discuss(CONFIG, context, token, on_lookup=lambda _: token.cancel())
    assert result.cancelled and len(requests) == 1 and result.trace.rounds[0].calls[0].executed


ACCESS = json.dumps({
    "type": "request_work_access", "answer": "她走回了渡口。", "missing": "能否退票",
    "materials": "世界设定", "reason": "需核对退票规则。",
}, ensure_ascii=False)


def _without_tools(books):
    saved, edit = books
    session = Conversation(draft="在这里能退票吗？", quote="正文创作\n灯亮了。")
    return build_context(DiscussionSnapshot.copy(edit, saved, "chapters", 1), session, allow_tools=False)


def test_authorized_lookup_uses_original_context_and_trace(books, monkeypatch, tmp_path):
    _, book = books
    context = _without_tools(books)
    requests = _server(monkeypatch, [
        _answer(ACCESS, usage={"total_tokens": 11}),
        _answer(calls=(("lookup", "read_material", '{"stage":"world"}'),)),
        _answer("可以，只有渡口能退票。", usage={"total_tokens": 27}),
    ])
    first = discussion.discuss(CONFIG, context, CancelToken())
    assert first.access_request.materials == "世界设定" and not first.text
    assert len(requests) == 1 and "tools" not in requests[0]
    assert "request_work_access" in requests[0]["messages"][0]["content"]
    assert "只有渡口能退票。" not in str(requests[0])
    book.record_discussion(first.trace, complete=False)
    book.texts["world"] = "发送后改为不能退票。"
    book.chapters[1] = "发送后改稿。"
    final = discussion.continue_with_tools(CONFIG, first, CancelToken())
    with pytest.raises(ValueError, match="已处理"):
        discussion.continue_with_tools(CONFIG, first, CancelToken())
    assert final.text == "可以，只有渡口能退票。" and not final.access_request
    assert len(requests) == 3 and final.trace.attempted == 3
    assert final.trace.messages == context.messages and final.trace.tools == "[]"
    assert final.trace.access.decision == "allowed"
    assert requests[1]["messages"][0]["content"] == final.trace.access.system
    assert requests[1]["messages"][1:] == requests[0]["messages"][1:]
    assert requests[1]["tools"] == requests[2]["tools"] == json.loads(final.trace.access.tools)
    assert "request_work_access" not in str(requests[1:])
    assert "只有渡口能退票。" in requests[2]["messages"][-1]["content"]
    assert "发送后" not in str(requests)
    assert set(final.sources) == {*context.sources, DiscussionSource("world", None, 1, 1)}
    book.record_discussion(final.trace, complete=True, counted_rounds=1)
    assert book.total_tokens == 38 and book.missing_usage == 1
    project = ProjectFile.new(tmp_path)
    project.save(book)
    _, reopened = ProjectFile.open(tmp_path)
    assert reopened == book


@pytest.mark.parametrize("cancel", [True, False])
def test_local_access_decisions_do_not_request_again(books, monkeypatch, tmp_path, cancel):
    _, book = books
    requests = _server(monkeypatch, [_answer("```json\n" + ACCESS + "\n```")])
    first = discussion.discuss(CONFIG, _without_tools(books), CancelToken())
    book.record_discussion(first.trace, complete=False)
    final = discussion.resolve_without_tools(first, cancel=cancel)
    book.record_discussion(final.trace, complete=not cancel, counted_rounds=1)
    assert final.cancelled == cancel and not final.access_request
    assert final.trace.attempted == len(requests) == 1 and "tools" not in requests[0]
    assert book.missing_usage == 1 and book.total_tokens == 0
    if cancel:
        assert not final.text and book.last_discussion is None
    else:
        assert "她走回了渡口" in final.text and "能否退票" in final.text
        assert "request_work_access" not in final.text and "建议查阅" not in final.text
        assert book.last_discussion.access.decision == "declined"
        project = ProjectFile.new(tmp_path)
        project.save(book)
        assert ProjectFile.open(tmp_path)[1] == book
    with pytest.raises(ValueError):
        discussion.resolve_without_tools(final, cancel=False)
    with pytest.raises(ValueError, match="已处理"):
        discussion.continue_with_tools(CONFIG, first, CancelToken())


@pytest.mark.parametrize("text", [
    '{"type":"request_work_access","answer":"不清楚"}',
    ACCESS.replace("世界设定", "  "),
    ACCESS.replace('"世界设定"', '["世界设定"]'),
    ACCESS.replace('{"type":', '{"type":"anything","type":'),
    ACCESS[:-2],
    ACCESS[:-1] + ',"allowed":true}',
])
def test_bad_access_response_cannot_authorize(books, monkeypatch, text):
    requests = _server(monkeypatch, [_answer(text, usage={"total_tokens": 9})])
    result = discussion.discuss(CONFIG, _without_tools(books), CancelToken())
    assert result.error and not result.text and result.access_request is None
    assert len(requests) == 1 and "tools" not in requests[0]
    assert result.trace.rounds[0].usage.actual == 9


def test_tool_call_before_decision_never_reads(books, monkeypatch):
    monkeypatch.setattr(discussion, "run_tool", lambda *_: pytest.fail("unexpected read"))
    requests = _server(monkeypatch, [_answer(calls=(("bad", "read_chapter", '{"chapter":2}'),))])
    result = discussion.discuss(CONFIG, _without_tools(books), CancelToken())
    assert len(requests) == 1 and not result.access_request and "已关闭" in result.error
    assert not result.trace.rounds[0].calls[0].executed


@pytest.mark.parametrize("finish", ["length", "content_filter"])
def test_incomplete_response_cannot_ask_for_access(books, monkeypatch, finish):
    data = _answer(ACCESS).json()
    data["choices"][0]["finish_reason"] = finish
    requests = _server(monkeypatch, [httpx.Response(200, json=data)])
    result = discussion.discuss(CONFIG, _without_tools(books), CancelToken())
    assert result.notice and not result.text and not result.access_request
    assert len(requests) == 1 and "tools" not in requests[0]


def test_claim_of_lookup_without_a_read_keeps_limited_answer(books, monkeypatch):
    requests = _server(monkeypatch, [_answer(ACCESS), _answer("已核实，不能退票。")])
    first = discussion.discuss(CONFIG, _without_tools(books), CancelToken())
    final = discussion.continue_with_tools(CONFIG, first, CancelToken())
    assert len(requests) == 2 and "没有取得新的原文依据" in final.notice
    assert "已核实" not in final.text and final.text == first.access_request.limited_answer
    assert final.trace.rounds[-1].text == "已核实，不能退票。"


def test_access_cannot_repeat_or_survive_interruption(books, monkeypatch):
    context = _without_tools(books)
    requests = _server(monkeypatch, [_answer(ACCESS), _answer(ACCESS)])
    first = discussion.discuss(CONFIG, context, CancelToken())
    result = discussion.continue_with_tools(CONFIG, first, CancelToken())
    assert len(requests) == 2 and not result.access_request and result.error
    assert result.trace.attempted == 2
    with pytest.raises(ValueError):
        discussion.continue_with_tools(CONFIG, result, CancelToken())
    requests.clear()
    first = discussion.discuss(CONFIG, context, CancelToken())
    token = CancelToken()
    token.cancel()
    stopped = discussion.continue_with_tools(CONFIG, first, token)
    assert stopped.cancelled and not stopped.access_request
    assert len(requests) == stopped.trace.attempted == 1


def test_history_quote_can_be_rendered_without_authorizing(books, monkeypatch):
    from core.generation.discussion_quote import QUOTE_PLACEHOLDER

    saved, edit = books
    source = DiscussionSource("chapters", 1, 3, 3)
    quote = source.label + "\n灯灭了。"
    session = Conversation(
        messages=[Message("user", "这里呢？"), Message("assistant", "可以。")],
        turns=[DiscussionTurn(0, "chapters", 1, quote, quote_source=source)],
        draft="逐字贴出上轮选段，并核对退票规则。",
    )
    context = build_context(DiscussionSnapshot.copy(edit, saved, "chapters", 2), session, allow_tools=False)
    raw = json.dumps({**json.loads(ACCESS), "answer": "原文如下。\n" + QUOTE_PLACEHOLDER})
    requests = _server(monkeypatch, [_answer(raw)])
    first = discussion.discuss(CONFIG, context, CancelToken())
    result = discussion.resolve_without_tools(first, cancel=False)
    assert len(requests) == 1 and result.trace.rounds[0].text == raw
    assert "灯灭了。" in result.text and "灯亮了。" not in result.text and QUOTE_PLACEHOLDER not in result.text


def test_legacy_discussion_without_access_and_inconsistent_decision(books, monkeypatch, tmp_path):
    _, book = books
    _server(monkeypatch, [_answer("直接回答。")])
    result = discussion.discuss(CONFIG, _without_tools(books), CancelToken())
    book.record_discussion(result.trace, complete=True)
    ProjectFile.new(tmp_path).save(book)
    path = tmp_path / FILENAME
    data = json.loads(path.read_bytes())
    data["last_discussion"].pop("access")
    path.write_bytes(json.dumps(data).encode())
    assert ProjectFile.open(tmp_path)[1] == book
    data["last_discussion"]["access"] = {"decision": "allowed", "system": "确认", "tools": "[{}]"}
    path.write_bytes(json.dumps(data).encode())
    with pytest.raises(ValueError, match="查阅授权"):
        ProjectFile.open(tmp_path)


def test_style_directory_never_exposes_style_text_or_titles(books):
    saved, edit = books
    edit.prose_style = "# 私有文风标题\n第 7 章 独特措辞\n用旧船的气味写时间。"
    snap = DiscussionSnapshot.copy(edit, saved, "parameters", None)
    edit.prose_style = "发送后改稿"
    for enabled in (False, True):
        ctx = build_context(snap, Conversation(draft="人物动机合理吗？"), allow_tools=enabled)
        assert "prose_style · 正文文笔风格（未保存） · 已设置" in ctx.messages[-1].content
        assert all(s not in str(ctx.messages) for s in ("私有文风标题", "独特措辞", "旧船的气味"))
        assert not any(source.stage == "prose_style" for source in ctx.sources)
    assert not run_tool(snap, "search_work", {"query": "独特措辞"}, CancelToken()).sources
    for name, args in (("read_passage", {"first_line": 1, "last_line": 1}), ("search_work", {"query": "独特"})):
        with pytest.raises(ValueError):
            run_tool(snap, name, {"stage": "prose_style", **args}, CancelToken())
    actual = run_tool(snap, "read_material", {"stage": "prose_style"}, CancelToken())
    assert actual.sources == (DiscussionSource("prose_style", None, 1, 3, True),)
    assert "旧船的气味" in actual.data["passages"][0]["text"]
    assert "发送后改稿" not in str(actual.data)


def test_empty_style_requires_no_lookup(books):
    saved, edit = books
    edit.prose_style = " \n"
    snap = DiscussionSnapshot.copy(edit, saved, "world", None)
    assert "正文文笔风格（未保存） · 未设置" in snap.directory()
    for enabled in (False, True):
        ctx = build_context(snap, Conversation(draft="润色正文"), allow_tools=enabled)
        assert "不申请或读取 prose_style" in ctx.messages[0].content
    with pytest.raises(ValueError, match="暂无内容"):
        run_tool(snap, "read_material", {"stage": "prose_style"}, CancelToken())


STYLE_REQUEST = json.dumps(dict(type="request_work_access", answer="暂按现有原文改写。",
                                missing="作品文风", materials="正文文笔风格", reason="保持口吻一致。"))


def test_disabled_style_is_not_offered_or_read_even_with_tools(books, monkeypatch):
    saved, book = books
    book.prose_style = "禁读的私人文风"
    book.prose_style_enabled = False
    snapshot = DiscussionSnapshot.copy(book, saved, "parameters", None)
    session = Conversation(draft="帮我润色上一章。")
    context = build_context(snapshot, session, allow_tools=True)
    assert snapshot.prose_style is None and "prose_style" not in discussion.preview_text(context)
    assert "禁读的私人文风" not in str(snapshot)
    with pytest.raises(ValueError, match="已关闭"):
        run_tool(snapshot, "read_material", {"stage": "prose_style"}, CancelToken())
    requests = _server(monkeypatch, [
        _answer(calls=(("bad", "read_material", '{"stage":"prose_style"}'),
                       ("ok", "read_material", '{"stage":"world"}'))),
        _answer("按原文调整。"),
    ])
    events, results = [], []
    result = discussion.discuss(CONFIG, context, CancelToken(), lambda text, _: events.append(text),
                                on_lookup=results.append)
    assert not any("正文文笔风格" in text for text in events)
    assert results == ["正文文笔风格已关闭，未查阅", "已查阅世界设定"]
    assert len(requests[0]["tools"]) == 6 and "prose_style" not in str(requests[0])
    assert "禁读的私人文风" not in str(requests)
    bad, ok = result.trace.rounds[0].calls
    assert not bad.executed and "已关闭" in bad.result
    assert ok.executed and book.texts["world"] in ok.result
    assert not any(s.stage == "prose_style" for s in result.sources)
    assert "prose_style" in str(discussion.tool_specs(DiscussionSnapshot.copy(saved, saved, "parameters", None)))


def test_disabled_style_cannot_request_access(books, monkeypatch):
    books[1].prose_style_enabled = False
    requests = _server(monkeypatch, [_answer(STYLE_REQUEST)])
    result = discussion.discuss(CONFIG, _without_tools(books), CancelToken())
    assert not result.access_request and "已关闭" in result.notice
    assert len(requests) == 1 and "tools" not in requests[0]


@pytest.mark.parametrize("mode", ["enabled", "allowed", "declined", "cancelled", "wrong_material"])
def test_prose_style_lookup_in_discussion(books, monkeypatch, tmp_path, mode):
    saved, book = books
    style = book.prose_style = "用渡船掌舵人的口吻。\n多写水声。"
    session = book.conversations[0]
    session.draft = "润色本章末句。"
    snap = DiscussionSnapshot.copy(book, saved, "chapters", 1)
    ctx = build_context(snap, session, allow_tools=mode == "enabled")
    stage = "world" if mode == "wrong_material" else "prose_style"
    replies = [_answer(calls=(("style", "read_material", json.dumps({"stage": stage})),)),
               _answer("舷边哗啦一响，灯亮了。")]
    if mode != "enabled":
        replies.insert(0, _answer(STYLE_REQUEST))
    calls = _server(monkeypatch, replies)
    result = discussion.discuss(CONFIG, ctx, CancelToken())
    assert "掌舵人" not in str(calls[0])
    if mode != "enabled":
        assert "tools" not in calls[0] and len(calls) == 1
        assert result.access_request and "正文文笔风格" in result.access_request.materials
        book.prose_style = "等待时换成现代口吻。"
        if mode in ("declined", "cancelled"):
            local = discussion.resolve_without_tools(result, cancel=mode == "cancelled")
            assert len(calls) == 1 and not any(s.stage == "prose_style" for s in local.sources)
            return
        result = discussion.continue_with_tools(CONFIG, result, CancelToken())
    if mode == "wrong_material":
        assert "未读取到申请的正文文笔风格" in result.notice and "暂按" in result.text
        return
    assert len(calls[-2]["tools"]) == 6
    read = next(t["function"] for t in calls[-2]["tools"] if t["function"]["name"] == "read_material")
    assert "prose_style" in read["parameters"]["properties"]["stage"]["enum"]
    assert 'read_material({"stage":"prose_style"})' in calls[-2]["messages"][0]["content"]
    assert json.loads(calls[-1]["messages"][-1]["content"])["passages"][0]["text"] == style
    assert not result.notice and "舷边" in result.text
    assert DiscussionSource("prose_style", None, 1, 2, True) in result.sources
    session.turns.append(DiscussionTurn(0, "chapters", 1, "", result.sources))
    session.messages.extend([Message("user", session.draft), Message("assistant", result.text)])
    session.draft = ""
    book.record_discussion(result.trace, complete=True)
    ProjectFile.new(tmp_path).save(book)
    reopened = ProjectFile.open(tmp_path)[1]
    assert reopened == book
