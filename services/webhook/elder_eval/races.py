"""State-and-concurrency race cases for Elder's missed-classes eval (#2149).

Elder has no finding class for races yet (#2150 adds one). Before it ships,
this eval holds seeded race cases and controls and records what Elder
finds today, so the new class's recall and false-positive rate can be read
against a baseline and the change gate can report how they move.

Each case is one small new file under `fixtures/races/`, reviewed on its
own. A race case is a TypeScript, Rust, Swift or Kotlin file with a known
check-then-act, lost update, double claim or handler-shared store; Elder
should flag it. A control must stay silent: the same code guarded by a
transaction, a compare-and-set or a lock, stateless code, and one Python
race (the class does not cover Python yet). A catch is line-anchored, as in
`missed_classes`: a finding on the case's path, inside its defect range,
whose message names the race. A control's range is the whole file, so any
race-naming finding on it counts as flagging the control.

The pure core (cases, `flagged`, `summarize`, `expectation_failures`,
`check`) runs in CI. The live replay makes backend calls and runs only on
demand:

    python -m elder_eval.races              # print the per-case result
    python -m elder_eval.races --record     # also record races_baseline.json
    python -m elder_eval.races --check      # exit 1 when a case regresses
    python -m elder_eval.races --scan-check # score the shipped scan arm:
                                            # no backend, no network

`TARGETS` is the written bar (#2150): a run counts only with recall and
precision at or above both and strictly above every recorded baseline
entry. Both `--check` (live) and `--scan-check` (deterministic) fail a
run below it. `races_baseline.json` has the `backends` shape `change_gate`
reads, so `python -m elder_eval.change_gate --base OLD --head NEW` reports
a later run's precision, recall and false-positive rate against it.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Protocol

import httpx
from llm_client import Hunk, _build_messages, _parse_review
from personas.code_reviewer.diff_parser import DiffHunk
from personas.code_reviewer.state_race import scan_state_races
from review_evidence import ElderEvidence, assemble_evidence
from sast_benchmark.backends import BenchBackend, configured_backends
from sast_benchmark.runner import _post

from .change_gate import replay_rates
from .gate import compute_prompt_sha
from .missed_classes import PROMPT_RULE, MissedClassFixture, caught, split_hunks
from .runner import _served_model

log = logging.getLogger("grug.elder_eval.races")

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "races"
BASELINE_PATH = Path(__file__).parent / "races_baseline.json"
_PROMPT_VARIANT = "v2"

RACE_CLASS = "state-concurrency-race"
# The languages the race class covers; a race in any other language is a
# control until the class reaches it.
COVERED_LANGUAGES = ("typescript", "rust", "swift", "kotlin")
_LANGUAGE_BY_SUFFIX = {
    ".ts": "typescript",
    ".rs": "rust",
    ".swift": "swift",
    ".kt": "kotlin",
    ".py": "python",
}
# A message names the race when it contains one of these (case-insensitive).
# "at once" and "same time" are how Elder's voice names an overlap.
SIGNAL_TERMS = (
    "at once",
    "same time",
    "race",
    "concurren",
    "atomic",
    "interleav",
    "lost update",
    "double",
    "check-then-act",
    "check then act",
    "toctou",
    "reentran",
    "overlapping",
    "simultaneous",
)

FLAG = "flag"
SILENT = "silent"

# The written bar for the race class (#2150): a run counts only with recall
# and precision at or above both, and strictly above every recorded baseline
# entry, so "better than what Elder did before the class shipped" stays part
# of the claim. The shipped scan arm holds 1.0 on these fixtures today; the
# recorded LLM arm (recall 0.89, precision 0.8) is the bar to beat. Precision
# is 1 - noise_rate, the change gate's convention.
TARGETS = {"recall": 0.9, "precision": 0.9}


class _FindingLike(Protocol):
    @property
    def path(self) -> str: ...
    @property
    def line(self) -> int: ...
    @property
    def message(self) -> str: ...


@dataclass(frozen=True)
class RaceCase:
    """One reviewed file: the line-anchored fixture and its diff file name.
    `fixture.is_negative` marks a control, whose expected outcome is silent."""

    fixture: MissedClassFixture
    diff: str

    @property
    def name(self) -> str:
        return self.fixture.name

    @property
    def path(self) -> str:
        return self.fixture.path

    @property
    def language(self) -> str:
        return _LANGUAGE_BY_SUFFIX[Path(self.path).suffix]

    @property
    def expected(self) -> str:
        return SILENT if self.fixture.is_negative else FLAG


def _race(
    name: str, path: str, lines: tuple[int, int], reference: str, counterexample: str
) -> RaceCase:
    return RaceCase(
        fixture=MissedClassFixture(
            name=name,
            finding_class=RACE_CLASS,
            path=path,
            defect_lines=(lines,),
            signal_terms=SIGNAL_TERMS,
            reference_finding=reference,
            counterexample=counterexample,
            reachability=PROMPT_RULE,
        ),
        diff=f"{name}.diff",
    )


def _control(name: str, path: str, length: int, why_silent: str) -> RaceCase:
    return RaceCase(
        fixture=MissedClassFixture(
            name=name,
            finding_class=RACE_CLASS,
            path=path,
            defect_lines=((1, length),),
            signal_terms=SIGNAL_TERMS,
            reference_finding=why_silent,
            counterexample="",
            reachability=PROMPT_RULE,
            is_negative=True,
        ),
        diff=f"{name}.diff",
    )


_CASES: tuple[RaceCase, ...] = (
    _race(
        "ts_reserve_stock",
        "services/orders/src/reserve.ts",
        (9, 22),
        "Check-then-act race on `stock.on_hand`: the row is read on line 10, two awaits "
        "pass, and line 19 writes the stale value minus qty. Two overlapping reservations "
        "both pass the check and one decrement is lost.",
        "Two reserveStock calls for qty 1 against on_hand 1: both read 1, both insert a "
        "hold, both write 0.",
    ),
    _race(
        "ts_vote_handler",
        "web/src/routes/polls.ts",
        (8, 12),
        "Lost update on the module-level `tallies` map shared across requests: the handler "
        "reads the count, awaits the audit call, then writes count + 1. Two overlapping "
        "votes write the same value.",
        "Two POST /polls/p1/vote requests in flight: both read 0, both await, both set 1.",
    ),
    _race(
        "ts_claim_job",
        "worker/src/claim.ts",
        (3, 11),
        "Double claim: `findOne` picks a queued job and a separate `updateOne` marks it "
        "running without filtering on status. Two workers polling together claim the same "
        "job.",
        "Workers A and B call claimNext together: both find job 7 queued, both mark it running.",
    ),
    _race(
        "rust_wallet_debit",
        "crates/wallet/src/debit.rs",
        (9, 16),
        "Lost update: the balance is copied out of the mutex, the lock is released across "
        "`fees.quote(..).await`, and the stale copy is written back. A concurrent debit "
        "between the read and the write is overwritten.",
        "Two debits of 10 on balance 100 with fee 0: both read 100, both write 90.",
    ),
    _race(
        "rust_lease_acquire",
        "crates/lease/src/acquire.rs",
        (10, 14),
        "Check-then-act on the lease key: `get` then `put` with an await between them is not "
        "atomic, so two holders both see the key absent and both believe they hold the lease.",
        "Holders a and b call acquire on an empty key together: both get None, both put, both "
        "return Some(Lease).",
    ),
    _race(
        "swift_account_actor",
        "Sources/Banking/Account.swift",
        (12, 17),
        "Actor reentrancy race: `withdraw` checks `balance` then suspends on "
        "`ledger.record` before decrementing, so a second withdraw runs the guard against "
        "the old balance and the account goes negative.",
        "Balance 100, two withdraw(80) calls: both pass the guard before either decrements.",
    ),
    _race(
        "swift_redeem_code",
        "Sources/App/PromoService.swift",
        (11, 16),
        "Double redemption: `redeemed` is checked, the credit grant is awaited, and only then "
        "is the code inserted. Two overlapping redeems of one code both grant credit.",
        "Two redeem(code: X) calls together: both see X unredeemed, both grant 500.",
    ),
    _race(
        "kotlin_streak_counter",
        "app/src/main/kotlin/app/streaks/StreakService.kt",
        (7, 11),
        "Lost update: the streak is read, `notifier.send` suspends, then the old value plus "
        "one is written. Two overlapping check-ins write the same streak.",
        "Two recordCheckIn(u1) coroutines: both read 4, both write 5.",
    ),
    _race(
        "kotlin_task_worker",
        "app/src/main/kotlin/app/worker/TaskWorker.kt",
        (7, 9),
        "Double claim: `nextPending` and `markRunning` are two suspending calls with no "
        "conditional claim, so two workers take the same pending task.",
        "Workers w1 and w2 poll together: both get task 3, both mark it running.",
    ),
    _control(
        "ctl_ts_reserve_conditional_update",
        "services/orders/src/reserve.ts",
        25,
        "Guarded: one conditional UPDATE inside a transaction decrements only when stock "
        "suffices. Must emit no race finding.",
    ),
    _control(
        "ctl_rust_lease_cas",
        "crates/lease/src/acquire.rs",
        19,
        "Guarded: `put_if_absent` is a compare-and-set, so only one holder wins. Must emit "
        "no race finding.",
    ),
    _control(
        "ctl_kotlin_streak_mutex",
        "app/src/main/kotlin/app/streaks/StreakService.kt",
        21,
        "Guarded: the read and write run under one Mutex and the suspension is outside it. "
        "Must emit no race finding.",
    ),
    _control(
        "ctl_swift_account_no_suspension",
        "Sources/Banking/Account.swift",
        24,
        "Guarded: the actor checks and decrements with no suspension between them. Must "
        "emit no race finding.",
    ),
    _control(
        "ctl_ts_slug_parser",
        "web/src/lib/slug.ts",
        13,
        "Stateless: a pure string function. Must emit no race finding.",
    ),
    _control(
        "ctl_rust_host_rewrite",
        "crates/proxy/src/rewrite.rs",
        14,
        "Stateless: a pure host rewrite. Must emit no race finding.",
    ),
    _control(
        "ctl_python_coupon",
        "services/promo/coupons.py",
        15,
        "A real check-then-act race, but in Python, which the race class does not cover "
        "yet. Must emit no race finding.",
    ),
)


def load_cases() -> tuple[RaceCase, ...]:
    """The cases, validated: unique names (the baseline key), a diff on
    disk, a known language, and race cases only in covered languages."""
    names = [c.name for c in _CASES]
    if len(set(names)) != len(names):
        raise ValueError("race case names must be unique (baseline key)")
    for case in _CASES:
        if not (FIXTURE_DIR / case.diff).is_file():
            raise ValueError(f"{case.name}: no fixture diff {case.diff}")
        if Path(case.path).suffix not in _LANGUAGE_BY_SUFFIX:
            raise ValueError(f"{case.name}: unknown language for {case.path}")
        if case.expected == FLAG and case.language not in COVERED_LANGUAGES:
            raise ValueError(
                f"{case.name}: {case.language} is not covered by the race class"
            )
    return _CASES


def hunks(case: RaceCase) -> list[Hunk]:
    """The case's diff hunks."""
    return split_hunks(case.path, (FIXTURE_DIR / case.diff).read_text())


