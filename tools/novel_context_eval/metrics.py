"""Offline metrics for a novel discussion trace."""

from core.generation.novel import DiscussionTrace


def summarize(trace: DiscussionTrace) -> dict[str, int | None]:
    """Aggregate actual usage only where every attempt reported the metric."""
    usages = [round_.usage for round_ in trace.rounds]
    inputs = [usage.prompt for usage in usages if usage.prompt is not None]
    outputs = [usage.completion for usage in usages if usage.completion is not None]
    totals = [actual for usage in usages if (actual := usage.actual) is not None]
    missing_input = trace.attempted - len(inputs)
    missing_output = trace.attempted - len(outputs)
    missing_total = trace.attempted - len(totals)
    calls = [call for round_ in trace.rounds for call in round_.calls]
    return {
        "attempts": trace.attempted,
        "tool_calls": len(calls),
        "executed_calls": sum(call.executed for call in calls),
        "input_tokens": None if missing_input else sum(inputs),
        "output_tokens": None if missing_output else sum(outputs),
        "total_tokens": None if missing_total else sum(totals),
        "peak_input_tokens": None if missing_input else max(inputs, default=None),
        "missing_input": missing_input,
        "missing_output": missing_output,
        "missing_total": missing_total,
    }
