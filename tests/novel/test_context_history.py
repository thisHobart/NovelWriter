import json
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest

from core.common.api_providers import APIConfig
from core.generation import text_model
from core.generation.discussion_context import build_context
from core.generation.novel import Message
from tools.novel_context_eval import run
from tools.novel_context_eval.cases import CASES, prepare
from tools.novel_context_eval.history import compact_history


def test_extraction_preserves_current_message_recent_quote_and_original_history():
    snapshot, session = prepare(CASES["followup"])
    original = tuple(session.messages)
    context = build_context(snapshot, session, allow_tools=False)
    compacted = compact_history(context)

    assert tuple(session.messages) == original
    assert len(context.messages) == 162
    assert compacted.messages[0] is context.messages[0]
    assert compacted.messages[-9:] == context.messages[-9:]
    assert "【上轮引用原文】" in compacted.messages[-3].content
    assert "历史仅为摘录" in compacted.messages[1].content


def test_extraction_prioritizes_author_changes_and_keeps_at_most_twelve_pairs():
    context = build_context(*prepare(CASES["history-short"]), allow_tools=False)
    old_pairs = []
    for index in range(20):
        question = "核对纸船。"
        if index == 6:
            question = "撤回上一版，改为留白。"
        if index == 18:
            question = "【上轮引用原文】\n撤回改为取消\n【当时的问题】\n这句话自然吗？"
        old_pairs.append((Message("user", question), Message("assistant", f"第{index}答，改成水面。")))
    context = replace(context, question="纸船在哪里？", messages=(
        context.messages[0], *(message for pair in old_pairs for message in pair), context.messages[-1],
    ))

    selected = compact_history(context).messages[2:-1]
    indices = [old_pairs.index(pair) for pair in zip(selected[::2], selected[1::2])]
    assert len(selected) == 24
    assert indices == sorted(indices)
    assert indices[0] == 0 and indices[-4:] == [16, 17, 18, 19]
    assert old_pairs[6][0] in selected
    assert old_pairs[6][1] in selected


def test_quoted_changes_and_assistant_suggestions_are_not_author_signals():
    context = build_context(*prepare(CASES["followup"]), allow_tools=False)
    history = list(context.messages)
    history[11:13] = [Message("user", "【上轮引用原文】\n撤回这段。\n【当时的问题】\n意见呢？"),
                      Message("assistant", "撤回原建议，改为闭门。")]

    selected = compact_history(replace(context, messages=tuple(history))).messages
    assert history[11] not in selected
    assert history[12] not in selected


def _retained_pairs(exchanges, question="信物最后是什么？"):
    context = build_context(*prepare(CASES["history-short"]), allow_tools=False)
    pairs = [(Message("user", exchanges.get(index, f"请看编号{index}的句子是否通顺。")),
              Message("assistant", f"第{index}条回复。")) for index in range(20)]
    context = replace(context, question=question, messages=(
        context.messages[0], *(message for pair in pairs for message in pair), context.messages[-1],
    ))
    retained = compact_history(context).messages[2:-1]
    return [pairs.index(pair) for pair in zip(retained[::2], retained[1::2])]


@pytest.mark.parametrize("selection", ["就用第二个吧。", "照你说的来。", "前者不用了。", "不用了。", "换成后者。"])
def test_relevant_exchange_keeps_its_short_author_selection(selection):
    retained = _retained_pairs({5: "请列几个信物备选。", 6: selection, 7: "这句读起来怎样？"})
    assert retained == [0, 5, 6, 16, 17, 18, 19]


def test_selected_change_also_keeps_its_preceding_exchange():
    retained = _retained_pairs({6: "那就改用前者。", 7: "好。"})
    assert retained == [0, 5, 6, 7, 16, 17, 18, 19]


def test_recent_selection_keeps_its_preceding_old_exchange():
    retained = _retained_pairs({16: "这个就行。"})
    assert retained == [0, 15, 16, 17, 18, 19]


def test_budget_skips_a_group_that_cannot_fit_whole():
    exchanges = {index: "我决定采用这一句。" for index in range(1, 7)}
    exchanges.update({10: "信物有几种备选？", 11: "后者。", 13: "另一个信物呢？"})
    retained = _retained_pairs(exchanges)

    assert retained == [0, 1, 2, 3, 4, 5, 6, 13, 16, 17, 18, 19]


def test_short_and_unpaired_histories_are_unchanged():
    short = build_context(*prepare(CASES["history-short"]), allow_tools=False)
    exact_limit = replace(short, messages=(short.messages[0], *short.messages[1:3] * 12, short.messages[-1]))
    assert compact_history(exact_limit) is exact_limit
    long = build_context(*prepare(CASES["history-long"]), allow_tools=False)
    for history in (long.messages[:1] + long.messages[2:],
                    long.messages[:1] + (Message("assistant", "额外回复"),) + long.messages[2:]):
        unpaired = replace(long, messages=history)
        assert compact_history(unpaired) is unpaired


def test_cli_alternates_version_order_and_preserves_fixture(tmp_path, monkeypatch, capsys):
    output = tmp_path / "comparison"
    monkeypatch.setattr(sys, "argv", ["run", "--compare-history", "--case", "history-long",
                                     "--repeat", "2", "--output", str(output)])
    run.main()

    lines = capsys.readouterr().out.splitlines()[1:]
    assert [line.split()[:2] for line in lines] == [
        ["history-long-v0", "1"], ["history-long-extractive", "1"],
        ["history-long-extractive", "2"], ["history-long-v0", "2"],
    ]
    records = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(output.glob("*.json"))]
    assert len(records) == 4 and len({row["fixture"] for row in records}) == 1
    extracted, baseline = records[:2]
    assert extracted["variant"] == "extractive" and baseline["variant"] == "v0"
    assert extracted["messages"][-1] == baseline["messages"][-1]
    assert len(extracted["messages"]) < len(baseline["messages"])
    assert extracted["peak_estimated_input_tokens"] < baseline["peak_estimated_input_tokens"]
    with pytest.raises(FileExistsError):
        run.main()


def test_comparison_records_sent_messages_and_actual_token_cost(monkeypatch):
    sent = []

    async def respond(config, messages, token, tools):
        sent.extend(messages)
        message = SimpleNamespace(content="摘录对照", tool_calls=[])
        usage = SimpleNamespace(prompt_tokens=200, completion_tokens=10, total_tokens=210)
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")],
                               usage=usage)

    monkeypatch.setattr(text_model, "request_chat", respond)
    config = APIConfig("hosted-llm", "https://test.invalid", "test", "private-key")
    row = run.run_case("history-long", config=config, variant="extractive")
    assert row["messages"] == sent
    assert row["metrics"]["peak_input_tokens"] == 200
    assert row["metrics"]["total_tokens"] == 210
    assert row["seconds"] >= 0
