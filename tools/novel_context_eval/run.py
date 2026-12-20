"""Run a reproducible discussion experiment. Offline unless --live is explicit."""
import argparse
import json
import subprocess
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from time import perf_counter

from core.common import api_providers as api
from core.common.cancellation import CancelToken
from core.generation import discussion, text_model
from core.generation.discussion_context import DEFAULT_DISCUSSION_CONTEXT_TOKENS, build_context
from core.generation.discussion_tools import tool_specs
from tools.novel_context_eval.anchored_quote import anchor_quote, render_quote
from tools.novel_context_eval.cases import CASES, prepare
from tools.novel_context_eval.history import compact_history
from tools.novel_context_eval.metrics import summarize

ROOT = Path(__file__).resolve().parents[2]


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def estimate(messages, tools, options):
    payload = {"messages": messages, **options}
    if tools:
        payload["tools"] = tools
    return text_model.estimate_tokens(json.dumps(payload, ensure_ascii=False))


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
        reply = trace.rounds[i] if i < len(trace.rounds) else None
        rows.append(pressure(estimate(messages, tools, options),
                             reply.usage.prompt if reply else None, budget))
        if reply and reply.calls and i + 1 < trace.attempted:
            messages.append(discussion._assistant(reply))
            messages.extend(discussion._tool_message(c) for c in reply.calls)
    return rows


def run_case(name, budget=DEFAULT_DISCUSSION_CONTEXT_TOKENS, config=None, *, variant=None):
    case = CASES[name]
    snapshot, session = prepare(case)
    fixture = digest([asdict(snapshot), asdict(session), case.tools])
    ctx = build_context(snapshot, session, allow_tools=case.tools)
    if variant in ("extractive", "anchored-quote"):
        ctx = compact_history(ctx)
    quote = None
    if variant == "anchored-quote":
        ctx, quote = anchor_quote(ctx, session)
    tools = tool_specs() if case.tools else []
    messages = [asdict(m) for m in ctx.messages]
    evidence = []
    for stage, number, line in case.evidence:
        source, text = snapshot.document(stage, number).passage(line, line)
        evidence.append(dict(location=source.label, text=text.strip()))
    row = dict(case=name, fixture=fixture, rubric=case.rubric, evidence=evidence,
               question=case.question, tools=case.tools, history_turns=case.turns,
               history_chars=sum(len(m.content) for m in ctx.messages[1:-1]),
               directory_chars=len(snapshot.directory()), first_request_hash=digest([messages, tools]))
    if variant is not None:
        row.update(variant=variant, messages=messages, metrics=None, seconds=None)
    if variant == "anchored-quote":
        row.update(rendered_answer=None, quote_status="ready" if quote else "not_applicable")
    if config is None:
        estimated = estimate(messages, tools, {})
        row["requests"] = [pressure(estimated, None, budget)]
        if variant is not None:
            row["peak_estimated_input_tokens"] = estimated
        return row

    started = perf_counter()
    result = discussion.discuss(config, ctx, CancelToken())
    trace = result.trace
    row.update(seconds=round(perf_counter() - started, 3), trace=asdict(trace),
               requests=requests(trace, budget), metrics=summarize(trace),
               sources=[s.label for s in result.sources], error=result.error, notice=result.notice,
               cancelled=result.cancelled, answer=result.text)
    if variant is not None:
        row["peak_estimated_input_tokens"] = max(
            (request["estimated_input"] for request in row["requests"]), default=None)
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
    if variant == "anchored-quote":
        row["rendered_answer"], row["quote_status"] = render_quote(result, quote)
        if row["quote_status"] in ("invalid_placeholder", "incomplete_response"):
            row["state"] = "incomplete"
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append", choices=CASES, help="Repeat to select multiple cases")
    parser.add_argument("--live", action="store_true", help="Call the configured model (may incur charges)")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--output", type=Path, help="New directory. Existing paths are never overwritten")
    parser.add_argument("--input-budget", type=int, default=DEFAULT_DISCUSSION_CONTEXT_TOKENS,
                        help="Diagnostic bands only (default: %(default)s)")
    comparison = parser.add_mutually_exclusive_group()
    comparison.add_argument("--compare-history", action="store_true", help="Compare full and extracted history")
    comparison.add_argument("--compare-quote", action="store_true", help="Compare extracted history with quote backfill")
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
    variants = (None,)
    if args.compare_history:
        variants = ("v0", "extractive")
    elif args.compare_quote:
        variants = ("extractive", "anchored-quote")
    incomplete = False
    for iteration in range(1, args.repeat + 1):
        for name in names:
            for variant in variants if iteration % 2 else reversed(variants):
                row = run_case(name, args.input_budget, config, variant=variant)
                record = dict(run=run, iteration=iteration, **row)
                suffix = f"-{variant}" if variant is not None else ""
                if args.output:
                    path = args.output / f"{name}-{iteration}{suffix}.json"
                    with path.open("x", encoding="utf-8", newline="\n") as f:
                        json.dump(record, f, ensure_ascii=False, indent=2)
                        f.write("\n")
                incomplete |= row.get("state") == "incomplete"
                print(f"{name}{suffix}", iteration, row.get("state", "offline"), row["requests"],
                      row.get("metrics", {}), row.get("error", ""), flush=True)
    if incomplete:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
