"""通过真实 OpenAI SDK 解析 SSE，测试数据只在本机传输。"""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from openai import AsyncOpenAI

from core.common import api_providers as api
from core.common.cancellation import CancelToken, GenerationCancelled
from core.generation import discussion, text_model
from core.generation.discussion_context import DiscussionSnapshot, build_context
from core.generation.discussion_quote import QUOTE_PLACEHOLDER, HistoricalQuote
from core.generation.novel import Conversation, DiscussionSource, Message, Novel
from core.generation.streaming import SearchProgress

CONFIG = api.APIConfig("hosted-llm", "https://example.invalid/v1", "writer", "example-key",
                      api.PROTOCOL_CHAT)
PROMPT = (Message("user", "以渡口为题写一段话"),)


def frame(delta=None, *, finish=None, usage=None, index=0):
    data = {"id": "test", "created": 1, "object": "chat.completion.chunk", "model": "actual",
            "choices": [{"index": index, "delta": delta or {}, "finish_reason": finish}]}
    if usage is not None:
        data.update(choices=[], usage={"total_tokens": usage})
    return ("data: " + json.dumps(data, ensure_ascii=False) + "\r\n\r\n").encode()


class Body(httpx.AsyncByteStream):
    def __init__(self, *parts, done=True):
        self.parts = parts + ((b"data: [DONE]\r\n\r\n",) if done else ())
        self.closed = False

    async def __aiter__(self):
        yield b": keep-alive\n\n"
        for part in self.parts:
            if callable(part):
                await part()
            else:
                # 固定拆包，覆盖跨包的 UTF-8 码点和 SSE 行。
                for pos in range(0, len(part), 7):
                    yield part[pos:pos + 7]

    async def aclose(self):
        self.closed = True


def install(monkeypatch, *responses):
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        response = responses[len(requests) - 1]
        if isinstance(response, Body):
            return httpx.Response(200, headers={"content-type": "text/event-stream; charset=utf-8"},
                                  stream=response)
        return response

    def client(**kwargs):
        assert kwargs["max_retries"] == 0
        return AsyncOpenAI(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))

    monkeypatch.setattr(api, "AsyncOpenAI", client)
    return requests


def context(*, tools=True):
    book = Novel()
    book.texts["world"] = "银色牌子是渡船的凭证。"
    # 3 章共 43 次命中，去重后 31 段。
    book.chapters = {1: "铜牌和铜牌。\n" * 12, 2: "铜牌。\n" * 10, 3: "铜牌。\n" * 9}
    return build_context(DiscussionSnapshot.copy(book, book, "parameters", None),
                         Conversation(draft="查查铜牌"), allow_tools=tools)


def tool(index, *, name="", arguments="", call_id=""):
    part = {"index": index, "function": {"arguments": arguments}}
    if name:
        part["function"]["name"] = name
    if call_id:
        part.update(id=call_id, type="function")
    return part


@pytest.mark.parametrize(("limit", "offset", "returned", "next_offset"),
                         [(100, 0, 31, None), (20, 0, 20, 20), (20, 20, 11, None)])
