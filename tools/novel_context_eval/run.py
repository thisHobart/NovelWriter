"""Run a reproducible discussion experiment. Offline unless --live is explicit."""
import argparse
import json
import subprocess
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timezone
from hashlib import sha256
from itertools import product
from pathlib import Path
from time import perf_counter

from core.common import api_providers as api
from core.common.cancellation import CancelToken
from core.generation import discussion, text_model
from core.generation.discussion_context import DEFAULT_DISCUSSION_CONTEXT_TOKENS, build_context
from core.generation.discussion_tools import ToolResult, tool_specs
from tools.novel_context_eval.cases import CASES, prepare
from tools.novel_context_eval.metrics import summarize

ROOT = Path(__file__).resolve().parents[2]
P0 = """查阅作品时，优先使用已经提供的原文和查阅结果。

每次查阅后，判断当前证据是否足以回答作者的问题。
证据充分且不存在影响结论的矛盾时，直接回答。

仅在缺少必要依据、存在矛盾或需要核实原文时继续查阅。
避免仅为重复确认已经明确的事实而再次搜索。

证据不足时，明确说明缺少的依据，不得自行编造。"""


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def estimate(messages, tools, options):
    payload = {"messages": messages, **options}
    if tools:
        payload["tools"] = tools
    return text_model.estimate_tokens(json.dumps(payload, ensure_ascii=False))


def deduplicate_tool_result(result: ToolResult, seen: set[str]) -> ToolResult:
    """实验性地移除跨工具调用已经返回的完全相同段落。"""
    data = deepcopy(result.data)
    key = "matches" if "matches" in data else "passages" if "passages" in data else None
    if key is None:
        return result
    retained = []
    retained_sources = []
    for index, item in enumerate(data[key]):
        fingerprint = digest([item.get("source"), item.get("text", "")])
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        retained.append(item)
        if index < len(result.sources):
            retained_sources.append(result.sources[index])
    data[key] = retained
    if len(retained) != len(result.data[key]):
        data["deduplicated"] = len(result.data[key]) - len(retained)
    return ToolResult(data, tuple(retained_sources))


def pressure(estimated, actual, budget):
    def state(tokens):
        if budget is None or tokens is None:
            return None
        if tokens > budget:
            return "over"
        return "near" if tokens >= budget * 0.8 else "below"

    return dict(estimated_input=estimated, actual_input=actual,
                estimated_band=state(estimated), actual_band=state(actual))


def requests(trace, budget):
    """Reconstruct visible messages only. No provider reasoning or credentials."""
    messages = [asdict(m) for m in trace.messages]
    tools, options = json.loads(trace.tools), json.loads(trace.options)
    rows = []
    for i in range(trace.attempted):
        if i == 1 and trace.access and trace.access.decision == "allowed":
            messages[0] = {"role": "system", "content": trace.access.system}
            tools = json.loads(trace.access.tools)
        reply = trace.rounds[i] if i < len(trace.rounds) else None
        rows.append(pressure(estimate(messages, tools, options),
                             reply.usage.prompt if reply else None, budget))
        if reply and reply.calls and i + 1 < trace.attempted:
            messages.append(discussion._assistant(reply))
            messages.extend(discussion._tool_message(c) for c in reply.calls)
    return rows