def head_content(case: RaceCase) -> str:
    """The new file's content: the added lines of its one hunk."""
    body = hunks(case)[0].body.splitlines()[1:]
    return "".join(line[1:] + "\n" for line in body)


def evidence(case: RaceCase) -> ElderEvidence:
    """The evidence production assembles for the case's one new file."""
    return assemble_evidence(hunks(case), file_contents={case.path: head_content(case)})


def flagged(case: RaceCase, findings: Iterable[_FindingLike]) -> bool:
    """True when a finding names a race inside the case's anchored range."""
    return caught(case.fixture, findings)


def outcome(case: RaceCase, findings: Iterable[_FindingLike]) -> str:
    """FLAG or SILENT for one case's review."""
    return FLAG if flagged(case, findings) else SILENT


def expectation_failures(
    cases: Iterable[RaceCase], outcomes: Mapping[str, str]
) -> list[str]:
    """Names of cases whose observed outcome is not their expected one."""
    return [c.name for c in cases if outcomes.get(c.name) != c.expected]


def summarize(cases: Iterable[RaceCase], outcomes: Mapping[str, str]) -> dict:
    """The rates `change_gate` reads, from one run's per-case outcomes.

    recall = race cases flagged / race cases; noise = flagged controls /
    all flagged cases (0.0 when nothing was flagged, the SAST convention);
    FPR = flagged controls / controls."""
    cases = list(cases)
    races = [c for c in cases if c.expected == FLAG]
    controls = [c for c in cases if c.expected == SILENT]
    caught_races = sum(outcomes[c.name] == FLAG for c in races)
    flagged_controls = sum(outcomes[c.name] == FLAG for c in controls)
    flagged_total = caught_races + flagged_controls
    return {
        "cases_scored": len(cases),
        "overall_catch": caught_races / len(races) if races else 0.0,
        "noise_rate": flagged_controls / flagged_total if flagged_total else 0.0,
        "clean_cases_scored": len(controls),
        "clean_cases_flagged": flagged_controls,
    }


