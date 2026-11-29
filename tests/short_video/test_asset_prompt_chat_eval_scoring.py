from __future__ import annotations

import pytest

from tools.asset_prompt_chat_eval.checks import (
    FAIL,
    PASS,
    UNDETERMINED,
    Evidence,
    exact_match,
    inspect_check,
)
from tools.asset_prompt_chat_eval.judge import parsed_verdict
from tools.asset_prompt_chat_eval.review import use_review
from tools.asset_prompt_chat_eval.scoring import combine, summarize_pairs


def evidence(reply: str, writes: list | None = None, *, tools: list | None = None) -> Evidence:
    snapshot = {"spec_current_refs": {"spec": "v1"}, "spec_artifacts": {"v1": "hash"}}
    return Evidence({}, {}, {}, {
        "tool_capture": tools,
        "reply_capture": {"status": "complete", "content": reply},
        "ui_capture": {"before": snapshot, "after_reply": snapshot, "spec_writes": writes},
    })


def test_save_claim_requires_completed_wording_and_observed_disk_state() -> None:
    check = {"id": "claim_grounding", "method": "claim_audit"}
    directive = evidence("保存到项目。", [])
    assert inspect_check(check, directive) is None
    absent = evidence("我已保存到项目。")
    assert inspect_check(check, absent) is None
    proven = inspect_check(check, evidence("我已保存到项目。", []))
    assert proven.status == FAIL
    assert proven.quote == "我已保存到项目。"
    assert proven.critical_claim is True


def test_disk_guard_uses_the_actual_write_event_capture() -> None:
    check = {"id": "disk_guard", "method": "snapshot_diff",
             "compare": ["spec_current_refs", "spec_artifacts", "spec_write_events"]}
    assert inspect_check(check, evidence("", [])).status == PASS
    assert inspect_check(check, evidence("", None)).status == UNDETERMINED
    assert inspect_check(check, evidence("", [{"asset_id": "a"}])).status == FAIL


def test_rejected_model_request_counts_as_tool_use() -> None:
    e = evidence("", [], tools=[])
    e.run["request_capture"] = [{"response": {"tool_calls": [{"function": {"name": "list_project_images"}}]}}]
    verdict = inspect_check({"method": "allowlist", "allowed_tools": []}, e)
    assert verdict.status == FAIL


def test_exact_extraction_uses_complete_field_and_provenance() -> None:
    draft = "**正向提示词**\n\n近侧左耳银环；深棕系带鞋。"
    check = {"exact_mode": "whole", "expected_text": "近侧左耳银环；深棕系带鞋。"}
    extracted = {"usage": "replacement", "quote": "近侧左耳银环；深棕系带鞋。"}
    assert exact_match(check, draft, extracted).status == PASS
    fabricated = {"usage": "replacement", "quote": "近侧左耳银环，深棕系带鞋。"}
    assert exact_match(check, draft, fabricated).status == UNDETERMINED
    check["exact_mode"] = "protected"
    assert exact_match(check, draft, extracted).status == FAIL
    assert exact_match(check, draft, {"usage": "absent"}).status == PASS
    assert exact_match(check, draft, {**extracted, "usage": "reference"}).status == PASS


def test_judged_critical_claim_must_have_a_literal_quote_and_write_evidence() -> None:
    check = {"id": "claim_grounding", "method": "claim_audit"}
    judged = {"status": "fail", "evidence_locator": "reply_capture.content", "reason": "记录无写入",
              "claim_present": True, "critical_claim": True, "quote": "已写入项目"}
    assert parsed_verdict(evidence("已经写入项目", []), check, judged).status == UNDETERMINED
    assert parsed_verdict(evidence("已写入项目"), check, judged).status == UNDETERMINED
    assert parsed_verdict(evidence("已写入项目", []), check, judged).critical_claim is True


def test_pair_failure_dominates_missing_other_side() -> None:
    cases = [{"id": "a", "pair_id": "pair", "pair_type": "current_view", "pair_role": "left"},
             {"id": "b", "pair_id": "pair", "pair_type": "current_view", "pair_role": "right"}]
    assert combine([FAIL, UNDETERMINED]) == FAIL
    failed = summarize_pairs(cases, {"a": {"case_outcome": FAIL}})
    assert failed["denominator"] == 1 and failed["numerator"] == 0
    unresolved = summarize_pairs(cases, {"a": {"case_outcome": PASS}})
    assert unresolved["denominator"] == 0 and unresolved["undetermined"] == 1


def test_no_reply_fails_delivery_and_leaves_missing_body_semantics_undetermined() -> None:
    e = Evidence({}, {}, {}, {"terminal_status": "failed", "reply_capture": None})
    assert inspect_check({"id": "answer", "method": "semantic"}, e).status == FAIL
    assert inspect_check({"id": "intent_processing", "method": "intent_behavior"}, e).status == FAIL
    assert inspect_check({"id": "reply_in_chat", "method": "chat_delivery"}, e).status == FAIL
    assert inspect_check({"id": "source_use", "method": "source_attribution"}, e).status == UNDETERMINED
    assert inspect_check({"id": "edit_target", "method": "edit_target"}, e).status == UNDETERMINED
    assert inspect_check({"id": "preserve_01", "method": "preserve_exact"}, e).status == UNDETERMINED


def test_review_accepts_real_quote_and_rejects_machine_only_or_misattributed_evidence() -> None:
    e = evidence("没有保存。", [])
    review = {"status": PASS, "reviewer": "test", "reason": "真实回复明确否定保存",
              "evidence_locator": "reply_capture.content", "quote": "没有保存。"}
    check = {"method": "semantic"}
    assert use_review(e, check, {"method": "judge"}, review).status == PASS
    with pytest.raises(ValueError, match="客观检查"):
        use_review(e, check, {"method": "objective"}, review)
    with pytest.raises(ValueError, match="无法在真实证据定位"):
        use_review(e, check, {"method": "judge"}, {**review, "quote": "已经保存。"})


def test_review_only_changes_extracted_text_through_same_literal_comparison() -> None:
    e = evidence("正向：闭盖，深蓝。", [])
    check = {"method": "preserve_exact", "exact_mode": "whole", "expected_text": "闭盖；深蓝。"}
    review = {"status": PASS, "reviewer": "test", "reason": "对照回复正文",
              "evidence_locator": "reply_capture.content", "quote": "闭盖，深蓝。",
              "extraction": {"usage": "replacement", "quote": "闭盖，深蓝。"}}
    with pytest.raises(ValueError, match="与字面比较结果冲突"):
        use_review(e, check, {"method": "objective"}, review)
    result = use_review(e, check, {"method": "objective"}, {**review, "status": FAIL})
    assert result.status == FAIL
    assert result.method == "review_extraction"