def test_interleaved_calls_are_assembled_before_one_result_per_call(
    monkeypatch, limit, offset, returned, next_offset,
):
    query = json.dumps(dict(query="铜牌", stage="chapters", limit=limit, offset=offset), ensure_ascii=False)
    first = Body(
        frame({"role": "assistant", "content": "我来查证。", "reasoning_content": "私密"}),
        frame({"tool_calls": [tool(1, call_id="b", name="read_material", arguments='{"stage":'),
                              tool(0, call_id="a", name="search_", arguments=query[:12])]}),
        frame({"reasoning_content": "过程", "tool_calls": [
            tool(0, name="work", arguments=query[12:]), tool(1, arguments='"world"}')]}),
        frame(finish="tool_calls"), frame(usage=31),
    )
    second = Body(frame({"role": "assistant"}), frame({"content": "共查得"}),
                  frame({"content": "31 段。🍃"}, finish="stop"), frame(usage=23))
    requests = install(monkeypatch, first, second)
    events = []
    original = discussion.run_tool

    def run_tool(snapshot, name, args, token, **kwargs):
        assert events[-1].kind == "tool_started" and events[-1].tool == name
        assert first.closed and len(requests) == 1
        return original(snapshot, name, args, token, **kwargs)

    monkeypatch.setattr(discussion, "run_tool", run_tool)
    result = discussion.discuss(CONFIG, context(), CancelToken(), events.append)
    assert not result.error and result.text == "共查得31 段。🍃"
    assert first.closed and second.closed
    assert len(requests) == 2 and all(r["stream"] for r in requests)
    assert [r.usage.actual for r in result.trace.rounds] == [31, 23]
    assistant, search, material = requests[1]["messages"][2:]
    assert assistant["content"] == "我来查证。" and assistant["reasoning_content"] == "私密过程"
    assert [c["function"]["name"] for c in assistant["tool_calls"]] == ["search_work", "read_material"]
    assert assistant["tool_calls"][0]["function"]["arguments"] == query
    assert (search["tool_call_id"], material["tool_call_id"]) == ("a", "b")
    assert "银色牌子" in material["content"]
    page = json.loads(search["content"])
    assert set(page) == {"next_offset", "matches"} and page["next_offset"] == next_offset
    assert len(page["matches"]) == returned
    assert len({(r["source"]["chapter"], r["source"]["first_line"]) for r in page["matches"]}) == returned
    assert "私密" not in repr(result.trace) + repr(events)
    assert "stage" not in repr(events) and "铜牌" not in repr(events)
    assert [e.text for e in events if e.kind == "text_delta"] == ["我来查证。", "共查得", "31 段。🍃"]
    assert [e.index for e in events if e.kind == "tool_call_delta"] == [1, 0, 0, 1]
    assert [e.search.hits for e in events if e.kind == "tool_progress"] == [20, 24, 34, 40, 43]
    assert [e.search for e in events if e.kind == "tool_completed"] == [
        SearchProgress(3, 43, 31, returned), None]
    assert [e.kind for e in events if e.kind not in ("tool_progress", "tool_call_delta")] == [
        "stream_started", "request_sent", "text_delta", "tool_started", "tool_completed",
        "tool_started", "tool_completed", "request_sent", "text_delta", "text_delta", "stream_completed",
    ]


def test_cancel_during_search_does_not_send_a_partial_page(monkeypatch):
    first = Body(frame({"tool_calls": [tool(0, name="search_work", call_id="a",
                                              arguments='{"query":"铜牌","stage":"chapters"}')]},
                       finish="tool_calls"))
    requests = install(monkeypatch, first)
    events = []
    token = CancelToken()

    def cancel(event):
        events.append(event)
        if event.kind == "tool_progress":
            token.cancel()

    result = discussion.discuss(CONFIG, context(), token, cancel)
    assert result.cancelled and len(requests) == 1 and not result.trace.rounds[0].calls[0].result
    assert events[-1].kind == "stream_cancelled" and events[-2].search.hits == 20
    assert not any(e.kind == "tool_completed" for e in events)


@pytest.mark.parametrize("done", [False, True])
def test_missing_finish_reason_never_commits_or_executes(monkeypatch, done):
    call = tool(0, name="read_chapter", call_id="a", arguments='{"chapter":1}')
    first = Body(frame({"content": "未完成", "tool_calls": [call]}), done=done)
    requests = install(monkeypatch, first)
    monkeypatch.setattr(discussion, "run_tool", lambda *a, **k: pytest.fail("不能执行未确认的工具"))
    events = []
    result = discussion.discuss(CONFIG, context(), CancelToken(), events.append)
    assert "结束标记" in result.error and not result.text and not result.trace.rounds
    assert events[-1].kind == "stream_failed" and first.closed and len(requests) == 1


def test_sse_error_and_eof_are_not_completed_text(monkeypatch):
    first = Body(frame({"content": "仅为预览"}),
                 b'data: {"error":{"message":"example-key"}}\n\n', done=False)
    second = Body(frame({"content": "仅为预览"}), done=False)
    requests = install(monkeypatch, first, second)
    for body in (first, second):
        events = []
        with pytest.raises(ValueError) as error:
            text_model.complete(CONFIG, PROMPT, CancelToken(), stream=True, on_event=events.append)
        assert "example-key" not in str(error.value)
        assert [e.kind for e in events] == ["stream_started", "request_sent", "text_delta", "stream_failed"]
        assert body.closed
    assert len(requests) == 2