def run_case(name, budget=DEFAULT_DISCUSSION_CONTEXT_TOKENS, config=None, *, p0=False, p1=False):
    if p0 and p1:
        raise ValueError("P0 and P1 cannot be enabled together")
    case = CASES[name]
    snapshot, session = prepare(case)
    fixture = digest([asdict(snapshot), asdict(session), case.tools])
    ctx = build_context(snapshot, session, allow_tools=case.tools)
    if p0 and case.tools:
        system, *rest = ctx.messages
        ctx = replace(ctx, messages=(replace(system, content=system.content + "\n\n" + P0), *rest))
    tools = tool_specs(snapshot) if case.tools else []
    messages = [asdict(m) for m in ctx.messages]
    evidence = []
    for stage, number, line in case.evidence:
        source, text = snapshot.document(stage, number).passage(line, line)
        evidence.append(dict(location=source.label, text=text.strip()))
    row = dict(case=name, fixture=fixture, rubric=case.rubric, evidence=evidence,
               question=case.question, tools=case.tools, history_turns=case.turns,
               history_chars=sum(len(m.content) for m in ctx.messages[1:-1]),
               directory_chars=len(snapshot.directory()), first_request_hash=digest([messages, tools]))
    if config is None:
        estimated = estimate(messages, tools, {})
        row["requests"] = [pressure(estimated, None, budget)]
        return row

    started = perf_counter()
    original_run_tool = discussion.run_tool
    if p1:
        seen: set[str] = set()
        discussion.run_tool = lambda snapshot, name, args, token: deduplicate_tool_result(
            original_run_tool(snapshot, name, args, token), seen)
    try:
        result = discussion.discuss(config, ctx, CancelToken())
    finally:
        discussion.run_tool = original_run_tool
    if result.access_request:
        # 关闭工具的对照组不授权，评估已有资料能支持的回答。
        result = discussion.resolve_without_tools(result, cancel=False)
    trace = result.trace
    row.update(seconds=round(perf_counter() - started, 3), trace=asdict(trace),
               requests=requests(trace, budget), metrics=summarize(trace),
               sources=[s.label for s in result.sources], error=result.error, notice=result.notice,
               cancelled=result.cancelled, answer=result.text)
    # Only count material supplied to the model, never its own answer or an unreturned tool result.
    supplied = [m.content for m in trace.messages if m.role != "assistant"]
    for reply in trace.rounds[:max(0, trace.attempted - 1)]:
        for call in reply.calls:
            if call.executed:
                data = json.loads(call.result)
                supplied.extend(item["text"] for k in ("matches", "passages") for item in data.get(k, []))
    for item in evidence:
        item["literal_present"] = any(item["text"] in text for text in supplied)
    row["state"] = ("review" if result.text and not (result.error or result.notice or result.cancelled)
                    else "incomplete")
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append", choices=CASES, help="Repeat to select multiple cases")
    parser.add_argument("--live", action="store_true", help="Call the configured model (may incur charges)")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--compare-p0", action="store_true", help="Alternate baseline and lookup stopping prompt")
    parser.add_argument("--compare-p1", action="store_true", help="Alternate baseline and duplicate result filtering")
    parser.add_argument("--output", type=Path, help="New directory. Existing paths are never overwritten")
    parser.add_argument("--input-budget", type=int, default=DEFAULT_DISCUSSION_CONTEXT_TOKENS,
                        help="Diagnostic bands only (default: %(default)s)")
    args = parser.parse_args()
    if args.live and not (args.case and args.output):
        parser.error("Live experiments require explicit --case and --output")
    if args.repeat < 1 or (args.input_budget is not None and args.input_budget < 1):
        parser.error("Use positive counts and budgets")
    names = args.case or list(CASES)
    if len(set(names)) != len(names):
        parser.error("Use --repeat instead of duplicate cases")
    config = api.get_config(api.DEFAULT_API_MODEL) if args.live else None
    run = dict(commit=git("rev-parse", "HEAD"), dirty=bool(git("status", "--porcelain", "--",
               "core", "tools/novel_context_eval")), live=args.live, input_budget=args.input_budget,
               started=datetime.now(timezone.utc).isoformat(), cases=names, repeats=args.repeat)
    if args.output:
        args.output.mkdir(parents=True, exist_ok=False)
    print(run, flush=True)
    incomplete = False
    for iteration in range(1, args.repeat + 1):
        if args.compare_p0 and args.compare_p1:
            parser.error("Choose one comparison")
        compare = "p0" if args.compare_p0 else "p1" if args.compare_p1 else None
        variants = (False, True) if iteration % 2 else (True, False)
        for name, enabled in product(names, variants if compare else (False,)):
            row = run_case(name, args.input_budget, config, **({compare: enabled} if compare else {}))
            record = dict(run=run, iteration=iteration, **row)
            suffix = ""
            if compare:
                record["variant"] = compare if enabled else "base"
                suffix = "-" + record["variant"]
            if args.output:
                path = args.output / f"{name}-{iteration}{suffix}.json"
                with path.open("x", encoding="utf-8", newline="\n") as f:
                    json.dump(record, f, ensure_ascii=False, indent=2)
                    f.write("\n")
            incomplete |= row.get("state") == "incomplete"
            print(name + suffix, iteration, row.get("state", "offline"), row["requests"],
                  row.get("metrics", {}), row.get("error", ""), flush=True)
    if incomplete:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
