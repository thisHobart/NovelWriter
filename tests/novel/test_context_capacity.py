import json
import sys

import pytest

from tools.novel_context_eval.capacity import compare, main, predict


def _row(estimate, actual):
    return dict(estimated_input=estimate, actual_input=actual)


def test_prediction_uses_only_the_preceding_actual_and_rounds_scaled_up():
    rows = [_row(5, 11), _row(8, 0), _row(8, 50)]
    assert predict(rows) == [
        dict(v0=5, scaled=8, anchored=8),
        dict(v0=8, scaled=12, anchored=14),
        dict(v0=8, scaled=12, anchored=0),
    ]
    changed = [rows[0], _row(8, 100), _row(8, 200)]
    assert predict(changed)[:2] == predict(rows[:2])
    assert predict(changed)[2]["anchored"] == 100


def test_prediction_falls_back_for_decreasing_or_missing_previous_values():
    rows = [_row(9, 40), _row(5, None), _row(7, 30), _row(None, 50), _row(9, 60)]
    assert [row["anchored"] for row in predict(rows)] == [14, 8, 11, None, 14]


def test_summary_counts_band_errors_and_exposes_each_denominator():
    rows = [_row(79, 80), _row(79, 101), _row(80, 101), _row(100, 79), _row(101, 101),
            _row(100, 100), _row(10, 0), _row(80, None), _row(None, 101)]
    stats = compare([rows], 100)["v0"]

    assert stats == {
        "requests": 9, "missing": 2, "scored": 7, "mape_count": 6,
        "mae": pytest.approx(75 / 7),
        "mape": pytest.approx(100 * (1 / 80 + 22 / 101 + 21 / 101 + 21 / 79) / 6),
        "actual_alert": 5, "actual_below": 2, "actual_over": 3,
        "missed_alert": 2, "false_alert": 1, "over_as_below": 1,
        "missed_over": 2, "correct_band": 3,
    }


def test_summary_with_missing_or_zero_actual_does_not_invent_averages():
    missing = compare([[_row(20, None)]], 100)["v0"]
    assert missing["missing"] == 1 and missing["scored"] == 0
    assert missing["mae"] is None and missing["mape"] is None
    zero = compare([[_row(20, 0)]], 100)["v0"]
    assert zero["mae"] == 20 and zero["mape"] is None and zero["mape_count"] == 0


def _record(directory, row, *, live=True, model="writer", returned_model="writer-v1"):
    directory.mkdir()
    data = dict(run={"live": live}, requests=[row], trace=dict(
        provider="test-provider", model=model, rounds=[{"returned_model": returned_model}],
    ))
    (directory / "case-1.json").write_text(json.dumps(data), encoding="utf-8")
    return directory


def test_cli_compares_multiple_directories_and_resets_anchors(tmp_path, monkeypatch, capsys):
    first = _record(tmp_path / "first", _row(10, 100))
    second = _record(tmp_path / "second", _row(20, 30))
    monkeypatch.setattr(sys, "argv", ["capacity", str(first), str(second), "--budget", "100"])
    main()

    summaries = json.loads(capsys.readouterr().out)
    assert set(summaries) == {"v0", "scaled", "anchored"}
    assert summaries["anchored"] == summaries["scaled"]
    assert summaries["anchored"]["requests"] == 2
    assert summaries["anchored"]["mae"] == 42.5


def test_cli_uses_256k_budget_when_omitted(tmp_path, monkeypatch, capsys):
    directory = _record(tmp_path / "record", _row(256_000, 256_001))
    monkeypatch.setattr(sys, "argv", ["capacity", str(directory)])
    main()

    summaries = json.loads(capsys.readouterr().out)
    assert summaries["v0"]["missed_over"] == 1
    assert summaries["v0"]["over_as_below"] == 0
    assert summaries["scaled"]["correct_band"] == 1


@pytest.mark.parametrize(("options", "error"), [
    ({"live": False}, "Expected a live record"),
    ({"model": "other"}, "Mixed providers or models"),
    ({"returned_model": "writer-v2"}, "Mixed providers or models"),
])
def test_cli_rejects_offline_and_mixed_model_records(tmp_path, monkeypatch, capsys, options, error):
    first = _record(tmp_path / "first", _row(10, 10))
    second = _record(tmp_path / "second", _row(10, 10), **options)
    monkeypatch.setattr(sys, "argv", ["capacity", str(first), str(second), "--budget", "100"])

    with pytest.raises(SystemExit) as failure:
        main()
    assert failure.value.code == 2
    assert error in capsys.readouterr().err
