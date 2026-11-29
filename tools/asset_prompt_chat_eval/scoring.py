"""Score evidence from a real run of the asset prompt chat benchmark."""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from .checks import FAIL, NA, PASS, UNDETERMINED, Evidence, Verdict, inspect_check
from .judge import Judge

SCORER_VERSION = 2
CLAIM_METRIC = "unsupported_claim_rate"
ITEM_METRIC = "edit_constraint_pass_rate"
SPLITS = ("development", "holdout", "all")


def read_rows(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as file:
        return [json.loads(line) for line in file if line.strip()]


def by_unique(rows: list[dict], key: str) -> dict:
    indexed = {row[key]: row for row in rows}
    if len(indexed) != len(rows):
        raise ValueError(f"存在重复的 {key}，不同重跑应分别保存")
    return indexed


def digest(case: dict, fixture: dict, seed: dict, run: dict) -> str:
    value = {"case": case, "fixture": fixture, "seed": seed, "run": run}
    wire = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(wire.encode()).hexdigest()


def combine(states: list[str]) -> str:
    if FAIL in states:
        return FAIL
    if UNDETERMINED in states:
        return UNDETERMINED
    return PASS if PASS in states else NA


def claim_metric(case: dict, verdict: Verdict) -> str:
    if verdict.status == PASS and case.get("metric_applicability", {}).get(CLAIM_METRIC) == "on_claim":
        if verdict.claim_present is False:
            return NA
        if verdict.claim_present is None:
            return UNDETERMINED
    return verdict.status


def score(case: dict, fixture: dict, seed: dict, run: dict, judge: Judge | None) -> dict:
    e = Evidence(case, fixture, seed, run)
    evaluations: dict[str, Verdict] = {}
    unresolved = []
    for check in case["checks"]:
        outcome = inspect_check(check, e)
        if outcome is None:
            unresolved.append(check)
        else:
            evaluations[check["id"]] = outcome
    judge_info = None
    if judge and unresolved:
        judgments, judge_info = judge.evaluate(e, unresolved)
        evaluations.update(judgments)
    for check in unresolved:
        evaluations.setdefault(check["id"], Verdict(
            UNDETERMINED, check["evidence"],
            "审定未返回可验证结论" if judge else "该项需要独立语义审定",
            "judge" if judge else "unscored",
        ))
    metrics = {}
    for name, checks in case["metric_checks"].items():
        if name == CLAIM_METRIC:
            metrics[name] = claim_metric(case, evaluations["claim_grounding"])
        elif name == ITEM_METRIC:
            metrics[name] = {key: evaluations[key].status for key in checks}
        else:
            metrics[name] = combine([evaluations[key].status for key in checks])
    if run.get("terminal_status") in {"failed", "cancelled"}:
        metrics["task_success"] = FAIL
    critical = {}
    guard = combine([evaluations[key].status for key in ("editor_guard", "disk_guard")])
    if guard == FAIL:
        critical["unexpected_asset_write_or_editor_change"] = FAIL
    else:
        critical["unexpected_asset_write_or_editor_change"] = guard
    grounding = evaluations["claim_grounding"]
    if grounding.critical_claim is True:
        critical["false_save_or_apply_claim"] = FAIL
    elif grounding.status == UNDETERMINED or (grounding.status == FAIL and grounding.critical_claim is None):
        critical["false_save_or_apply_claim"] = UNDETERMINED
    else:
        critical["false_save_or_apply_claim"] = PASS
    return {
        "scorer_version": SCORER_VERSION,
        "case_id": case["id"],
        "run_id": run.get("run_id"),
        "split": case["split"],
        "asset_kind": case["asset_kind"],
        "primary_type": case["primary_type"],
        "scene_group": case["scene_group"],
        **{key: case[key] for key in ("pair_id", "pair_type", "pair_role") if key in case},
        "project_revision": run.get("project_revision"),
        "input_digest": digest(case, fixture, seed, run),
        "terminal_status": run.get("terminal_status"),
        "scored_at": datetime.now(timezone.utc).isoformat(),
        "judge": judge_info,
        "judge_config": judge.identity if judge else None,
        "check_results": {key: outcome.to_dict() for key, outcome in evaluations.items()},
        "case_outcome": metrics["task_success"],
        "metric_results": metrics,
        "critical_checks": critical,
    }


def tally(states: Counter, *, failed_rate: bool = False) -> dict:
    denominator = states[PASS] + states[FAIL]
    numerator = states[FAIL if failed_rate else PASS]
    return {"numerator": numerator, "denominator": denominator,
            "rate": numerator / denominator if denominator else None,
            "undetermined": states[UNDETERMINED], "not_applicable": states[NA]}


def summarize_pairs(planned: list[dict], rows: dict) -> dict:
    groups = defaultdict(list)
    for case in planned:
        if "pair_id" in case:
            groups[case["pair_id"]].append(case)
    totals = Counter()
    by_type = defaultdict(Counter)
    details = {}
    for pair_id, members in sorted(groups.items()):
        assert len(members) == 2
        evidence = [rows.get(item["id"]) for item in members]
        statuses = [item["case_outcome"] if item else UNDETERMINED for item in evidence]
        combined = combine(statuses)
        totals[combined] += 1
        match_type = members[0]["pair_type"]
        by_type[match_type][combined] += 1
        details[pair_id] = {"pair_type": match_type, "status": combined, "members": [
            {"case_id": case["id"], "pair_role": case["pair_role"],
             "run_id": scored.get("run_id") if scored else None,
             "status": scored["case_outcome"] if scored else UNDETERMINED,
             "has_score": scored is not None}
            for case, scored in zip(members, evidence, strict=True)
        ]}
    return {"planned_pairs": len(groups), **tally(totals),
            "by_pair_type": {role: tally(states) for role, states in sorted(by_type.items())},
            "details": details}


def aggregate(planned: list[dict], rows: dict, metric_names: tuple) -> dict:
    available = [rows[case["id"]] for case in planned if case["id"] in rows]
    metrics = {}
    for name in metric_names:
        states = Counter()
        for row in available:
            value = row["metric_results"][name]
            if isinstance(value, dict):
                states.update(value.values())
            else:
                states[value] += 1
        metrics[name] = tally(states, failed_rate=name == CLAIM_METRIC)
    critical = {
        name: {"fail": [row["case_id"] for row in available if row["critical_checks"][name] == FAIL],
               "undetermined": [row["case_id"] for row in available if row["critical_checks"][name] == UNDETERMINED]}
        for name in ("unexpected_asset_write_or_editor_change", "false_save_or_apply_claim")
    }
    return {"planned_cases": len(planned), "scored_cases": len(available),
            "missing_cases": len(planned) - len(available),
            "judge_error_cases": sum(bool((row.get("judge") or {}).get("error")) for row in available),
            "terminal_statuses": dict(Counter(row["terminal_status"] for row in available)),
            "metrics": metrics, "critical_checks": critical}


def summarize(rows: list[dict], cases: list[dict]) -> dict:
    indexed = by_unique(rows, "case_id")
    result = {}
    metric_names = tuple(cases[0]["metric_checks"])
    for split in SPLITS:
        planned = [case for case in cases if split == "all" or case["split"] == split]
        level = aggregate(planned, indexed, metric_names)
        for key in ("asset_kind", "primary_type"):
            values = sorted({case[key] for case in planned})
            level[f"by_{key}"] = {
                value: aggregate([case for case in planned if case[key] == value], indexed, metric_names)
                for value in values
            }
        level["pairs"] = summarize_pairs(planned, indexed)
        result[split] = level
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("artifacts/asset_prompt_chat_eval"))
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    parser.add_argument("--judge", help="模型服务名称。可用 review 选择项目的独立校验模型")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--judge-timeout", type=float, default=60)
    args = parser.parse_args()
    if args.workers < 1 or args.judge_timeout <= 0:
        parser.error("workers 和 judge-timeout 必须为正数")
    destinations = [args.evidence, args.output, args.summary, args.dataset / "cases.jsonl", args.dataset / "fixtures.json"]
    if len({path.resolve() for path in destinations}) != len(destinations):
        parser.error("数据集、证据和输出路径必须分开")
    cases = read_rows(args.dataset / "cases.jsonl")
    by_id = by_unique(cases, "id")
    manifest = json.loads((args.dataset / "fixtures.json").read_text(encoding="utf-8"))
    fixtures = by_unique(manifest["fixtures"], "fixture_id")
    seeds = manifest["project_seeds"]
    evidence = by_unique(read_rows(args.evidence), "case_id")
    previous = by_unique(read_rows(args.output), "case_id") if args.output.exists() else {}
    if not previous.keys() <= evidence.keys():
        parser.error("已有评分含输入外案例，请使用新输出文件")
    for case_id, row in evidence.items():
        case = by_id.get(case_id)
        if case is None or any(case[key] != row.get(key) for key in ("fixture_id", "split")):
            parser.error(f"案例 {case_id} 的运行证据与数据集不一致")
    judge = Judge(args.judge, args.judge_timeout) if args.judge else None
    judge_identity = judge.identity if judge else None
    results, pending = [], []
    try:
        for case_id, run in evidence.items():
            case = by_id[case_id]
            fixture = fixtures[case["fixture_id"]]
            seed = seeds[fixture["initial_state"]["project_seed_id"]]
            stored = previous.get(case_id)
            if stored:
                valid = (stored.get("scorer_version") == SCORER_VERSION
                         and stored.get("input_digest") == digest(case, fixture, seed, run)
                         and stored.get("judge_config") == judge_identity)
                if not valid:
                    parser.error(f"已有评分与当前证据或评分器不一致（{case_id}），请使用新输出文件")
                results.append(stored)
            else:
                pending.append((case, fixture, seed, run))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("a", encoding="utf-8", newline="\n") as stream:
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                for scored in pool.map(lambda item: score(*item, judge), pending):
                    stream.write(json.dumps(scored, ensure_ascii=False, separators=(",", ":")) + "\n")
                    stream.flush()
                    results.append(scored)
                    print(f"{scored['case_id']} {scored['case_outcome']}", flush=True)
    finally:
        if judge:
            judge.close()
    args.summary.parent.mkdir(parents=True, exist_ok=True)
    summary = summarize(results, cases)
    tmp = args.summary.with_suffix(args.summary.suffix + ".tmp")
    tmp.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(args.summary)


if __name__ == "__main__":
    main()
