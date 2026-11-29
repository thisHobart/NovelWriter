"""Summarize observed failure patterns without inferring their causes."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

from .batch import read_lines


def current_message(requests: list[dict]) -> str:
    for request in requests:
        messages = request.get("messages") or ()
        if messages and messages[-1].get("role") == "user":
            content = messages[-1]["content"]
            if isinstance(content, str):
                return content
            return "\n".join(part["text"] for part in content if part.get("type") == "text")
    return ""


def collect(evidence: list[dict], scores: list[dict], cases: dict[str, dict]) -> dict:
    by_id = {row["case_id"]: row for row in scores}
    if len(by_id) != len(scores):
        raise ValueError("Each scored run must contain at most one record per case.")
    failing = defaultdict(list)
    unknown = defaultdict(list)
    route_evidence = defaultdict(list)
    outcome = defaultdict(Counter)
    tools = Counter()
    provider_errors = Counter()
    status = Counter()
    usage = Counter()
    for row in evidence:
        case_id = row["case_id"]
        case = cases[case_id]
        scored = by_id.get(case_id)
        status[row["terminal_status"]] += 1
        requests = row.get("request_capture") or []
        text = current_message(requests)
        if "## 视频提示词（输入框里的当前内容）" in text:
            route_evidence["editor_body_outbound"].append(case_id)
        if "## 本镜的分镜" in text:
            route_evidence["storyboard_outbound"].append(case_id)
        if any(
            part.get("type") == "image_url"
            for request in requests for message in (request.get("messages") or [])
            for part in (message.get("content") if isinstance(message.get("content"), list) else [])
        ):
            route_evidence["image_outbound"].append(case_id)
        for request in requests:
            if error := request.get("error"):
                provider_errors[str(error.get("status_code") or error.get("type"))] += 1
            if response := request.get("response"):
                usage.update({key: count for key, count in (response.get("usage") or {}).items()
                              if type(count) is int})
        for tool in row.get("tool_capture") or []:
            tools[str(tool.get("name"))] += 1
        if scored is None:
            continue
        outcome[case["primary_type"]][scored["case_outcome"]] += 1
        for check, verdict in scored["check_results"].items():
            if verdict["status"] == "fail":
                failing[check].append(case_id)
            elif verdict["status"] == "unknown":
                unknown[check].append(case_id)
    return {
        "captured_cases": len(evidence),
        "scored_cases": len(scores),
        "terminal_status": dict(status),
        "provider_errors": dict(provider_errors),
        "token_usage_when_reported": dict(usage),
        "observed_tool_calls": dict(tools),
        "case_outcomes_by_type": dict(outcome),
        "observed_request_sections": dict(route_evidence),
        "failed_checks": dict(sorted(failing.items(), key=lambda item: (-len(item[1]), item[0]))),
        "unknown_checks": dict(sorted(unknown.items(), key=lambda item: (-len(item[1]), item[0]))),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("artifacts/short_video_chat_eval"))
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--scores", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    cases = {case["id"]: case for case in read_lines(args.dataset / "cases.jsonl")}
    evidence = read_lines(args.evidence)
    scores = read_lines(args.scores)
    result = collect(evidence, scores, cases)
    with args.output.open("w", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(
        f"{result['scored_cases']}/{result['captured_cases']} scored. "
        f"Failed check counts: { {key: len(ids) for key,ids in result['failed_checks'].items()} }"
    )


if __name__ == "__main__":
    main()
