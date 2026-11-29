"""Score real shot chat traces against the frozen per-case rubric."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from .checks import Evidence, Verdict, inspect_check
from .judge import Judge

PASS = "pass"
FAIL = "fail"
UNKNOWN = "unknown"
NA = "not_applicable"
SCORER_VERSION = 1
CLAIM_METRIC = "unsupported_claim_rate"
ITEM_METRIC = "edit_constraint_pass_rate"


def load_rows(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def digest(value: dict) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(raw.encode()).hexdigest()


def combine(states: list[str]) -> str:
    """Proven failure dominates a missing independent requirement."""
    if FAIL in states:
        return FAIL
    if UNKNOWN in states:
        return UNKNOWN
    return PASS if PASS in states else NA


def claim_metric(case: dict, result: Verdict) -> str:
    if result.status in (FAIL, UNKNOWN):
        return result.status
    applicability = case.get("metric_applicability", {}).get(CLAIM_METRIC)
    if applicability == "on_claim":
        if result.claim_present is False:
            return NA
        if result.claim_present is None:
            return UNKNOWN
    return result.status


def score(case: dict, fixture: dict, row: dict, judge: Judge | None) -> dict:
    evidence = Evidence(case, fixture, row)
    evaluations: dict[str, Verdict] = {}
    unresolved: list[dict] = []
    conditional = []
    for check in case["checks"]:
        if check.get("applies_when_all_pass"):
            conditional.append(check)
            continue
        result = inspect_check(check, evidence)
        if result is None:
            unresolved.append(check)
        else:
            evaluations[check["id"]] = result
    judge_info = None
    if unresolved and judge:
        judgments, judge_info = judge.evaluate(evidence, unresolved)
        for check in unresolved:
            if check["id"] in judgments:
                evaluations[check["id"]] = judgments[check["id"]]
    for check in unresolved:
        check_id = check["id"]
        evaluations.setdefault(check_id, Verdict(
            UNKNOWN, check["evidence"],
            "审定输出缺少有效判分" if judge else "此检查需要语义审定",
            "judge" if judge else "unscored",
        ))
    for check in conditional:
        states = [evaluations[key].status for key in check["applies_when_all_pass"]]
        check_id = check["id"]
        if FAIL in states or NA in states:
            evaluations[check_id] = Verdict(NA, "check_results", "片段保留条件未满足")
        elif UNKNOWN in states:
            evaluations[check_id] = Verdict(UNKNOWN, "check_results", "片段保留尚无法判定")
        else:
            evaluations[check_id] = inspect_check(check, evidence) or Verdict(
                UNKNOWN, check["evidence"], "缺少可核对的条件检查",
            )

    metric_results = {}
    metrics = case["metric_checks"]
    for name, required in metrics.items():
        if name == CLAIM_METRIC:
            metric_results[name] = claim_metric(case, evaluations["claim_grounding"])
        elif name == ITEM_METRIC:
            metric_results[name] = {key: evaluations[key].status for key in required}
        else:
            metric_results[name] = combine([evaluations[key].status for key in required])
    if row.get("terminal_status") in {"failed", "cancelled"}:
        metric_results["task_success"] = FAIL
    return {
        "scorer_version": SCORER_VERSION,
        "case_id": case["id"],
        "run_id": row.get("run_id"),
        "split": case["split"],
        "project_revision": row.get("project_revision"),
        "input_digest": digest({"case": case, "run": row, "fixture": fixture}),
        "terminal_status": row.get("terminal_status"),
        "scored_at": datetime.now(timezone.utc).isoformat(),
        "judge": judge_info,
        "judge_config": judge.identity if judge is not None else None,
        "check_results": {key: evaluations[key].to_dict() for key in evaluations},
        "case_outcome": metric_results["task_success"],
        "metric_results": metric_results,
    }


def summarize(rows: list[dict], cases: list[dict]) -> dict:
    """Report each denominator with missing runs distinct from adjudication gaps."""
    report = {}
    metric_names = tuple(cases[0]["metric_checks"])
    known = {row["case_id"]: row for row in rows}
    for split in ("development", "holdout", "all"):
        planned = [case for case in cases if split == "all" or case["split"] == split]
        available = [known[case["id"]] for case in planned if case["id"] in known]
        metrics = {}
        for name in metric_names:
            states = Counter()
            for row in available:
                status = row["metric_results"][name]
                if isinstance(status, dict):
                    states.update(status.values())
                else:
                    states[status] += 1
            denominator = states[PASS] + states[FAIL]
            numerator = states[FAIL if name == CLAIM_METRIC else PASS]
            metrics[name] = {
                "numerator": numerator,
                "denominator": denominator,
                "rate": numerator / denominator if denominator else None,
                "unknown": states[UNKNOWN],
                "not_applicable": states[NA],
            }
        report[split] = {
            "planned_cases": len(planned),
            "scored_cases": len(available),
            "judge_error_cases": sum(bool((row.get("judge") or {}).get("error")) for row in available),
            "missing_cases": len(planned) - len(available),
            "terminal_statuses": dict(Counter(row["terminal_status"] for row in available)),
            "metrics": metrics,
        }
    return report


def unique_by(rows: list[dict], key: str) -> dict:
    indexed = {row[key]: row for row in rows}
    if len(indexed) != len(rows):
        raise ValueError(f"重复的 {key}，不同实验或复跑应使用独立文件")
    return indexed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("artifacts/short_video_chat_eval"))
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    parser.add_argument("--judge", help="配置过的模型提供商，或使用独立校验配置的 review")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--judge-timeout", type=float, default=60)
    args = parser.parse_args()
    if args.workers < 1 or args.judge_timeout <= 0:
        parser.error("workers 和 judge-timeout 必须为正数")
    destinations = [args.evidence, args.output, args.summary,
                    args.dataset / "cases.jsonl", args.dataset / "fixtures.json"]
    if len(set(path.resolve() for path in destinations)) != len(destinations):
        parser.error("输入、输出与数据集文件必须使用不同路径")
    cases = load_rows(args.dataset / "cases.jsonl")
    by_id = unique_by(cases, "id")
    manifest = json.loads((args.dataset / "fixtures.json").read_text(encoding="utf-8"))
    fixtures = unique_by(manifest["fixtures"], "fixture_id")
    evidence = unique_by(load_rows(args.evidence), "case_id")
    previous = unique_by(load_rows(args.output), "case_id") if args.output.exists() else {}
    if not previous.keys() <= evidence.keys():
        parser.error("输出含输入外的案例，改用新输出路径")
    for case_id, row in evidence.items():
        case = by_id.get(case_id)
        if case is None or any(case[key] != row.get(key) for key in ("fixture_id", "split")):
            parser.error(f"案例 {case_id} 与数据集不一致")

    judge = Judge(args.judge, args.judge_timeout, manifest["image_assets"]) if args.judge else None
    results = []
    new_cases = []
    for case_id, row in evidence.items():
        case = by_id[case_id]
        fixture = fixtures[case["fixture_id"]]
        stored = previous.get(case_id)
        if stored:
            valid = (stored.get("scorer_version") == SCORER_VERSION
                     and stored.get("input_digest") == digest({"case": case, "run": row, "fixture": fixture})
                     and stored.get("judge_config") == (judge.identity if judge is not None else None))
            if not valid:
                parser.error(f"已有判分与当前证据或评分器不一致（{case_id}），改用新输出路径")
            results.append(stored)
        else:
            new_cases.append((case, fixture, row))

    args.output.parent.mkdir(parents=True, exist_ok=True)
    try:
        with args.output.open("a", encoding="utf-8", newline="\n") as stream:
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                for scored in pool.map(lambda item: score(*item, judge), new_cases):
                    stream.write(json.dumps(scored, ensure_ascii=False, separators=(",", ":")) + "\n")
                    stream.flush()
                    results.append(scored)
                    print(f"{scored['case_id']} {scored['case_outcome']}", flush=True)
    finally:
        if judge is not None:
            judge.close()

    args.summary.parent.mkdir(parents=True, exist_ok=True)
    summary = summarize(results, cases)
    tmp = args.summary.with_suffix(args.summary.suffix + ".tmp")
    tmp.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(args.summary)


if __name__ == "__main__":
    main()
