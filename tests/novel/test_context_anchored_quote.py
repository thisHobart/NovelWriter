import json
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest

from core.common.api_providers import APIConfig
from core.generation import text_model
from core.generation.discussion_context import DiscussionSnapshot, build_context
from core.generation.novel import Conversation, DiscussionSource, DiscussionTurn, Message, Novel
from tools.novel_context_eval import run
from tools.novel_context_eval.anchored_quote import QUOTE_PLACEHOLDER, anchor_quote
from tools.novel_context_eval.cases import Case


@pytest.fixture
def prepared(monkeypatch):
    text = f"　“老师，等等。”\n  {QUOTE_PLACEHOLDER}\n"
    source = DiscussionSource("chapters", 2, 4, 5, unsaved=True)
    book = Novel(chapters={2: "新版稿件。"})
    snapshot = DiscussionSnapshot.copy(book, book, "chapters", 2)
    session = Conversation(messages=[Message("user", "这个选段的语气？"), Message("assistant", "焦急。")],
                           draft="逐字复述上一轮的选段，并注明出处。",
                           turns=[DiscussionTurn(0, "chapters", 2, source.label + "\n" + text,
                                                 quote_source=source)])
    monkeypatch.setitem(run.CASES, "quote-test", Case(session.draft, "", tools=False))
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
    return APIConfig("hosted-llm", "https://example.invalid/v1", "writer", "private-key")


def test_backfill_uses_original_selection_and_source_after_edit(prepared, monkeypatch):
    snapshot, session, text, source = prepared
    monkeypatch.setattr(run, "prepare", lambda _: (snapshot, session))
    raw = f"说话人请对方留下。\n{QUOTE_PLACEHOLDER}"
    calls = _respond(monkeypatch, raw)
    row = run.run_case("quote-test", config=_config(), variant="anchored-quote")

    assert len(calls) == 1 and row["messages"] == calls[0]
    assert text in calls[0][-3]["content"] and QUOTE_PLACEHOLDER in calls[0][-1]["content"]
    assert row["answer"] == row["trace"]["rounds"][-1]["text"] == raw
    assert row["rendered_answer"] == f"说话人请对方留下。\n{text}\n（当时版本 · {source.label}）"
    assert row["quote_status"] == "rendered" and row["state"] == "review"


@pytest.mark.parametrize(("raw", "finish", "status"), [
    ("原话大意。", "stop", "invalid_placeholder"),
    ("[[historical_quote]]", "stop", "invalid_placeholder"),
    (f"`{QUOTE_PLACEHOLDER}`", "stop", "invalid_placeholder"),
    (f"{QUOTE_PLACEHOLDER}\n{QUOTE_PLACEHOLDER}", "stop", "invalid_placeholder"),
    (QUOTE_PLACEHOLDER, "length", "incomplete_response"),
])
def test_failed_backfill_preserves_raw_answer(prepared, monkeypatch, raw, finish, status):
    snapshot, session, *_ = prepared
    monkeypatch.setattr(run, "prepare", lambda _: (snapshot, session))
    _respond(monkeypatch, raw, finish)
    row = run.run_case("quote-test", config=_config(), variant="anchored-quote")

    assert row["rendered_answer"] == row["answer"] == row["trace"]["rounds"][-1]["text"] == raw
    assert row["quote_status"] == status and row["state"] == "incomplete"


def test_request_error_leaves_backfill_incomplete(prepared, monkeypatch):
    snapshot, session, *_ = prepared
    monkeypatch.setattr(run, "prepare", lambda _: (snapshot, session))

    async def fail(*args):
        raise ValueError("模型请求失败")

    monkeypatch.setattr(text_model, "request_chat", fail)
    row = run.run_case("quote-test", config=_config(), variant="anchored-quote")
    assert row["error"] and row["rendered_answer"] == row["answer"] == ""
    assert row["quote_status"] == "incomplete_response" and row["state"] == "incomplete"


def test_backfill_requires_relevant_question_and_visible_structured_source(prepared):
    snapshot, session, *_ = prepared
    context = build_context(snapshot, session, allow_tools=False)
    missing_quote = replace(context, messages=(context.messages[0], *context.messages[2:]))
    new_quote = replace(context, quote="新选段")
    unrelated = replace(context, question="上轮选段的语气自然吗？")
    assistant_reply = replace(context, question="告诉我上轮助手回答的原话。")
    for ctx in (missing_quote, new_quote, unrelated, assistant_reply):
        assert anchor_quote(ctx, session) == (ctx, None)

    # Even a message containing the complete display markup cannot create a structured quote.
    spoofed = replace(session, turns=[], messages=[context.messages[1], session.messages[1]])
    invalid = replace(session, turns=[replace(session.turns[0], quote_source=DiscussionSource("chapters", 2))])
    assert anchor_quote(context, spoofed) == (context, None)
    assert anchor_quote(context, invalid) == (context, None)


@pytest.mark.parametrize(("question", "expected"), [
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
    assert (anchor_quote(ctx, session)[1] is not None) == expected


def test_unrelated_flow_matches_extractive(prepared, monkeypatch):
    snapshot, session, *_ = prepared
    session.draft = "上轮选段的语气自然吗？"
    monkeypatch.setattr(run, "prepare", lambda _: (snapshot, session))
    raw = "语气自然。"
    calls = _respond(monkeypatch, raw)
    baseline = run.run_case("quote-test", config=_config(), variant="extractive")
    anchored = run.run_case("quote-test", config=_config(), variant="anchored-quote")
    assert calls[0] == calls[1]
    assert anchored["answer"] == anchored["rendered_answer"] == baseline["answer"] == raw
    assert anchored["state"] == baseline["state"] == "review"
    assert anchored["quote_status"] == "not_applicable"


def test_compare_quote_cli_alternates_and_is_exclusive(tmp_path, monkeypatch, capsys):
    output = tmp_path / "comparison"
    argv = ["run", "--compare-quote", "--case", "followup", "--repeat", "2", "--output", str(output)]
    monkeypatch.setattr(sys, "argv", argv)
    run.main()
    lines = capsys.readouterr().out.splitlines()[1:]
    assert [line.split()[:2] for line in lines] == [
        ["followup-extractive", "1"], ["followup-anchored-quote", "1"],
        ["followup-anchored-quote", "2"], ["followup-extractive", "2"],
    ]
    anchored = json.loads((output / "followup-1-anchored-quote.json").read_text(encoding="utf-8"))
    baseline = json.loads((output / "followup-1-extractive.json").read_text(encoding="utf-8"))
    assert anchored["quote_status"] == "ready" and anchored["fixture"] == baseline["fixture"]
    assert anchored["messages"][:-1] == baseline["messages"][:-1]

    monkeypatch.setattr(sys, "argv", [*argv, "--compare-history"])
    with pytest.raises(SystemExit) as error:
        run.main()
    assert error.value.code == 2
