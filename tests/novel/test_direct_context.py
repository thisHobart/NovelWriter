from types import SimpleNamespace

from core.common.api_providers import APIConfig
from core.common.cancellation import CancelToken
from core.generation import direct_context, discussion, text_model
from core.generation.discussion_context import DiscussionSnapshot
from core.generation.discussion_tools import tool_specs
from core.generation.novel import DiscussionRound, DiscussionTrace, Novel, Usage


def _book() -> Novel:
    book = Novel()
    book.parameters["idea"] = "一枚铜牌引发的故事"
    book.texts.update({
        "world": "铜牌只能在西闸找到。",
        "characters": "甲负责寻找铜牌。",
        "structure": "甲必须在涨潮前找到铜牌。",
        "scenes": "## 第 1 章 西闸\n甲寻找铜牌。",
    })
    return book


def test_direct_generation_lets_agent_choose_tools(monkeypatch):
    book = _book()
    config = APIConfig("test", "https://test.invalid", "writer", "not-needed", "chat")
    calls = []

    def agent(config, context, token, progress, *, policy):
        calls.append(("agent", context.messages))
        trace = DiscussionTrace(context.messages, config.provider, config.model, "[]", "{}",
                                (DiscussionRound(returned_model="writer", usage=Usage(1, 2, 3),
                                                 finish_reason="stop", text="成稿"),), 1)
        return SimpleNamespace(text="成稿", error="", cancelled=False, trace=trace)

    monkeypatch.setattr(text_model, "complete", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        AssertionError("direct generation must not force a separate planning request")))
    monkeypatch.setattr(discussion, "discuss", agent)
    reply = direct_context.direct_generate(book, "chapters", 1, config, CancelToken())

    assert reply.text == "成稿"
    assert [kind for kind, _ in calls] == ["agent"]
    assert "铜牌只能在西闸找到" in calls[0][1][-1].content
    assert "【内容表达规则】" in calls[0][1][0].content
    assert "chapters" in calls[0][1][0].content or "只读工具" in calls[0][1][-1].content


def test_direct_generation_runs_without_a_separate_planner(monkeypatch):
    book = _book()
    config = APIConfig("test", "https://test.invalid", "writer", "not-needed", "chat")

    def agent(config, context, token, progress, *, policy):
        trace = DiscussionTrace(context.messages, config.provider, config.model, "[]", "{}",
                                (DiscussionRound(returned_model="writer", usage=Usage(),
                                                 finish_reason="stop", text="成稿"),), 1)
        return SimpleNamespace(text="成稿", error="", trace=trace, cancelled=False)

    monkeypatch.setattr(discussion, "discuss", agent)
    assert direct_context.direct_generate(book, "chapters", 1, config, CancelToken()).text == "成稿"


def test_stage_tool_scope_exposes_only_allowed_materials():
    book = _book()
    snapshot = DiscussionSnapshot.copy(book, book, "world", None)
    snapshot = direct_context.replace(snapshot, allowed_stages=("parameters",))
    names = [item["function"]["name"] for item in tool_specs(snapshot)]
    assert "read_chapter" not in names and "read_chapter_plan" not in names
    read_material = next(item for item in tool_specs(snapshot)
                         if item["function"]["name"] == "read_material")
    assert read_material["function"]["parameters"]["properties"]["stage"]["enum"] == ["parameters"]


def test_agent_can_choose_a_scoped_tool_then_finish(monkeypatch):
    book = _book()
    config = APIConfig("test", "https://test.invalid", "writer", "not-needed", "chat")
    requests = []

    async def respond(config, messages, token, tools):
        requests.append((messages, tools))
        if len(requests) == 1:
            call = SimpleNamespace(
                type="function", id="read-parameters",
                function=SimpleNamespace(name="read_material", arguments='{"stage":"parameters"}'),
            )
            message = SimpleNamespace(content=None, tool_calls=[call])
            reason = "tool_calls"
        else:
            message = SimpleNamespace(content="设定成稿", tool_calls=[])
            reason = "stop"
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason=reason)],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            model="writer",
        )

    monkeypatch.setattr(text_model, "request_chat", respond)
    reply = direct_context.direct_generate(book, "world", 1, config, CancelToken())

    assert reply.text == "设定成稿"
    assert len(requests) == 2
    names = {item["function"]["name"] for item in requests[0][1]}
    assert "read_chapter" not in names and "read_chapter_plan" not in names
    material = next(item for item in requests[0][1]
                    if item["function"]["name"] == "read_material")
    assert material["function"]["parameters"]["properties"]["stage"]["enum"] == ["parameters"]
    assert requests[1][0][-2]["role"] == "assistant"
    assert requests[1][0][-1]["role"] == "tool"


def test_direct_generation_forwards_stream_events_to_agent(monkeypatch):
    book = _book()
    config = APIConfig("test", "https://test.invalid", "writer", "not-needed", "chat")
    seen = []

    def agent(config, context, token, progress, *, policy, stream=False, on_event=None):
        assert stream and on_event
        seen.append("agent")
        trace = DiscussionTrace(context.messages, config.provider, config.model, "[]", "{}",
                                (DiscussionRound(returned_model="writer", usage=Usage(1, 2, 3),
                                                 finish_reason="stop", text="成稿"),), 1)
        return SimpleNamespace(text="成稿", error="", cancelled=False, trace=trace)

    monkeypatch.setattr(text_model, "complete", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        AssertionError("direct generation must not force a separate planning request")))
    monkeypatch.setattr(discussion, "discuss", agent)
    reply = direct_context.direct_generate(book, "chapters", 1, config, CancelToken(),
                                           stream=True, on_event=lambda event: None)
    assert reply.text == "成稿" and seen == ["agent"]
