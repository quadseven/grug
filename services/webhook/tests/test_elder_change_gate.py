"""The report-only replay change gate (grug#1568, box 3).

A prompt, model or harness change reports how the recorded replay's
precision, recall and false-positive rate moved, read from the committed
baseline at the PR's base and head. No model call, and it blocks nothing.
"""

from __future__ import annotations

import json

import pytest
from elder_eval import change_gate
from elder_eval.change_gate import render_report, replay_rates
from elder_eval.corpus import build_cases, parse_control_refs
from elder_eval.scoring import CaseReplay, score, to_baseline_dict


def _entry(catch=0.5, noise=0.25, *, model="m1", clean=None, flagged=None):
    entry = {
        "model": model,
        "served_models": {},
        "overall_catch": catch,
        "noise_rate": noise,
        "cases_scored": 10,
    }
    if clean is not None:
        entry["clean_cases_scored"] = clean
        entry["clean_cases_flagged"] = flagged
    return entry


def _baseline(sha="a" * 64, **backends):
    return {"prompt_sha": sha, "backends": backends}


def test_rates_read_recall_precision_and_fpr_from_one_entry():
    rates = replay_rates(_entry(0.6, 0.25, clean=4, flagged=1))

    assert rates == {"precision": 0.75, "recall": 0.6, "fpr": 0.25}


def test_fpr_is_unknown_for_an_entry_recorded_before_clean_counts():
    assert replay_rates(_entry())["fpr"] is None
    assert replay_rates(_entry(clean=0, flagged=0))["fpr"] is None


@pytest.mark.parametrize(
    "bad",
    [
        {"overall_catch": "0.5", "noise_rate": 0.1},
        {"overall_catch": True, "noise_rate": 0.1},
        {"overall_catch": 1.5, "noise_rate": 0.1},
        {"overall_catch": 0.5},
        {"overall_catch": 0.5, "noise_rate": 0.1, "clean_cases_scored": 2, "clean_cases_flagged": 3},
        {"overall_catch": 0.5, "noise_rate": 0.1, "clean_cases_scored": 2},
    ],
)
def test_a_malformed_entry_is_refused_not_reported_as_zero(bad):
    with pytest.raises((TypeError, ValueError)):
        replay_rates(bad)


def test_report_prints_each_metric_delta_for_a_rerecorded_baseline():
    base = _baseline("a" * 64, cave=_entry(0.5, 0.2, clean=4, flagged=2))
    head = _baseline("b" * 64, cave=_entry(0.6, 0.1, clean=4, flagged=1))

    report = render_report(base, head)

    assert "report only" in report.lower()
    assert "prompt changed" in report
    assert "| cave | m1 | 0.80 -> 0.90 (+0.10) | 0.50 -> 0.60 (+0.10) | 0.50 -> 0.25 (-0.25) |" in report


def test_report_says_when_the_baseline_was_not_rerecorded():
    base = _baseline(cave=_entry())

    report = render_report(base, json.loads(json.dumps(base)))

    assert "not re-recorded" in report
    assert "+0.00" in report


def test_report_names_a_model_change_instead_of_calling_it_a_regression():
    base = _baseline(cave=_entry(model="m1"))
    head = _baseline(cave=_entry(model="m2"))

    report = render_report(base, head)

    assert "| cave | m1 -> m2 |" in report
    assert "different models" in report


def test_report_marks_added_removed_and_unrecorded_fpr():
    base = _baseline(cave=_entry(), poolside=_entry())
    head = _baseline(cave=_entry(), openrouter=_entry(0.3, 0.0))

    report = render_report(base, head)

    assert "| openrouter | m1 | new: 1.00 | new: 0.30 | new: not recorded |" in report
    assert "| poolside | m1 | removed | removed | removed |" in report
    assert "not recorded" in report


def test_report_without_a_base_baseline_lists_head_scores():
    report = render_report(None, _baseline(cave=_entry(0.4, 0.5)))

    assert "no baseline at the base" in report
    assert "| cave | m1 | new: 0.50 | new: 0.40 | new: not recorded |" in report


def test_cli_writes_the_report_and_exits_zero_on_a_missing_base(tmp_path, capsys):
    head = tmp_path / "head.json"
    head.write_text(json.dumps(_baseline(cave=_entry())))

    code = change_gate.main(["--base", str(tmp_path / "absent.json"), "--head", str(head)])

    assert code == 0
    assert "| cave |" in capsys.readouterr().out


@pytest.mark.parametrize("text", ["{not json", "[]", '{"prompt_sha": "x"}'])
def test_cli_exits_two_on_an_unreadable_head(tmp_path, capsys, text):
    head = tmp_path / "head.json"
    head.write_text(text)

    code = change_gate.main(["--base", str(tmp_path / "absent.json"), "--head", str(head)])

    assert code == 2
    assert "head.json" in capsys.readouterr().err


def test_score_counts_clean_cases_and_the_ones_flagged():
    controls = parse_control_refs(
        '{"repo":"example/project","pr":17}\n{"repo":"example/project","pr":18}\n'
    )
    quiet, noisy = build_cases([], clean_controls=controls)
    report = score(
        [quiet, noisy],
        {
            quiet.case_id: CaseReplay(case_id=quiet.case_id, emitted={}, errored=False),
            noisy.case_id: CaseReplay(
                case_id=noisy.case_id, emitted={"correctness": 1}, errored=False
            ),
        },
    )

    assert (report.clean_cases_scored, report.clean_cases_flagged) == (2, 1)
    entry = to_baseline_dict(report, prompt_sha="x", backend="cave", model="m")["backends"]["cave"]
    assert (entry["clean_cases_scored"], entry["clean_cases_flagged"]) == (2, 1)
    assert replay_rates(entry)["fpr"] == 0.5


def test_the_committed_baseline_renders():
    """The workflow runs this against the real file; it must parse. A prompt
    change drops a backend whose scores belong to the old prompt, so the
    committed file need not carry `cave`."""
    from elder_eval.gate import load_baseline

    baseline = load_baseline()
    report = render_report(baseline, baseline)

    assert baseline["backends"]
    for name in baseline["backends"]:
        assert f"| {name} |" in report