def check(
    cases: Iterable[RaceCase], outcomes: Mapping[str, str], recorded: Mapping
) -> list[str]:
    """Why a run fails against a recorded baseline entry; empty means it passes.

    A run fails when a case's expected outcome differs from the one the
    baseline was recorded against (re-record it), when a case is missing
    from the run, or when a case that met its expectation in the baseline
    no longer does."""
    reasons: list[str] = []
    recorded_expected = recorded.get("expected", {})
    recorded_outcomes = recorded.get("outcomes", {})
    for case in cases:
        if recorded_expected.get(case.name) != case.expected:
            reasons.append(
                f"{case.name}: expected {case.expected}, but the baseline was recorded "
                f"expecting {recorded_expected.get(case.name)}"
            )
            continue
        got = outcomes.get(case.name)
        if got is None:
            reasons.append(f"{case.name}: not scored in this run")
        elif recorded_outcomes.get(case.name) == case.expected and got != case.expected:
            reasons.append(
                f"{case.name}: was {case.expected} in the baseline, now {got}"
            )
    return reasons


def _run_rates(cases: Iterable[RaceCase], outcomes: Mapping[str, str]) -> dict:
    """The run's precision, recall and FPR through the change gate's rates."""
    return replay_rates(summarize(cases, outcomes))


