"""校验讨论实验的样本、计量与权限。模型回答质量另行人工核对。"""
import json
import sys

import pytest

from core.common.api_providers import APIConfig
from core.common.cancellation import CancelToken
from core.generation import discussion, text_model
from core.generation.discussion_context import build_context
from core.generation.discussion_tools import run_tool
from core.generation.novel import DiscussionAccess, DiscussionRound, DiscussionTrace, Message, ToolExchange, Usage
from tools.novel_context_eval import run
from tools.novel_context_eval.cases import CASES, prepare


def test_fixed_inputs_and_private_rubrics(monkeypatch):
    monkeypatch.setattr(discussion, "discuss", lambda *_: pytest.fail("offline called model"))
    for name, case in CASES.items():
        first = run.run_case(name)
        assert first == run.run_case(name)
        assert "state" not in first and first["requests"][0]["actual_input"] is None
        snapshot, session = prepare(case)
        assert len(snapshot.documents) == 105 and len(session.turns) == case.turns
        ctx = build_context(snapshot, session, allow_tools=case.tools)
        assert all(case.rubric not in m.content for m in ctx.messages)
        if case.quote:
            assert ctx.quote_source == session.quote_source
        for item in first["evidence"]:
            assert item["text"] and item["text"] in "".join(d.text for d in snapshot.documents)


def test_visibility_and_control_groups():
    def body(name):
        case = CASES[name]
        ctx = build_context(*prepare(case), allow_tools=case.tools)
        return "\n".join(m.content for m in ctx.messages)

    assert "丙七" not in body("no-access") and "北堤钟房" not in body("chain")
    assert "出了岔子我来担" in body("followup")
    assert "第 80 章正文（未保存）" in body("revision")
    assert "第500只木箱" in body("local-full") and "第500只木箱" not in body("local-long")
    sizes = [run.run_case("history-" + k)["history_chars"] for k in ("short", "long", "pressure")]
    assert sizes[0] < sizes[1] < sizes[2]
    assert run.run_case("local-long")["fixture"] != run.run_case("local-full")["fixture"]


def test_lookup_variants():
    snapshot, session = prepare(CASES["chain-paged"])
    assert "榆九" not in "".join(m.content for m in build_context(snapshot, session, allow_tools=True).messages)
    first = run_tool(snapshot, "search_work", {"query": "丙七"}, CancelToken())
    assert first.data["next_offset"] == 20 and not any(s.chapter == 23 for s in first.sources)
    second = run_tool(snapshot, "search_work", {"query": "丙七", "offset": 20}, CancelToken())
    assert any(s.chapter == 23 and s.first_line == 3 for s in second.sources)
    short, long = [prepare(CASES[name])[0].document("chapters", 80).text
                   for name in ("exception", "exception-long")]
    assert long.startswith(short) and len(long) > 25000
    assert run.run_case("exception-long")["evidence"] == run.run_case("exception")["evidence"]


def test_pressure_is_per_attempt_and_includes_tools():
    call = ToolExchange("id", "read_chapter", '{"chapter":5}', "甲" * 300, True)
    trace = DiscussionTrace((), "demo", "test", "[]", "{}", (
        DiscussionRound(usage=Usage(prompt=79), calls=(call,)),
        DiscussionRound(usage=Usage(prompt=101))), 2)
    first, last = run.requests(trace, 100)
    assert first["actual_band"] == "below" and last["actual_band"] == "over"
    assert last["estimated_input"] > first["estimated_input"] + 150
    assert run.pressure(80, 100, 100)["actual_band"] == "near"
    assert run.pressure(90, None, 100)["actual_band"] is None
    assert run.pressure(90, 120, None)["actual_band"] is None


def test_capacity_replay_changes_system_and_tools_only_after_permission():
    trace = DiscussionTrace((Message("system", "关闭"), Message("user", "原问题")), "demo", "test", "[]", "{}",
                            (DiscussionRound(text="申请"), DiscussionRound(text="回答")), 2,
                            DiscussionAccess("allowed", "已开启", '[{"name":"read_chapter"}]'))
    first, followup = run.requests(trace, 100)
    question = {"role": "user", "content": "原问题"}
    assert first["estimated_input"] == run.estimate([{"role": "system", "content": "关闭"}, question], [], {})
    assert followup["estimated_input"] == run.estimate(
        [{"role": "system", "content": "已开启"}, question], [{"name": "read_chapter"}], {})


