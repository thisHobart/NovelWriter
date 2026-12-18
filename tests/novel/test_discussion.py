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
from core.generation.novel import Conversation, DiscussionTurn, Message, Novel, RequestRecord, Usage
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


def test_discussion_context_copies_latest_visible_and_only_selected_history(books):
    saved, edit = books
    session = Conversation(messages=[Message("user", "上一个问题"), Message("assistant", "建议改叫江岸")],
                           draft="现在呢？", quote="正文创作\n灯亮了。")
    edit.conversations.append(Conversation(draft="另一会话私稿"))
    snapshot = DiscussionSnapshot.copy(edit, saved, "chapters", 1)
    context = build_context(snapshot, session, allow_tools=True)
    edit.chapters[1] = "发送后替换"
    edit.texts["world"] = "发送后规则"
    session.draft = "发送后问题"
    assert context.messages[1:-1] == tuple(session.messages)
    assert context.question == "现在呢？"
    current = context.messages[-1].content
    assert all(text in current for text in ("归船", "找值班人", "在灯灭前停下", "灯亮了", "未保存", context.quote))
    assert all(text not in current for text in ("灯灭了", "她朝渡口喊", "只有渡口", "另一会话私稿", "发送后"))
    blank = build_context(snapshot, Conversation(), allow_tools=False, preview=True)
    assert "【作者的问题】" not in blank.messages[-1].content
    with pytest.raises(ValueError, match="问题"):
        build_context(snapshot, Conversation(), allow_tools=False)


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
    assert "已查阅 · 搜索作品" in events and "等待模型回复 · 第 3 次请求" in events
    assert all(len(r["tools"]) == 6 and "max_tokens" not in r for r in requests)
    assert requests[0]["messages"] == [asdict(m) for m in context.messages]
    assert [m["role"] for m in requests[1]["messages"]] == ["system", "user", "assistant", "tool", "tool"]
    calls = requests[1]["messages"][-3]
    assert calls["reasoning_content"] == "internal secret chain"
    assert [call["id"] for call in calls["tool_calls"]] == ["a", "b"]
    assert [m["tool_call_id"] for m in requests[1]["messages"][-2:]] == ["a", "b"]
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
    assert "灯亮了" in followup.messages[1].content and "read_passage" not in str(followup.messages)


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
        if text.startswith("已查阅"):
            token.cancel()

    result = discussion.discuss(CONFIG, context, token, cancel_after_read)
    assert result.cancelled and len(requests) == 1 and result.trace.rounds[0].calls[0].executed
