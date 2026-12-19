import pytest

from core.generation.novel import DiscussionRound, DiscussionTrace, ToolExchange, Usage
from tools.novel_context_eval.metrics import summarize


def _trace(*rounds: DiscussionRound, attempted: int | None = None) -> DiscussionTrace:
    return DiscussionTrace((), "provider", "model", "", "", rounds,
                           len(rounds) if attempted is None else attempted)


def test_summarize_multiple_tool_requests():
    read = ToolExchange("1", "read_material", "{}", "text", True)
    rejected = ToolExchange("2", "search_work", "{}", "error", False)
    overview = ToolExchange("3", "get_work_overview", "{}", "directory", True)
    trace = _trace(
        DiscussionRound(usage=Usage(prompt=20, completion=5, total=30), calls=(read, rejected)),
        DiscussionRound(usage=Usage(prompt=40, completion=3), calls=(overview,)),
        DiscussionRound(usage=Usage(prompt=35, completion=7)),
    )

    assert summarize(trace) == {
        "attempts": 3,
        "tool_calls": 3,
        "executed_calls": 2,
        "input_tokens": 95,
        "output_tokens": 15,
        "total_tokens": 115,
        "peak_input_tokens": 40,
        "missing_input": 0,
        "missing_output": 0,
        "missing_total": 0,
    }


@pytest.mark.parametrize(("usage", "expected"), [
    (Usage(completion=4, total=12), (None, 6, 24, None, 1, 0, 0)),
    (Usage(prompt=8, total=12), (18, None, 24, 10, 0, 1, 0)),
    (Usage(prompt=8), (18, None, None, 10, 0, 1, 1)),
    (Usage(), (None, None, None, None, 1, 1, 1)),
])
def test_missing_usage_is_counted_per_metric_without_estimates(usage, expected):
    metrics = summarize(_trace(
        DiscussionRound(usage=Usage(prompt=10, completion=2)),
        DiscussionRound(usage=usage, estimated_total=50),
    ))

    assert tuple(metrics[key] for key in (
        "input_tokens", "output_tokens", "total_tokens", "peak_input_tokens",
        "missing_input", "missing_output", "missing_total",
    )) == expected


def test_summarize_preserves_reported_zero():
    metrics = summarize(_trace(DiscussionRound(usage=Usage(prompt=0, completion=0, total=0))))

    assert all(metrics[key] == 0 for key in (
        "input_tokens", "output_tokens", "total_tokens", "peak_input_tokens",
        "missing_input", "missing_output", "missing_total",
    ))


def test_summarize_counts_failed_final_attempt_alongside_missing_usage():
    call = ToolExchange("1", "read_material", "{}", "text", True)
    metrics = summarize(_trace(
        DiscussionRound(usage=Usage(completion=4, total=12), calls=(call,)),
        attempted=2,
    ))

    assert metrics == {
        "attempts": 2,
        "tool_calls": 1,
        "executed_calls": 1,
        "input_tokens": None,
        "output_tokens": None,
        "total_tokens": None,
        "peak_input_tokens": None,
        "missing_input": 2,
        "missing_output": 1,
        "missing_total": 1,
    }
