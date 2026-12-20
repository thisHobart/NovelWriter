"""Compare input capacity warnings on saved live discussion records."""

import argparse
import json
from pathlib import Path
from statistics import mean

from core.generation.discussion_context import DEFAULT_DISCUSSION_CONTEXT_TOKENS
from tools.novel_context_eval.run import pressure

SCHEMES = ("v0", "scaled", "anchored")


def predict(rows):
    """Predict one record in request order, using only prior actual inputs."""
    predictions = []
    previous_estimate = previous_actual = None
    for row in rows:
        estimate = row.get("estimated_input")
        scaled = None if estimate is None else (3 * estimate + 1) // 2
        anchored = scaled
        if (estimate is not None and previous_estimate is not None
                and previous_actual is not None and estimate >= previous_estimate):
            anchored = previous_actual + estimate - previous_estimate
        predictions.append(dict(v0=estimate, scaled=scaled, anchored=anchored))
        previous_estimate, previous_actual = estimate, row.get("actual_input")
    return predictions


def _summarize(pairs, budget):
    """Use scored pairs for band counts and MAE, and nonzero actuals for MAPE (%)."""
    absolute_errors, percent_errors = [], []
    actual_alert = actual_below = actual_over = 0
    missed_alert = false_alert = over_as_below = missed_over = correct_band = 0
    for estimated, actual in pairs:
        if estimated is None or actual is None:
            continue
        error = abs(estimated - actual)
        absolute_errors.append(error)
        if actual:
            percent_errors.append(100 * error / actual)

        bands = pressure(estimated, actual, budget)
        predicted_band, actual_band = bands["estimated_band"], bands["actual_band"]
        actual_alert += actual_band != "below"
        actual_below += actual_band == "below"
        actual_over += actual_band == "over"
        missed_alert += actual_band != "below" and predicted_band == "below"
        false_alert += actual_band == "below" and predicted_band != "below"
        over_as_below += actual_band == "over" and predicted_band == "below"
        missed_over += actual_band == "over" and predicted_band != "over"
        correct_band += actual_band == predicted_band

    scored = len(absolute_errors)
    return dict(requests=len(pairs), missing=len(pairs) - scored, scored=scored,
                mae=mean(absolute_errors) if absolute_errors else None,
                mape=mean(percent_errors) if percent_errors else None,
                mape_count=len(percent_errors), actual_alert=actual_alert,
                actual_below=actual_below, actual_over=actual_over,
                missed_alert=missed_alert, false_alert=false_alert,
                over_as_below=over_as_below, missed_over=missed_over, correct_band=correct_band)


def compare(request_groups, budget):
    """Score request pairs, restarting each prediction series at a record boundary."""
    pairs = {scheme: [] for scheme in SCHEMES}
    for rows in request_groups:
        for row, estimates in zip(rows, predict(rows)):
            for scheme, estimate in estimates.items():
                pairs[scheme].append((estimate, row.get("actual_input")))
    return {scheme: _summarize(values, budget) for scheme, values in pairs.items()}


def _load_requests(directories):
    request_groups = []
    targets, returned_models = set(), set()
    for directory in directories:
        paths = sorted(directory.glob("*.json"))
        if not paths:
            raise ValueError(f"No JSON records in {directory}")
        for path in paths:
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("run", {}).get("live") is not True:
                raise ValueError(f"Expected a live record in {path}")
            trace = record.get("trace", {})
            provider, model = trace.get("provider"), trace.get("model")
            if not provider or not model:
                raise ValueError(f"Missing provider or model in {path}")
            targets.add((provider, model))
            returned_models.update(reply["returned_model"] for reply in trace.get("rounds", ())
                                   if reply.get("returned_model"))
            if len(targets) > 1 or len(returned_models) > 1:
                raise ValueError(f"Mixed providers or models in input records at {path}")
            request_groups.append(record["requests"])
    return request_groups


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directories", nargs="+", type=Path)
    parser.add_argument("--budget", type=int, default=DEFAULT_DISCUSSION_CONTEXT_TOKENS,
                        help="Diagnostic reference (default: %(default)s)")
    args = parser.parse_args()
    if args.budget < 1:
        parser.error("Use a positive budget")
    try:
        groups = _load_requests(args.directories)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(compare(groups, args.budget), indent=2))


if __name__ == "__main__":
    main()