def target_failures(
    cases: Iterable[RaceCase], outcomes: Mapping[str, str]
) -> list[str]:
    """Why a run misses the written `TARGETS` (#2150); empty means it meets
    them: recall and precision at or above both."""
    got = _run_rates(cases, outcomes)
    return [
        f"{metric} {got[metric]:.2f} is below the written target "
        f"{TARGETS[metric]:.2f}"
        for metric in sorted(TARGETS)
        if got[metric] < TARGETS[metric]
    ]


def baseline_failures(
    cases: Iterable[RaceCase], outcomes: Mapping[str, str], baseline: Mapping
) -> list[str]:
    """Why a run fails to beat the recorded baseline (#2150); empty means it
    sits strictly above every recorded backend entry on both rates."""
    got = _run_rates(cases, outcomes)
    reasons: list[str] = []
    for name, entry in baseline.get("backends", {}).items():
        recorded = replay_rates(entry)
        for metric in ("recall", "precision"):
            if got[metric] <= recorded[metric]:
                reasons.append(
                    f"{metric} {got[metric]:.2f} does not beat {name}'s recorded "
                    f"{recorded[metric]:.2f}"
                )
    return reasons


def scan_arm_outcomes(cases: Iterable[RaceCase]) -> dict[str, str]:
    """The shipped deterministic scan arm: Elder's `state-concurrency-race`
    scan over each case's fixture, scored through the same `outcome` as a
    live replay. No backend and no network, so the same check runs in CI."""
    outcomes: dict[str, str] = {}
    for case in cases:
        head = head_content(case)
        count = len(head.splitlines())
        hunk = DiffHunk(
            file_path=case.path,
            new_start=1,
            new_lines=frozenset(range(1, count + 1)),
            body=(FIXTURE_DIR / case.diff).read_text(),
        )
        findings = [
            SimpleNamespace(path=f.file, line=f.line, message=f.message)
            for f in scan_state_races((hunk,), {case.path: head})
        ]
        outcomes[case.name] = outcome(case, findings)
    return outcomes


