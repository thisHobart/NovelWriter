from dataclasses import replace
from types import SimpleNamespace

import pytest

from core.common.api_providers import APIConfig
from core.common.cancellation import CancelToken
from core.generation import discussion, text_model
from core.generation.discussion_context import DiscussionSnapshot, build_context
from core.generation.novel import Conversation, DiscussionSource, DiscussionTurn, Message, Novel
from core.generation.discussion_quote import QUOTE_PLACEHOLDER, previous_quote


@pytest.fixture
def prepared():
    text = f"　“老师，等等。”\n  {QUOTE_PLACEHOLDER}\n"
    source = DiscussionSource("chapters", 2, 4, 5, unsaved=True)
    book = Novel(chapters={2: "新版稿件。"})
    snapshot = DiscussionSnapshot.copy(book, book, "chapters", 2)
    session = Conversation(messages=[Message("user", "这个选段的语气？"), Message("assistant", "焦急。")],
                           draft="逐字复述上一轮的选段，并注明出处。",
                           turns=[DiscussionTurn(0, "chapters", 2, source.label + "\n" + text,
                                                 quote_source=source)])
    return snapshot, session, text, source


def _respond(monkeypatch, raw, finish="stop"):
    calls = []

    async def respond(config, messages, token, tools):
        calls.append(messages)
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason=finish,
                                                        message=SimpleNamespace(content=raw, tool_calls=[]))])

    monkeypatch.setattr(text_model, "request_chat", respond)
    return calls


def _config():
    return APIConfig("hosted-llm", "https://example.invalid/v1", "writer", "private-key", "chat")


def test_backfill_uses_original_selection_and_source_after_edit(prepared, monkeypatch):
    snapshot, session, text, source = prepared
    ctx = build_context(snapshot, session, allow_tools=False)
    session.turns.clear()
    raw = f"说话人请对方留下。\n{QUOTE_PLACEHOLDER}"
    calls = _respond(monkeypatch, raw)
    result = discussion.discuss(_config(), ctx, CancelToken())
    assert len(calls) == 1
    assert text in calls[0][-3]["content"] and QUOTE_PLACEHOLDER in calls[0][-1]["content"]
    assert result.trace.rounds[-1].text == raw
    assert result.text == f"说话人请对方留下。\n{text}\n（当时版本 · {source.label}）"
    assert not result.notice and not result.error


@pytest.mark.parametrize(("raw", "finish"), [
    ("原话大意。", "stop"),
    ("[[historical_quote]]", "stop"),
    (f"反引号{QUOTE_PLACEHOLDER}", "stop"),
    (f"{QUOTE_PLACEHOLDER}\n{QUOTE_PLACEHOLDER}", "stop"),
    (QUOTE_PLACEHOLDER, "length"),
    (QUOTE_PLACEHOLDER, "content_filter"),
])
def test_failed_backfill_preserves_raw_answer(prepared, monkeypatch, raw, finish):
    snapshot, session, *_ = prepared
    calls = _respond(monkeypatch, raw, finish)
    result = discussion.discuss(_config(), build_context(snapshot, session, allow_tools=False), CancelToken())
    assert len(calls) == 1 and result.trace.rounds[-1].text == raw
    assert result.notice and "当时版本" not in result.text


def test_backfill_requires_structured_source(prepared):
    snapshot, session, *_ = prepared
    context = build_context(snapshot, session, allow_tools=False)
    turn = session.turns[0]
    for changed in (
        replace(session, messages=[]),
        replace(session, quote="新选段"),
        replace(session, turns=[], messages=[context.messages[1], session.messages[1]]),
        replace(session, turns=[turn, turn]),
        replace(session, turns=[replace(turn, quote_source=DiscussionSource("chapters", 2))]),
        replace(session, turns=[replace(turn, quote_source=replace(turn.quote_source, chapter=3))]),
    ):
        assert previous_quote(changed) is None


@pytest.mark.parametrize(("question", "expected"), [
    ("告诉我上轮助手回答的原话。", False),
    ("上轮选段不要复述原文，只分析语气。", False),
    ("刚才选的那句和原文有什么不同？", False),
    ("上轮选段的原文在哪里？只要行号。", False),
    ("请只分析上轮选段的语气，不要贴原文。", False),
    ("请把上一轮选段逐字贴出来。", True),
    ("请逐字复述上轮选段的原话，保留换行和标点，说明谁把什么交给了谁并注明出处。", True),
    ("那我刚才选的那句里，谁在向谁承诺？原话是什么？只答这一句，注明出处。", True),
])
def test_quote_intent(prepared, question, expected):
    snapshot, session, *_ = prepared
    session.draft = question
    ctx = build_context(snapshot, session, allow_tools=False)
    assert (ctx.historical_quote is not None) == expected
    assert (QUOTE_PLACEHOLDER in ctx.messages[-1].content) == expected
