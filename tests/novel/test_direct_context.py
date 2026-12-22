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


def test_chapter_direct_generation_selects_relevant_sections_and_recent_chapters(monkeypatch):
    book = Novel()
    book.parameters["idea"] = "海港走私案调查"
    book.texts.update({
        "world": (
            "## 港区日常秩序\n白天港区照常报关装卸，西闸仓库对外登记为冷链中转。\n\n"
            "## 北山矿场规矩\n北山矿场封闭采掘，外人严禁入内。"
        ),
        "characters": (
            "## 林澈\n林澈是海关稽查员，擅长从单据缝隙里找异常。\n\n"
            "## 赵岳\n赵岳长年驻守北山矿场，与港区无关。"
        ),
        "structure": (
            "## 触发事件\n林澈潜入西闸仓库核对冷链清单。\n\n"
            "## 结局后果\n北山矿场塌方，赵岳逃亡。"
        ),
        "scenes": (
            "## 第 4 章 西闸夜查\n林澈趁夜潜入西闸仓库，核对冷链报关单。"
        ),
    })
    book.chapters = {
        1: "第 1 章 初到海港\n林澈在码头值夜班的旧事。",
        2: "第二章：林澈发现冷链账目缺口。",
        3: "第三章：林澈拿到西闸门禁卡。",
    }
    captured = []

    def agent(config, context, token, progress, *, policy):
        captured.append(context.messages)
        trace = DiscussionTrace(context.messages, config.provider, config.model, "[]", "{}",
                                (DiscussionRound(returned_model="writer", usage=Usage(1, 2, 3),
                                                 finish_reason="stop", text="第四章成稿"),), 1)
        return SimpleNamespace(text="第四章成稿", error="", cancelled=False, trace=trace)

    config = APIConfig("test", "https://test.invalid", "writer", "not-needed", "chat")
    monkeypatch.setattr(discussion, "discuss", agent)
    reply = direct_context.direct_generate(book, "chapters", 4, config, CancelToken())

    assert reply.text == "第四章成稿"
    system_text, user_text = captured[0][0].content, captured[0][1].content
    assert "严禁让人物直接念出大纲、规则条款或设定术语" in system_text
    assert "不得编造缺失事实" not in system_text
    # 相关小节保留，无关小节省略并给出工具查阅提示
    assert "<work_parameters" in user_text and "</work_parameters>" in user_text
    assert '<material stage="world" label="世界设定">' in user_text
    assert '<chapter number="2" label="前文 · 第 2 章">' in user_text
    assert "<omitted_chapters" in user_text and "第 1 章" in user_text
    assert "港区日常秩序" in user_text and "林澈" in user_text and "触发事件" in user_text
    assert "北山矿场封闭采掘" not in user_text
    assert "赵岳长年驻守北山矿场" not in user_text
    assert "北山矿场塌方" not in user_text
    assert "已省略与本章无直接关联的世界设定小节" in user_text
    assert "北山矿场规矩" in user_text and "赵岳" in user_text
    # 紧邻前两章完整保留，更早的第 1 章正文改为按需查阅提示
    assert "第二章：林澈发现冷链账目缺口。" in user_text
    assert "第三章：林澈拿到西闸门禁卡。" in user_text
    assert '<chapter number="1"' not in user_text
    assert "林澈在码头值夜班的旧事。" not in user_text