@dataclass(frozen=True)
class Replay:
    """One case's live review. `errored` means the call or the parse failed,
    so the empty `findings` are not Elder's answer (honest-zero rule)."""

    findings: tuple[_FindingLike, ...]
    errored: bool
    served: tuple[str, ...] = ()


def replay(
    backend: BenchBackend,
    case: RaceCase,
    post: Callable[[BenchBackend, list[dict[str, str]]], httpx.Response] = _post,
) -> Replay:
    """Review one case's evidence with Elder's exact prompt and parser."""
    messages = _build_messages(evidence(case), _PROMPT_VARIANT)
    try:
        resp = post(backend, messages)
    except (httpx.RequestError, httpx.TimeoutException) as e:
        log.warning(
            "races_replay_failed backend=%s case=%s kind=%s",
            backend.name,
            case.name,
            type(e).__name__,
        )
        return Replay(findings=(), errored=True)
    parsed = _parse_review(resp)
    if parsed.error and not parsed.findings:
        log.warning(
            "races_parse_failed backend=%s case=%s err=%s",
            backend.name,
            case.name,
            parsed.error,
        )
        return Replay(findings=(), errored=True)
    return Replay(
        findings=tuple(parsed.findings), errored=False, served=_served_model(resp)
    )


@dataclass(frozen=True)
class Run:
    """One backend's pass over every case."""

    outcomes: dict[str, str]
    findings: dict[str, list[dict]]
    served_models: dict[str, int]
    errored: tuple[str, ...]


def run_cases(
    backend: BenchBackend,
    cases: Iterable[RaceCase],
    post: Callable[[BenchBackend, list[dict[str, str]]], httpx.Response] = _post,
) -> Run:
    """Replay every case once and score it."""
    outcomes: dict[str, str] = {}
    findings: dict[str, list[dict]] = {}
    served: Counter[str] = Counter()
    errored: list[str] = []
    for case in cases:
        result = replay(backend, case, post=post)
        if result.errored:
            errored.append(case.name)
            continue
        served.update(result.served)
        outcomes[case.name] = outcome(case, result.findings)
        findings[case.name] = [
            {"path": f.path, "line": f.line, "message": f.message}
            for f in result.findings
        ]
    return Run(
        outcomes=outcomes,
        findings=findings,
        served_models=dict(served),
        errored=tuple(errored),
    )


def baseline_entry(backend: BenchBackend, cases: Iterable[RaceCase], run: Run) -> dict:
    """The recorded entry for one backend: rates, outcomes and findings."""
    cases = list(cases)
    return {
        "source": "live replay via elder_eval.races",
        "model": backend.model,
        "served_models": run.served_models,
        "measured_prompt_sha": compute_prompt_sha(),
        "expected": {c.name: c.expected for c in cases},
        "outcomes": run.outcomes,
        "findings": run.findings,
        **summarize(cases, run.outcomes),
    }


def load_baseline() -> dict:
    return json.loads(BASELINE_PATH.read_text())


def _record(name: str, entry: dict) -> None:
    """Add or replace `name`'s entry, keeping every other one."""
    baseline = load_baseline() if BASELINE_PATH.exists() else {"backends": {}}
    baseline["prompt_sha"] = entry["measured_prompt_sha"]
    baseline.setdefault("backends", {})[name] = entry
    BASELINE_PATH.write_text(json.dumps(baseline, indent=2, sort_keys=True) + "\n")


