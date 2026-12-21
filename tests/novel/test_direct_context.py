from types import SimpleNamespace

from core.common.api_providers import APIConfig
from core.common.cancellation import CancelToken
from core.generation import direct_context, discussion, text_model
from core.generation.novel import DiscussionRound, DiscussionTrace, Novel, RequestRecord, Usage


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


def test_direct_generation_plans_reads_and_runs_agent(monkeypatch):
    book = _book()
    config = APIConfig("test", "https://test.invalid", "writer", "not-needed", "chat")
    calls = []

    def planner(config, messages, token, *, progress=None):
        calls.append(("planner", messages))
        return text_model.Reply(
            '{"queries":["铜牌"]}',
            RequestRecord(messages, config.provider, config.model, "writer", Usage(), "stop"),
        )

    def agent(config, context, token, progress, *, policy):
        calls.append(("agent", context.messages))
        trace = DiscussionTrace(context.messages, config.provider, config.model, "[]", "{}",
                                (DiscussionRound(returned_model="writer", usage=Usage(1, 2, 3),
                                                 finish_reason="stop", text="成稿"),), 1)
        return SimpleNamespace(text="成稿", error="", cancelled=False, trace=trace)

    monkeypatch.setattr(text_model, "complete", planner)
    monkeypatch.setattr(discussion, "discuss", agent)
    reply = direct_context.direct_generate(book, "chapters", 1, config, CancelToken())

    assert reply.text == "成稿"
    assert [kind for kind, _ in calls] == ["planner", "agent"]
    assert "铜牌只能在西闸找到" in calls[1][1][-1].content
    assert "【内容表达规则】" in calls[1][1][0].content


def test_direct_generation_rejects_invalid_planner_reply(monkeypatch):
    book = _book()
    config = APIConfig("test", "https://test.invalid", "writer", "not-needed", "chat")

    def planner(config, messages, token, *, progress=None):
        return text_model.Reply("不是 JSON", RequestRecord(messages, config.provider, config.model,
                                                            "writer", Usage(), "stop"))

    monkeypatch.setattr(text_model, "complete", planner)
    try:
        direct_context.direct_generate(book, "chapters", 1, config, CancelToken())
    except ValueError as exc:
        assert "查阅计划" in str(exc)
    else:
        raise AssertionError("invalid planner output must fail for the caller to fall back")


def test_direct_generation_forwards_stream_events_to_planner_and_agent(monkeypatch):
    book = _book()
    config = APIConfig("test", "https://test.invalid", "writer", "not-needed", "chat")
    seen = []

    def planner(config, messages, token, *, progress=None, stream=False, on_event=None):
        assert stream and on_event
        seen.append("planner")
        return text_model.Reply(
            '{"queries":[]}',
            RequestRecord(messages, config.provider, config.model, "writer", Usage(), "stop"),
        )

    def agent(config, context, token, progress, *, policy, stream=False, on_event=None):
        assert stream and on_event
        seen.append("agent")
        trace = DiscussionTrace(context.messages, config.provider, config.model, "[]", "{}",
                                (DiscussionRound(returned_model="writer", usage=Usage(1, 2, 3),
                                                 finish_reason="stop", text="成稿"),), 1)
        return SimpleNamespace(text="成稿", error="", cancelled=False, trace=trace)

    monkeypatch.setattr(direct_context, "staged_retrieval", lambda *_args: [])
    monkeypatch.setattr(text_model, "complete", planner)
    monkeypatch.setattr(discussion, "discuss", agent)
    reply = direct_context.direct_generate(book, "chapters", 1, config, CancelToken(),
                                           stream=True, on_event=lambda event: None)
    assert reply.text == "成稿" and seen == ["planner", "agent"]
