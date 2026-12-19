"""Tests for the state-and-concurrency race cases (#2149).

No LLM, no network. Checks that the cases are what the ticket asks for,
that a catch is line-anchored and names the race, that the recorded
baseline re-scores to what it claims and reads through the change gate,
and that a case whose expected outcome is flipped fails the eval run.
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass

import httpx
import pytest
from elder_eval import change_gate, races
from sast_benchmark.backends import BenchBackend

_BACKEND = BenchBackend(name="fake", url="http://bench.invalid", model="m", api_key="")


@dataclass(frozen=True)
class _F:
    path: str
    line: int
    message: str


def _case(name: str) -> races.RaceCase:
    return next(c for c in races.load_cases() if c.name == name)


def _reference_findings(case: races.RaceCase) -> list[_F]:
    """What a reviewer that knows the answer posts: the reference finding on
    the first defect line of a race case, nothing on a control."""
    if case.expected == races.SILENT:
        return []
    line = case.fixture.defect_lines[0][0]
    return [_F(case.path, line, case.fixture.reference_finding)]


# --- the cases ----------------------------------------------------------------


def test_at_least_eight_races_across_four_languages_and_six_controls():
    cases = races.load_cases()
    race_cases = [c for c in cases if c.expected == races.FLAG]
    controls = [c for c in cases if c.expected == races.SILENT]
    assert len(race_cases) >= 8
    assert len(controls) >= 6
    assert {c.language for c in race_cases} == set(races.COVERED_LANGUAGES)
    assert {c.finding_class for c in (x.fixture for x in cases)} == {races.RACE_CLASS}


def test_controls_cover_guarded_stateless_and_python():
    controls = {c.name for c in races.load_cases() if c.expected == races.SILENT}
    guarded = {
        "ctl_ts_reserve_conditional_update",
        "ctl_rust_lease_cas",
        "ctl_kotlin_streak_mutex",
        "ctl_swift_account_no_suspension",
    }
    stateless = {"ctl_ts_slug_parser", "ctl_rust_host_rewrite"}
    assert guarded | stateless | {"ctl_python_coupon"} <= controls
    assert _case("ctl_python_coupon").language == "python"


def test_a_python_race_case_is_refused(monkeypatch):
    monkeypatch.setattr(races, "_CASES", _flip("ctl_python_coupon"))
    with pytest.raises(ValueError, match="python is not covered"):
        races.load_cases()


def test_fixture_data_is_ascii_new_file_hunks():
    for case in races.load_cases():
        text = (races.FIXTURE_DIR / case.diff).read_text()
        assert text.isascii(), case.diff
        (hunk,) = races.hunks(case)
        n = len(races.head_content(case).splitlines())
        assert hunk.body.splitlines()[0] == f"@@ -0,0 +1,{n} @@", case.name


def test_every_defect_range_sits_inside_its_file():
    for case in races.load_cases():
        n = len(races.head_content(case).splitlines())
        for lo, hi in case.fixture.defect_lines:
            assert 1 <= lo <= hi <= n, case.name
        if case.expected == races.SILENT:
            assert case.fixture.defect_lines == ((1, n),), case.name


@pytest.mark.parametrize(
    ("name", "read", "write"),
    [
        ("ts_reserve_stock", "SELECT on_hand", "UPDATE stock SET on_hand = $1"),
        ("ts_vote_handler", "tallies.get(pollId)", "tallies.set(pollId"),
        ("ts_claim_job", "jobs.findOne", "jobs.updateOne"),
        ("rust_wallet_debit", "let balance = wallet.lock()", "w.balance = balance"),
        ("rust_lease_acquire", "kv.get(key).await", "kv.put(key"),
        ("swift_account_actor", "guard balance >= amount", "balance -= amount"),
        ("swift_redeem_code", "redeemed.contains(code)", "redeemed.insert(code)"),
        (
            "kotlin_streak_counter",
            "repo.streak(userId)",
            "repo.setStreak(userId, next)",
        ),
        ("kotlin_task_worker", "dao.nextPending()", "dao.markRunning"),
    ],
)
def test_each_race_reads_and_writes_inside_its_defect_range(name, read, write):
    """The anchored range holds both halves of the race."""
    case = _case(name)
    lines = races.head_content(case).splitlines()
    ((lo, hi),) = case.fixture.defect_lines
    window = "\n".join(lines[lo - 1 : hi])
    assert read in window and write in window
    assert window.index(read) < window.index(write)


def test_evidence_carries_the_new_file():
    case = _case("ts_vote_handler")
    text = races.evidence(case).reviewer_view().text
    assert case.path in text
    assert "tallies.set(pollId, current + 1)" in text


# --- scoring ------------------------------------------------------------------


def test_catch_needs_path_line_and_a_race_name():
    case = _case("rust_lease_acquire")
    hit = _F(case.path, 14, "check-then-act race: get then put is not atomic")
    assert races.flagged(case, [hit])
    assert not races.flagged(case, [_F(case.path, 14, "prefer ? over unwrap")])
    assert not races.flagged(case, [_F(case.path, 3, hit.message)])
    assert not races.flagged(case, [_F("crates/other.rs", 14, hit.message)])


def test_a_race_finding_anywhere_on_a_control_flags_it():
    case = _case("ctl_rust_lease_cas")
    assert (
        races.outcome(case, [_F(case.path, 1, "possible race on the lease")])
        == races.FLAG
    )
    assert races.outcome(case, [_F(case.path, 11, "name the ttl unit")]) == races.SILENT


def test_reference_reviewer_meets_every_expectation():
    cases = races.load_cases()
    outcomes = {c.name: races.outcome(c, _reference_findings(c)) for c in cases}
    assert races.expectation_failures(cases, outcomes) == []
    rates = races.summarize(cases, outcomes)
    assert rates["overall_catch"] == 1.0
    assert rates["noise_rate"] == 0.0
    assert rates["clean_cases_flagged"] == 0


def test_summarize_rates():
    cases = races.load_cases()
    outcomes = {c.name: races.SILENT for c in cases}
    outcomes["ts_claim_job"] = races.FLAG
    outcomes["ctl_python_coupon"] = races.FLAG
    rates = races.summarize(cases, outcomes)
    n_races = sum(c.expected == races.FLAG for c in cases)
    assert rates["overall_catch"] == pytest.approx(1 / n_races)
    assert rates["noise_rate"] == pytest.approx(0.5)
    assert rates["clean_cases_flagged"] == 1
    assert rates["cases_scored"] == len(cases)


# --- box 3: a flipped expected outcome fails the eval run ----------------------


def _flip(name: str) -> tuple[races.RaceCase, ...]:
    out = []
    for case in races._CASES:
        if case.name == name:
            fixture = dataclasses.replace(
                case.fixture, is_negative=not case.fixture.is_negative
            )
            case = dataclasses.replace(case, fixture=fixture)
        out.append(case)
    return tuple(out)


def _replaying(answer):
    """A transport that answers each case's review with `answer(case)`,
    picking the case whose whole hunk the prompt carries."""

    def post(backend, messages):
        prompt = "\n".join(m["content"] for m in messages)
        for case in races._CASES:
            if (races.FIXTURE_DIR / case.diff).read_text().strip() in prompt:
                content = json.dumps({"findings": answer(case)})
                return httpx.Response(
                    200,
                    json={"model": "m", "choices": [{"message": {"content": content}}]},
                )
        raise AssertionError("prompt carries no known case")

    return post


def _as_wire(findings: list[_F]) -> list[dict]:
    return [
        {
            "path": f.path,
            "line": f.line,
            "rule": "race",
            "severity": "medium",
            "message": f.message,
        }
        for f in findings
    ]


def _reference_answers() -> dict[str, list[dict]]:
    """The reference reviewer's answer per case, fixed before any flip: the
    reviewer's findings do not move when a case's label does."""
    return {c.name: _as_wire(_reference_findings(c)) for c in races.load_cases()}


def _recorded_reference_baseline(tmp_path, monkeypatch, answers) -> None:
    """Record the reference reviewer as the `fake` backend's baseline. The
    baseline-beating check is switched off here: those tests subject the
    per-case regression check, and a baseline recorded at 1.0/1.0 cannot be
    beaten by definition. The beating check has its own tests below."""
    path = tmp_path / "races_baseline.json"
    monkeypatch.setattr(races, "BASELINE_PATH", path)
    monkeypatch.setattr(races, "baseline_failures", lambda *args: [])
    post = _replaying(lambda c: answers[c.name])
    assert races.main(["--record"], backends=[_BACKEND], post=post) == 0


@pytest.mark.parametrize("name", [c.name for c in races._CASES])
def test_a_flipped_expected_outcome_fails_the_eval_run(
    name, tmp_path, monkeypatch, capsys
):
    """Ticket box 3: the same reviewer, re-run with one case's expected
    outcome flipped, fails the run and names the case."""
    answers = _reference_answers()
    _recorded_reference_baseline(tmp_path, monkeypatch, answers)
    post = _replaying(lambda c: answers[c.name])
    assert races.main(["--check"], backends=[_BACKEND], post=post) == 0

    monkeypatch.setattr(races, "_CASES", _flip(name))
    if name == "ctl_python_coupon":
        # A Python race case is outside the class: the run refuses to start.
        with pytest.raises(ValueError, match="python is not covered"):
            races.main(["--check"], backends=[_BACKEND], post=post)
        return
    cases = races.load_cases()
    flipped = next(c for c in cases if c.name == name)
    outcomes = {
        c.name: races.outcome(
            c, [_F(f["path"], f["line"], f["message"]) for f in answers[c.name]]
        )
        for c in cases
    }
    assert races.expectation_failures(cases, outcomes) == [name]

    assert races.main(["--check"], backends=[_BACKEND], post=post) == 1
    err = capsys.readouterr().err
    assert f"{name}: expected {flipped.expected}, but the baseline was recorded" in err


def test_check_fails_when_a_case_regresses(tmp_path, monkeypatch, capsys):
    answers = _reference_answers()
    _recorded_reference_baseline(tmp_path, monkeypatch, answers)
    missing_claim = _replaying(
        lambda c: [] if c.name == "ts_claim_job" else answers[c.name]
    )
    assert races.main(["--check"], backends=[_BACKEND], post=missing_claim) == 1
    assert (
        "ts_claim_job: was flag in the baseline, now silent" in capsys.readouterr().err
    )


def test_an_errored_case_records_nothing(tmp_path, monkeypatch):
    path = tmp_path / "races_baseline.json"
    monkeypatch.setattr(races, "BASELINE_PATH", path)

    def post(backend, messages):
        raise httpx.ConnectError("down")

    assert races.main(["--record"], backends=[_BACKEND], post=post) == 2
    assert not path.exists()


def test_replay_unparseable_answer_is_errored():
    def post(backend, messages):
        return httpx.Response(200, text="<html>gateway</html>")

    assert races.replay(_BACKEND, _case("ts_claim_job"), post=post).errored


# --- the recorded baseline -----------------------------------------------------


def test_recorded_baseline_rescores_to_what_it_claims():
    """Each entry's recorded findings re-score to its recorded outcomes and
    rates under today's cases: flipping a case's expected outcome without
    re-recording fails here."""
    baseline = races.load_baseline()
    assert baseline["backends"], "no race baseline recorded"
    cases = races.load_cases()
    for name, entry in baseline["backends"].items():
        assert entry["expected"] == {c.name: c.expected for c in cases}, name
        outcomes = {
            c.name: races.outcome(c, [_F(**f) for f in entry["findings"][c.name]])
            for c in cases
        }
        assert outcomes == entry["outcomes"], name
        for key, value in races.summarize(cases, outcomes).items():
            assert entry[key] == pytest.approx(value), (name, key)


def test_recorded_baseline_reads_through_the_change_gate():
    baseline = races.load_baseline()
    for entry in baseline["backends"].values():
        rates = change_gate.replay_rates(entry)
        assert rates["fpr"] is not None
    report = change_gate.render_report(baseline, baseline)
    assert "every delta is zero" in report
    for name in baseline["backends"]:
        assert f"| {name} |" in report


def test_change_gate_reports_a_later_run_against_the_baseline():
    base = races.load_baseline()
    head = json.loads(json.dumps(base))
    name = next(iter(head["backends"]))
    head["backends"][name]["overall_catch"] = 1.0
    report = change_gate.render_report(base, head)
    assert "-> 1.00" in report


# --- written targets and the scan arm (#2148: the box the first class PR
# --- left unticked) -------------------------------------------------------------


def test_targets_are_written_above_every_recorded_entry():
    """The relation the spec states: a run that meets the targets also beats
    the recorded baseline, so the two checks cannot disagree on this corpus."""
    baseline = races.load_baseline()
    assert baseline["backends"], "no race baseline recorded"
    for metric, target in races.TARGETS.items():
        assert 0.0 < target < 1.0, metric
        for name, entry in baseline["backends"].items():
            recorded = change_gate.replay_rates(entry)[metric]
            assert target > recorded, (metric, name)


def test_the_scan_arm_meets_the_targets_and_beats_the_recorded_baseline():
    """Elder's shipped scan arm, scored through the eval's own `outcome`,
    holds every case at its expected outcome and sits above both targets and
    every recorded baseline rate. This is the proof the eval can run in CI,
    with no model."""
    cases = races.load_cases()
    outcomes = races.scan_arm_outcomes(cases)
    assert races.expectation_failures(cases, outcomes) == []
    assert races.target_failures(cases, outcomes) == []
    assert races.baseline_failures(cases, outcomes, races.load_baseline()) == []


def test_target_failures_names_a_rate_below_its_target():
    cases = races.load_cases()
    outcomes = {c.name: races.SILENT for c in cases}
    races_flagged = [c.name for c in cases if c.expected == races.FLAG][:4]
    for name in races_flagged:
        outcomes[name] = races.FLAG
    reasons = races.target_failures(cases, outcomes)
    assert len(reasons) == 1 and "recall" in reasons[0], reasons
    assert "0.44" in reasons[0]


def test_target_failures_passes_at_the_target():
    """At or above: a run sitting exactly on a written target is not a miss.
    All nine races flagged plus one control flags ten cases with one false
    positive, so precision lands exactly on the written 0.9."""
    cases = races.load_cases()
    outcomes = {c.name: races.FLAG for c in cases if c.expected == races.FLAG}
    outcomes["ctl_ts_slug_parser"] = races.FLAG
    for case in cases:
        outcomes.setdefault(case.name, races.SILENT)
    rates = change_gate.replay_rates(races.summarize(cases, outcomes))
    assert rates["precision"] == races.TARGETS["precision"]
    assert races.target_failures(cases, outcomes) == []


def test_baseline_failures_names_an_entry_not_beaten():
    cases = races.load_cases()
    outcomes = races.scan_arm_outcomes(cases)
    baseline = {
        "backends": {
            "perfect": {
                "noise_rate": 0.0,
                "overall_catch": 1.0,
                "clean_cases_scored": 7,
                "clean_cases_flagged": 0,
            }
        }
    }
    reasons = races.baseline_failures(cases, outcomes, baseline)
    assert len(reasons) == 2, reasons
    assert all("perfect" in r for r in reasons)
    assert any("recall" in r for r in reasons)
    assert any("precision" in r for r in reasons)


def test_scan_check_exits_zero_on_the_real_fixtures(capsys):
    assert races.main(["--scan-check"]) == 0
    out = capsys.readouterr().out
    assert "recall 1.00" in out and "precision 1.00" in out


def test_scan_check_exits_one_when_the_scan_breaks(monkeypatch, capsys):
    monkeypatch.setattr(
        races,
        "scan_arm_outcomes",
        lambda cases: {c.name: races.SILENT for c in cases},
    )
    assert races.main(["--scan-check"]) == 1
    err = capsys.readouterr().err
    assert "below the written target" in err
    assert "does not beat" in err