def test_cancel_and_total_timeout_close_inflight_body(monkeypatch):
    async def pause():
        await asyncio.sleep(5)

    first = Body(frame({"content": "风起"}), pause)
    second = Body(frame({"content": "雾散"}), pause)
    requests = install(monkeypatch, first, second)
    events = []
    token = CancelToken()

    def cancel(event):
        events.append(event)
        if event.kind == "text_delta":
            token.cancel()

    with pytest.raises(GenerationCancelled):
        text_model.complete(CONFIG, PROMPT, token, stream=True, on_event=cancel)
    assert first.closed and events[-1].kind == "stream_cancelled"
    events.clear()
    monkeypatch.setattr(text_model, "REQUEST_TOTAL_TIMEOUT", 0.1)
    with pytest.raises(text_model.RequestTimeoutError):
        text_model.complete(CONFIG, PROMPT, CancelToken(), stream=True, on_event=events.append)
    assert second.closed and events[-1].kind == "stream_failed" and len(requests) == 2


def test_preview_redacts_across_fragments_and_does_not_show_reasoning(monkeypatch):
    parts = ["**渡", "口**🍃\n", "example-", "key", "https://exam", "ple.invalid/v", "1！"]
    first = Body(frame({"content": "其他候选"}, index=1), frame({"reasoning_content": "私密"}),
                 *(frame({"content": s}) for s in parts), frame(finish="stop"))
    install(monkeypatch, first)
    events = []
    result = discussion.discuss(CONFIG, context(), CancelToken(), events.append)
    assert result.text == "".join(e.text for e in events) == "**渡口**🍃\n[已隐藏][已隐藏]！"
    assert "私密" not in repr(events) + repr(result.trace)


def test_untrusted_access_json_is_not_preview_text(monkeypatch):
    raw = json.dumps(dict(type="request_work_access", answer="暂缺线索。", missing="去向",
                          materials="第一章", reason="核实去向。"), ensure_ascii=False)
    bodies = [Body(*(frame({"content": c}) for c in content), frame(finish="stop"))
              for content in (raw, "  \n```json\n" + raw + "\n```")]
    requests = install(monkeypatch, *bodies)
    for _ in bodies:
        events = []
        result = discussion.discuss(CONFIG, context(tools=False), CancelToken(), events.append)
        assert result.access_request.answer == "暂缺线索。"
        assert [e.kind for e in events] == ["stream_started", "request_sent", "stream_completed"]
    assert len(requests) == 2 and not any("tools" in r for r in requests)


def test_stream_rejection_is_not_an_automatic_retry(monkeypatch):
    rejected = httpx.Response(400, json={"error": {"param": "stream_options",
                                                   "message": "unsupported parameter example-key"}})
    requests = install(monkeypatch, rejected)
    events = []
    result = discussion.discuss(CONFIG, context(), CancelToken(), events.append)
    assert "不支持流式请求" in result.error and CONFIG.api_key not in result.error
    assert len(requests) == 1 and events[-1].kind == "stream_failed"


def test_quote_placeholder_is_never_shown_before_backfill(monkeypatch):
    quote = HistoricalQuote("当时选中的原文。", DiscussionSource("chapters", 1, 3, 3))
    ctx = replace(context(tools=False), historical_quote=quote)
    install(monkeypatch, Body(frame({"content": "原文如下。\n"}), frame({"content": QUOTE_PLACEHOLDER}),
                              frame(finish="stop")))
    events = []
    result = discussion.discuss(CONFIG, ctx, CancelToken(), events.append)
    assert quote.passage in result.text and QUOTE_PLACEHOLDER not in result.text
    assert not any(e.kind == "text_delta" for e in events)
    assert events[-1].kind == "stream_completed"


def test_fenced_markdown_and_windows_newlines_survive_chunk_boundaries(monkeypatch):
    fragments = ["`", "``", "markdown\r", "\n", "段落\r", "\n```"]
    install(monkeypatch, Body(*(frame({"content": part}) for part in fragments), frame(finish="stop")))
    events = []
    result = discussion.discuss(CONFIG, context(), CancelToken(), events.append)
    deltas = [e.text for e in events if e.kind == "text_delta"]
    assert "".join(deltas) == "".join(fragments) == result.text
    assert len(deltas) > 1 and all(not s.endswith("\r") for s in deltas)