def test_off_switch_experiment_uses_limited_answer_without_grant(monkeypatch):
    from types import SimpleNamespace

    async def respond(config, messages, token, tools):
        assert not tools
        text = json.dumps(dict(type="request_work_access", answer="已有资料未给出编号。",
                               missing="铜牌编号", materials="第 5 章", reason="需要核对当时的描述。"))
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason="stop")])

    monkeypatch.setattr(text_model, "request_chat", respond)
    config = APIConfig("hosted-llm", "https://test.invalid", "test", "private-key", "chat")
    row = run.run_case("no-access", config=config)
    assert row["state"] == "review" and "未给出编号" in row["answer"]
    assert row["metrics"]["executed_calls"] == 0 and row["metrics"]["attempts"] == 1


def test_run_case_default_budget_allows_override_and_explicit_none(monkeypatch):
    monkeypatch.setattr(run, "estimate", lambda *_: 256_000)
    assert run.run_case("history-short")["requests"][0]["estimated_band"] == "near"
    assert run.run_case("history-short", budget=12_000)["requests"][0]["estimated_band"] == "over"
    assert run.run_case("history-short", budget=None)["requests"][0]["estimated_band"] is None


@pytest.mark.parametrize(("args", "budget"), [([], 256_000), (["--input-budget", "12000"], 12_000)])
def test_run_cli_records_effective_budget(tmp_path, monkeypatch, args, budget):
    output = tmp_path / "run"
    monkeypatch.setattr(sys, "argv", ["run", "--case", "chain", "--output", str(output), *args])
    run.main()

    record = json.loads((output / "chain-1.json").read_text(encoding="utf-8"))
    assert record["run"]["input_budget"] == budget


def test_p0_pairs(tmp_path, monkeypatch):
    output = tmp_path / "pairs"
    monkeypatch.setattr(sys, "argv", ["run", "--compare-p0", "--case", "chain", "--case", "no-access",
                                     "--repeat", "2", "--output", str(output)])
    run.main()
    for name in ("chain", "no-access"):
        for i in (1, 2):
            base, p0 = [json.loads((output / f"{name}-{i}-{v}.json").read_text(encoding="utf-8"))
                        for v in ("base", "p0")]
            assert base["fixture"] == p0["fixture"]
            assert base["first_request_hash"] == run.run_case(name)["first_request_hash"]
            assert (base["first_request_hash"] != p0["first_request_hash"]) == CASES[name].tools


def test_p1_deduplicates_only_identical_passages():
    from core.generation.discussion_tools import ToolResult

    first = {"source": {"stage": "chapters", "chapter": 1}, "text": "同一段"}
    result = ToolResult({"matches": [first, {"source": {"stage": "chapters", "chapter": 2},
                                               "text": "另一段"}]}, ("one", "two"))
    seen = {run.digest([first["source"], first["text"]])}
    filtered = run.deduplicate_tool_result(result, seen)
    assert [item["text"] for item in filtered.data["matches"]] == ["另一段"]
    assert filtered.data["deduplicated"] == 1
    assert filtered.sources == ("two",)


def test_answer_cannot_supply_its_own_evidence(monkeypatch):
    from types import SimpleNamespace

    async def respond(config, messages, token, tools):
        msg = SimpleNamespace(content="凭寄存签丁四，到北堤钟房领一枚铜哨。", tool_calls=[])
        return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")])

    monkeypatch.setattr(text_model, "request_chat", respond)
    config = APIConfig("hosted-llm", "https://test.invalid", "test", "private-key", "chat")
    row = run.run_case("chain", config=config)
    assert row["state"] == "review" and row["metrics"]["total_tokens"] is None
    assert not any(item["literal_present"] for item in row["evidence"])
    assert "private-key" not in json.dumps(row)


def test_live_requires_selection_and_does_not_overwrite(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["run", "--live"])
    with pytest.raises(SystemExit):
        run.main()
    monkeypatch.setattr(sys, "argv", ["run", "--output", str(tmp_path)])
    with pytest.raises(FileExistsError):
        run.main()
