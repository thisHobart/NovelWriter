"""Compare two scored development runs on the same case IDs."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path


def read_scores(path: Path) -> dict[str, dict]:
    scores = {}
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            case_id = row["case_id"]
            if row["split"] != "development":
                raise ValueError(f"{path}: {case_id} is outside the development split")
            if case_id in scores:
                raise ValueError(f"{path}: duplicate case {case_id}")
            scores[case_id] = row
    if not scores:
        raise ValueError(f"{path}: no scored development cases")
    return scores


def count_verdicts(states: Counter, *, adverse: bool = False) -> dict:
    numerator = states["fail" if adverse else "pass"]
    denominator = states["pass"] + states["fail"]
    return {
        "numerator": numerator,
        "denominator": denominator,
        "rate": numerator / denominator if denominator else None,
        "undetermined": states["undetermined"],
        "not_applicable": states["not_applicable"],
    }


def states(value: str | dict[str, str]) -> Counter:
    return Counter(value.values()) if isinstance(value, dict) else Counter([value])


def compare(before: dict[str, dict], after: dict[str, dict]) -> dict:
    extra = after.keys() - before.keys()
    if extra:
        raise ValueError(f"Cases lack a before score: {', '.join(sorted(extra))}")

    before_metrics: dict[str, Counter] = {}
    after_metrics: dict[str, Counter] = {}
    shared_complete_before: Counter = Counter()
    shared_complete_after: Counter = Counter()
    changes = []
    different_automated_judges = []
    groups: dict[str, list[str]] = {"recovered": [], "regressed": [], "still_failing": []}
    for case_id, new in after.items():
        old = before[case_id]
        for key in ("scorer_version", "review_protocol"):
            if old.get(key) != new.get(key):
                raise ValueError(f"{case_id}: cannot compare different {key}")
        if old.get("judge_config") != new.get("judge_config"):
            if not old.get("review_protocol"):
                raise ValueError(f"{case_id}: automated judge changed without shared review")
            different_automated_judges.append(case_id)
        old_metrics, new_metrics = old["metric_results"], new["metric_results"]
        old_checks, new_checks = old["check_results"], new["check_results"]
        if old_metrics.keys() != new_metrics.keys() or old_checks.keys() != new_checks.keys():
            raise ValueError(f"{case_id}: the rubric changed between runs")
        for name, verdict in old_metrics.items():
            before_metrics.setdefault(name, Counter()).update(states(verdict))
            after_metrics.setdefault(name, Counter()).update(states(new_metrics[name]))
        old_task, new_task = old_metrics["task_success"], new_metrics["task_success"]
        if old["terminal_status"] == new["terminal_status"] == "complete":
            shared_complete_before[old_task] += 1
            shared_complete_after[new_task] += 1
        if (old_task, new_task) == ("fail", "pass"):
            groups["recovered"].append(case_id)
        elif (old_task, new_task) == ("pass", "fail"):
            groups["regressed"].append(case_id)
        elif (old_task, new_task) == ("fail", "fail"):
            groups["still_failing"].append(case_id)
        changed_checks = {
            key: {"before": result["status"], "after": new_checks[key]["status"]}
            for key, result in old_checks.items()
            if result["status"] != new_checks[key]["status"]
        }
        if changed_checks or old_task != new_task:
            changes.append({
                "case_id": case_id,
                "before_run_id": old["run_id"],
                "after_run_id": new["run_id"],
                "before_task": old_task,
                "after_task": new_task,
                "before_terminal_status": old["terminal_status"],
                "after_terminal_status": new["terminal_status"],
                "changed_checks": changed_checks,
            })
    return {
        "compared_cases": len(after),
        **groups,
        "different_automated_judges": different_automated_judges,
        "task_success_when_both_completed": {
            "before": count_verdicts(shared_complete_before),
            "after": count_verdicts(shared_complete_after),
        },
        "metrics": {
            name: {
                "before": count_verdicts(counts, adverse=name == "unsupported_claim_rate"),
                "after": count_verdicts(after_metrics[name], adverse=name == "unsupported_claim_rate"),
            }
            for name, counts in before_metrics.items()
        },
        "changes": changes,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", type=Path, required=True)
    parser.add_argument("--after", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.resolve() in {args.before.resolve(), args.after.resolve()}:
        parser.error("output must differ from both inputs")
    result = compare(read_scores(args.before), read_scores(args.after))
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{result['compared_cases']} cases: {len(result['recovered'])} recovered, "
          f"{len(result['regressed'])} regressed")


if __name__ == "__main__":
    main()