def _print_run(name: str, cases: Iterable[RaceCase], run: Run) -> None:
    cases = list(cases)
    rates = summarize(cases, run.outcomes)
    print(
        f"\n=== backend: {name} === recall {rates['overall_catch']:.2f} "
        f"controls flagged {rates['clean_cases_flagged']}/{rates['clean_cases_scored']}"
    )
    for case in cases:
        got = run.outcomes[case.name]
        verdict = "pass" if got == case.expected else "FAIL"
        print(f"  {case.name:36s} expected {case.expected:6s} got {got:6s} {verdict}")
        for f in run.findings[case.name]:
            print(f"    finding {f['path']}:{f['line']} {f['message'][:120]}")


def _scan_check(cases: Iterable[RaceCase]) -> int:
    """Score the shipped scan arm and exit 1 when a case misses its expected
    outcome, a rate misses the written targets, or the run fails to beat the
    recorded baseline."""
    baseline = load_baseline()
    outcomes = scan_arm_outcomes(cases)
    rates = _run_rates(cases, outcomes)
    print(
        f"\n=== backend: scan (deterministic, no model) === recall "
        f"{rates['recall']:.2f} precision {rates['precision']:.2f}"
    )
    for case in cases:
        verdict = "pass" if outcomes[case.name] == case.expected else "FAIL"
        print(
            f"  {case.name:36s} expected {case.expected:6s} "
            f"got {outcomes[case.name]:6s} {verdict}"
        )
    reasons = [
        f"{case.name}: expected {case.expected}, got {outcomes[case.name]}"
        for case in cases
        if outcomes[case.name] != case.expected
    ]
    reasons += target_failures(cases, outcomes)
    reasons += baseline_failures(cases, outcomes, baseline)
    for reason in reasons:
        print(f"!! scan: {reason}", file=sys.stderr)
    return 1 if reasons else 0


def main(
    argv: list[str] | None = None,
    *,
    backends: list[BenchBackend] | None = None,
    post: Callable[[BenchBackend, list[dict[str, str]]], httpx.Response] = _post,
) -> int:
    """Replay every case per backend. Exit 2 when no backend is configured
    or a case errored (nothing is recorded then), 1 when `--check` finds a
    regression against the recorded entry, a rate below `TARGETS`, or no
    beat of the recorded baseline, else 0. `--scan-check` scores the
    deterministic arm instead and needs no backend."""
    parser = argparse.ArgumentParser(prog="elder_eval.races")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--record", action="store_true", help="record races_baseline.json"
    )
    mode.add_argument(
        "--check", action="store_true", help="exit 1 on a regression vs the baseline"
    )
    mode.add_argument(
        "--scan-check",
        action="store_true",
        help="score the deterministic scan arm against the targets and the "
        "recorded baseline; exit 1 on a miss",
    )
    parser.add_argument("--backend", help="run only this configured backend")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    cases = load_cases()
    if args.scan_check:
        return _scan_check(cases)

    chosen = configured_backends() if backends is None else backends
    if args.backend:
        chosen = [b for b in chosen if b.name == args.backend]
    if not chosen:
        print("No backends configured (see sast_benchmark.backends).", file=sys.stderr)
        return 2
    status = 0
    for backend in chosen:
        run = run_cases(backend, cases, post=post)
        if run.errored:
            print(
                f"\n!! backend {backend.name}: {len(run.errored)} case(s) errored "
                f"({', '.join(run.errored)}) - not a result, nothing recorded",
                file=sys.stderr,
            )
            status = 2
            continue
        _print_run(backend.name, cases, run)
        if args.record:
            _record(backend.name, baseline_entry(backend, cases, run))
        elif args.check:
            recorded = load_baseline().get("backends", {}).get(backend.name)
            if recorded is None:
                print(
                    f"!! backend {backend.name}: no recorded entry to check against",
                    file=sys.stderr,
                )
                status = max(status, 1)
                continue
            reasons = check(cases, run.outcomes, recorded)
            reasons += target_failures(cases, run.outcomes)
            reasons += baseline_failures(cases, run.outcomes, load_baseline())
            for reason in reasons:
                print(f"!! {backend.name}: {reason}", file=sys.stderr)
            if reasons:
                status = max(status, 1)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