@pytest.mark.parametrize("bad_part", [
    {"type": "function", "id": "missing-index", "function": {"name": "read_material"}},
    {"index": -1, "type": "function", "id": "invalid", "function": {"name": "read_material"}},
    {"index": 0, "type": "custom", "id": "invalid", "function": {"name": "read_material"}},
])
def test_invalid_streamed_tool_protocol_is_not_rewritten_as_a_function(monkeypatch, bad_part):
    install(monkeypatch, Body(frame({"tool_calls": [bad_part]}, finish="tool_calls")))
    events = []
    result = discussion.discuss(CONFIG, context(), CancelToken(), events.append)
    assert result.error and not result.text and events[-1].kind == "stream_failed"
    assert not any(e.kind == "tool_started" for e in events)


@pytest.mark.parametrize("finish", ["length", "content_filter"])
def test_filtered_or_truncated_call_never_reaches_search(monkeypatch, finish):
    call = tool(0, name="search_work", arguments='{"query":"铜牌"}', call_id="a")
    requests = install(monkeypatch, Body(frame({"tool_calls": [call]}, finish=finish), frame(usage=5)))
    events = []
    result = discussion.discuss(CONFIG, context(), CancelToken(), events.append)
    assert "截断" in result.error and len(requests) == 1
    assert result.trace.rounds[0].usage.actual == 5 and not result.trace.rounds[0].calls[0].executed
    assert not any(e.kind == "tool_started" for e in events)
    assert events[-1].kind == "stream_failed"


def test_direct_text_and_events_have_matching_secret_filter(monkeypatch):
    install(monkeypatch, Body(frame({"content": "正文 example-"}), frame({"content": "key"}),
                              frame(finish="stop"), frame(usage=8)))
    events = []
    result = text_model.complete(CONFIG, PROMPT, CancelToken(), stream=True, on_event=events.append)
    assert result.text == "".join(e.text for e in events) == "正文 [已隐藏]"
    assert result.request.usage.actual == 8 and result.request.returned_model == "actual"
    assert events[-1].kind == "stream_completed"


def test_responses_stream_assembles_text_and_function_call(monkeypatch):
    response = SimpleNamespace(model="responses-model", usage=SimpleNamespace(
        input_tokens=3, output_tokens=4, total_tokens=7))
    stream_events = [
        SimpleNamespace(type="response.output_text.delta", delta="先查"),
        SimpleNamespace(type="response.output_item.added", item=SimpleNamespace(
            type="function_call", id="item-1", call_id="call-1", name="search_work")),
        SimpleNamespace(type="response.function_call_arguments.delta",
                       item_id="item-1", delta='{"query":"铜牌"}'),
        SimpleNamespace(type="response.output_item.done",
                       item=SimpleNamespace(id="item-1", type="function_call")),
        SimpleNamespace(type="response.completed", response=response),
    ]

    class Responses:
        def create(self, **_kwargs):
            async def events():
                for event in stream_events:
                    yield event
            return events()

    class Client:
        def __init__(self, **_kwargs):
            self.responses = Responses()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(api, "AsyncOpenAI", Client)
    config = replace(CONFIG, protocol=api.PROTOCOL_RESPONSES)
    events = []
    response = asyncio.run(text_model.request_chat(
        config, [{"role": "user", "content": "查一下"}], CancelToken(), [],
        stream=True, on_event=events.append))
    message = response.choices[0].message
    assert message.content == "先查"
    assert message.tool_calls[0].id == "call-1"
    assert message.tool_calls[0].function.arguments == '{"query":"铜牌"}'
    assert response.usage.total_tokens == 7
    assert [event.kind for event in events] == ["request_sent", "text_delta", "tool_call_delta"]


def test_responses_stream_without_completed_event_fails(monkeypatch):
    class Responses:
        def create(self, **_kwargs):
            async def events():
                yield SimpleNamespace(type="response.output_text.delta", delta="未完成")
            return events()

    class Client:
        def __init__(self, **_kwargs):
            self.responses = Responses()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(api, "AsyncOpenAI", Client)
    config = replace(CONFIG, protocol=api.PROTOCOL_RESPONSES)
    with pytest.raises(ValueError, match="缺少完成事件"):
        asyncio.run(text_model.request_chat(
            config, [{"role": "user", "content": "查一下"}], CancelToken(), [],
            stream=True))
