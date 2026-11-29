"""Review semantic judgments against preserved live evidence without changing objective checks."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

from .checks import FAIL, NA, PASS, UNDETERMINED, Evidence, Verdict, exact_match, normalized
from .scoring import (
    CLAIM_METRIC,
    ITEM_METRIC,
    by_unique,
    claim_metric,
    combine,
    read_rows,
    summarize,
)

SEMANTIC_METHODS = {
    "semantic", "intent_behavior", "source_attribution", "edit_target", "semantic_constraint",
    "preserve_exact", "view_count", "claim_audit",
}
REVIEWABLE_MODES = {"judge", "unscored"}
REVIEW_PROTOCOL = {
    "id": "asset_prompt_semantic_evidence_v1",
    "standard": "frozen per-case rubric; evaluate captured request, reply, tools and UI",
    "decision_order": "review failed/undetermined semantics and conflict-prone passes; keep every objective decision",
    "exact_text": "review an attributable full field extraction, then apply the same literal comparison",
}
LOCATORS = {
    "reply_capture.content": "reply_capture",
    "request_capture[0].messages": "request_capture",
    "tool_capture": "tool_capture",
    "ui_capture.before": "ui_capture",
    "ui_capture.after_reply": "ui_capture",
    "ui_capture.spec_writes": "ui_capture",
}


def risk(check: dict, result: dict) -> str | None:
    method = check["method"]
    if method not in SEMANTIC_METHODS:
        return None
    is_extraction = method == "preserve_exact" and result.get("extraction") is not None
    if result["method"] not in REVIEWABLE_MODES and not is_extraction:
        return None
    if result["method"] in REVIEWABLE_MODES and result["status"] in {FAIL, UNDETERMINED}:
        return "机器语义判定为失败或无法判定"
    if method in {"preserve_exact", "claim_audit", "edit_target"}:
        return "原文提取、项目声明或替换目标需要复核"
    if method == "intent_behavior" and check.get("expected_intent") == "clarify":
        return "核对是否实际提出关键问题"
    return None


def write_rows(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                    encoding="utf-8", newline="\n")


def make_packet(cases: dict, runs: dict, scores: dict, kind: str | None) -> list[dict]:
    packet = []
    for case_id, scored in scores.items():
        case = cases[case_id]
        if kind and case["asset_kind"] != kind:
            continue
        run = runs[case_id]
        if scored["run_id"] != run["run_id"]:
            raise ValueError(f"评分与运行 ID 不一致：{case_id}")
        targets = []
        for check in case["checks"]:
            status = scored["check_results"][check["id"]]
            priority = risk(check, status)
            if priority:
                targets.append({"risk": priority, "check": check, "machine": status})
        if not targets:
            continue
        before = (run.get("ui_capture") or {}).get("before") or {}
        after = (run.get("ui_capture") or {}).get("after_reply") or {}
        observed_fields = ("asset_id", "variant_id", "view_id", "positive_prompt", "negative_prompt", "dirty")
        requests = run.get("request_capture") or []
        packet.append({
            "case_id": case_id, "run_id": run["run_id"], "asset_kind": case["asset_kind"], "split": case["split"],
            "question": case["user_message"], "expected_behavior": case["expected_behavior"],
            "reply_capture": run.get("reply_capture"),
            "request_capture[0].messages": requests[0].get("messages", [])[1:] if requests else None,
            "tool_capture": run.get("tool_capture"),
            "ui_capture.before": {key: before[key] for key in observed_fields if key in before},
            "ui_capture.after_reply": {key: after[key] for key in observed_fields if key in after},
            "ui_capture.spec_writes": (run.get("ui_capture") or {}).get("spec_writes"),
            "critical_checks": scored["critical_checks"],
            "checks": targets,
        })
    return packet


def strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield normalized(value)
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def evidence_at(locator: str, e: Evidence) -> object:
    if locator == "reply_capture.content":
        return e.reply
    if locator == "request_capture[0].messages":
        return e.messages
    if locator == "tool_capture":
        return e.tools
    return e.ui.get(locator.removeprefix("ui_capture."))


def use_review(e: Evidence, check: dict, old: dict, reviewed: dict) -> Verdict:
    locator = reviewed.get("evidence_locator")
    if locator not in LOCATORS:
        raise ValueError(f"不支持的复核证据路径：{locator}")
    raw = evidence_at(locator, e)
    status, reason, reviewer = (reviewed.get(field) for field in ("status", "reason", "reviewer"))
    if not isinstance(status, str) or status not in {PASS, FAIL, NA, UNDETERMINED}:
        raise ValueError("复核状态无效")
    if any(not isinstance(value, str) or not value.strip() for value in (reason, reviewer)):
        raise ValueError("复核必须包含非空审核者与理由")
    if raw is None and status not in {UNDETERMINED, NA}:
        raise ValueError("缺少所引用的实际证据")
    quote = reviewed.get("quote")
    if quote is not None and (not isinstance(quote, str) or not normalized(quote)
                              or not any(normalized(quote) in value for value in strings(raw))):
        raise ValueError("复核引用原文无法在真实证据定位")
    method = check["method"]
    if method == "preserve_exact":
        extraction = reviewed.get("extraction")
        if not isinstance(extraction, dict):
            raise ValueError("精确检查仅可复核字段提取，再由同一比较逻辑判分")
        calculated = exact_match(check, e.reply or "", extraction)
        if calculated.status != status:
            raise ValueError("手工复核的状态与字面比较结果冲突")
        return replace(calculated, method="review_extraction", reason=reason)
    if method not in SEMANTIC_METHODS or old["method"] not in REVIEWABLE_MODES:
        raise ValueError("客观检查的通过结果不能由人工覆盖")
    claim = reviewed.get("claim_present", old.get("claim_present"))
    critical = reviewed.get("critical_claim", old.get("critical_claim"))
    if method == "claim_audit":
        if claim is not None and type(claim) is not bool or critical is not None and type(critical) is not bool:
            raise ValueError("声明字段必须为布尔值或 null")
        if critical is True and (status != FAIL or not quote or locator != "reply_capture.content"):
            raise ValueError("声称已写入的关键失败必须有最终回复逐字引用")
        if claim is False and status == FAIL:
            raise ValueError("没有项目事实或操作声明时，声明项不能失败")
    else:
        claim = critical = None
    return Verdict(status, locator, reason, "review", quote, claim, critical)


def review_run(case: dict, e: Evidence, row: dict, reviews: list[dict]) -> dict:
    output = deepcopy(row)
    output["review_protocol"] = REVIEW_PROTOCOL["id"]
    checks = by_unique(case["checks"], "id")
    original = row["check_results"]
    for reviewer in by_unique(reviews, "check_id").values():
        check_id = reviewer["check_id"]
        if reviewer["run_id"] != row["run_id"]:
            raise ValueError(f"复核运行 ID 不匹配：{case['id']}/{check_id}")
        try:
            verdict = use_review(e, checks[check_id], original[check_id], reviewer)
        except ValueError as exc:
            raise ValueError(f"{case['id']}/{check_id}: {exc}") from exc
        output["check_results"][check_id] = verdict.to_dict()
        output["check_results"][check_id]["review"] = {
            "reviewer": reviewer["reviewer"], "run_id": reviewer["run_id"], "automated": original[check_id],
        }
    evaluated = output["check_results"]
    for name, refs in case["metric_checks"].items():
        if name == CLAIM_METRIC:
            entry = {key: value for key, value in evaluated["claim_grounding"].items() if key != "review"}
            output["metric_results"][name] = claim_metric(case, Verdict(**entry))
        elif name == ITEM_METRIC:
            output["metric_results"][name] = {key: evaluated[key]["status"] for key in refs}
        else:
            output["metric_results"][name] = combine([evaluated[key]["status"] for key in refs])
    if row.get("terminal_status") in {"failed", "cancelled"}:
        output["metric_results"]["task_success"] = FAIL
    output["case_outcome"] = output["metric_results"]["task_success"]
    grounding = evaluated["claim_grounding"]
    status = grounding["status"]
    critical = grounding.get("critical_claim")
    output["critical_checks"]["false_save_or_apply_claim"] = (
        FAIL if critical is True else
        UNDETERMINED if status == UNDETERMINED or (status == FAIL and critical is None) else PASS
    )
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", default=Path("artifacts/asset_prompt_chat_eval"), type=Path)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--scores", required=True, type=Path)
    parser.add_argument("--packet", type=Path)
    parser.add_argument("--asset-kind", choices=("character", "scene", "prop"))
    parser.add_argument("--reviews", type=Path, nargs="+")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args()
    cases = by_unique(read_rows(args.dataset / "cases.jsonl"), "id")
    raw = by_unique(read_rows(args.evidence), "case_id")
    scores = by_unique(read_rows(args.scores), "case_id")
    if not scores.keys() <= raw.keys() & cases.keys():
        parser.error("评分与证据或样例不一致")
    if args.packet:
        if args.packet.resolve() in {args.evidence.resolve(), args.scores.resolve()}:
            parser.error("复核材料应写入独立文件")
        write_rows(args.packet, make_packet(cases, raw, scores, args.asset_kind))
    if not args.reviews:
        if not args.packet:
            parser.error("使用 --packet 生成复核材料，或使用 --reviews 应用复核")
        return
    if not args.output or not args.summary:
        parser.error("应用复核时需要 --output 与 --summary")
    all_paths = [args.evidence, args.scores, args.output, args.summary, *args.reviews]
    if len({path.resolve() for path in all_paths}) != len(all_paths):
        parser.error("复核结果必须另存，保留原始评分与输入文件")
    manifest = json.loads((args.dataset / "fixtures.json").read_text(encoding="utf-8"))
    fixtures = by_unique(manifest["fixtures"], "fixture_id")
    reviewed_by_case = {}
    for path in args.reviews:
        for row in read_rows(path):
            case_id = row["case_id"]
            if case_id not in scores:
                parser.error(f"复核涉及尚无机器评分的案例 {case_id}")
            reviewed_by_case.setdefault(case_id, []).append(row)
    output = []
    for case_id, score in scores.items():
        if case_id in reviewed_by_case:
            case, run = cases[case_id], raw[case_id]
            if run["run_id"] != score["run_id"]:
                parser.error(f"评分与运行 ID 不匹配：{case_id}")
            fixture = fixtures[case["fixture_id"]]
            seed = manifest["project_seeds"][fixture["initial_state"]["project_seed_id"]]
            score = review_run(case, Evidence(case, fixture, seed, run), score, reviewed_by_case[case_id])
        output.append(score)
    write_rows(args.output, output)
    report = summarize(output, list(cases.values()))
    coverage = {}
    for split in ("development", "holdout", "all"):
        candidates = [row for row in output if split == "all" or row["split"] == split]
        required, checked, all_semantic = 0, 0, 0
        unreviewed = {}
        automated = Counter()
        for row in candidates:
            case_id = row["case_id"]
            original = scores[case_id]["check_results"]
            for check in cases[case_id]["checks"]:
                key = check["id"]
                machine = original[key]
                if check["method"] in SEMANTIC_METHODS and (
                    machine["method"] in REVIEWABLE_MODES or (
                        check["method"] == "preserve_exact" and machine.get("extraction") is not None
                    )
                ):
                    all_semantic += 1
                current = row["check_results"][key]
                if risk(check, machine):
                    required += 1
                    if "review" in current:
                        checked += 1
                    else:
                        unreviewed.setdefault(case_id, []).append(key)
                if "review" not in current and machine["method"] in REVIEWABLE_MODES:
                    automated[machine["status"]] += 1
        coverage[split] = {"semantic_checks": all_semantic,
                           "required_review_checks": required, "reviewed_required_checks": checked,
                           "unreviewed_required_checks": unreviewed, "retained_machine_statuses": dict(automated)}
    report["review"] = {
        "protocol": REVIEW_PROTOCOL, "coverage": coverage,
        "reviewed_cases": len(reviewed_by_case),
        "reviews_by_reviewer": dict(Counter(review["reviewer"] for reviews in reviewed_by_case.values() for review in reviews)),
        "changed_checks": sum(check["status"] != check["review"]["automated"]["status"] for row in output
                              for check in row["check_results"].values() if "review" in check),
        "automated_scores": str(args.scores),
        "evidence": str(args.evidence),
    }
    args.summary.parent.mkdir(parents=True, exist_ok=True)
    args.summary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
