"""Pure scoring for the Elder replay eval (#361 slice 2, #537).

NO LLM, NO I/O, fully deterministic - the CI-safe core, unit-tested with
synthetic ledger rows + replays. The live runner produces `CaseReplay`s;
this module turns them into per-class catch-rate + noise-rate and
compares against the committed baseline.

Metrics:
- CATCH (per ledger class, over non-errored cases that expect it): the
  replay emitted >= 1 finding in any of the class's bridged Elder classes.
- OVERALL CATCH (micro): caught (case, class) cells / expected cells.
- NOISE: findings on clean fixtures or (case, class) cells labeled as
  false positives / all replay findings. 0.0 when nothing was
  emitted (vacuously noise-free, mirroring the SAST precision convention).
- CLEAN CASES (grug#1568): scored cases with nothing to catch (clean
  fixtures and clean controls), and how many of them drew >= 1 finding.
  Their ratio is the replay's false-positive rate.
- HONEST-ZERO RULE: an errored case is EXCLUDED from every denominator
  and listed in `errored_cases` - a non-run is not a miss, and an
  all-errored sweep must never record as a valid (zero) baseline.
  Excluded from RATES, but not from the GATE: `compare_to_baseline`
  flags errored cases and `cases_scored` shrinkage as regressions (a
  partial run must not pass as complete).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from .corpus import EvalCase


@dataclass(frozen=True)
class CaseReplay:
    """One case's replay outcome: ELDER-normalized class -> finding count.
    `errored` = the replay could not run (fetch/transport/parse failure) -
    distinguishable from "Elder found nothing" ({} with errored=False).
    `truncated` = the diff exceeded the hunk budget and was bounded; the
    case still scores, but its misses may be amputation, not Elder."""

    case_id: str
    emitted: Mapping[str, int]
    errored: bool
    truncated: bool = False
    # #545: True when this replay used the pre-fix snapshot diff
    # (base...anchor_sha) rather than the PR's final merged diff. Only
    # meaningful when errored=False - a non-run has no diff to speak of.
    anchored: bool = False
    # #859 follow-up: True when the diff was too big for one bounded
    # cohort and was reviewed via multiple staged `_post` calls (the real
    # `plan_review` packer) instead of a single monolithic call. Rides
    # into the report/baseline (`staged_cases`) so a reader can see that
    # this case's number describes a different methodology than an
    # unstaged replay - not silently the same measurement, just faster.
    staged: bool = False
    # grug#916: which backend(s) ACTUALLY produced this replay's findings.
    # `--production` drives `review_diff`, whose chain falls back on its
    # own (cloud tier -> Cave) without raising, so the backend an operator
    # CONFIGURED is not necessarily the backend that answered. Recording
    # the response's real attribution is what keeps a run that silently
    # fell through to the fallback from being read as a measurement of
    # the configured tier. Empty = the replay carried no attribution
    # (bench mode, where the single configured backend IS the answer).
    backends: tuple[str, ...] = ()
    # grug#1231: the model's answer hit the output cap before its findings
    # list closed; the replay scored the complete findings before the cut.
    # grug#989: also set when a cohort returned exactly the response
    # schema's `maxItems`, which stops a runaway list as valid JSON.
    # A different fact from `truncated` (the INPUT diff was bounded).
    output_truncated: bool = False
    # grug#843: the model id(s) the backend's responses said answered this
    # replay (the chat-completions `model` field), distinct and sorted. The
    # spark gateway rewrites `spark:warm-any` to whichever tag it picked,
    # so this, not the configured id, is what the replay measured. Empty =
    # the response named no model (production mode, or a server that omits
    # the field).
    served_models: tuple[str, ...] = ()


@dataclass(frozen=True)
class EvalReport:
    """Scored outcome over the corpus. `per_class_catch` keys are LEDGER
    classes (the ground-truth vocabulary). Empty when every case errored."""

    per_class_catch: dict[str, float]
    overall_catch: float
    noise_rate: float
    errored_cases: tuple[str, ...]
    truncated_cases: tuple[str, ...]
    out_of_taxonomy: dict[str, int]
    unknown_verdicts: dict[str, int]
    cases_scored: int
    # #895: cases whose PR is a KNOWN, permanently dead GitHub reference
    # (case_id -> reason) - excluded from every denominator like an errored
    # case, but reported separately: unlike `errored_cases`, this bucket
    # names an already-diagnosed corpus problem, not a fresh one.
    unresolvable_cases: dict[str, str] = field(default_factory=dict)
    # #545: scored cases replayed against the pre-fix snapshot, not the PR's
    # final merged diff. `cases_scored - len(anchored_cases)` scored on the
    # final diff instead - the KNOWN METHODOLOGY BIAS corpus slice.
    anchored_cases: tuple[str, ...] = ()
    # #859 follow-up: scored cases whose diff was too big for one bounded
    # cohort and was staged into multiple calls instead of one monolithic
    # request. Named explicitly (not folded into `truncated_cases`, a
    # different fact: staging still reviews every kept hunk, it just costs
    # more than one call) so the comparability caveat is visible, not
    # inferred.
    staged_cases: tuple[str, ...] = ()
    # grug#916: backend name -> scored cases it answered for. A
    # `--production` run configured for one backend priority can be served
    # entirely by the chain's FALLBACK without erroring anywhere, so the
    # report must name who actually answered rather than let the reader
    # assume it was whoever they configured.
    backend_attribution: dict[str, int] = field(default_factory=dict)
    # grug#1231: scored cases whose answer was cut off at the output cap (or,
    # grug#989, stopped at the findings bound) and scored on the complete
    # findings before the cut. Kept apart from
    # `truncated_cases` (input diff bounded) so neither caveat hides the other.
    output_truncated_cases: tuple[str, ...] = ()
    # grug#843: served model id -> scored cases it answered. More than one
    # key means the run was answered by several models, so its rates are
    # not any one model's score.
    served_models: dict[str, int] = field(default_factory=dict)
    # grug#1568: scored clean cases (nothing to catch) and the ones that drew
    # at least one finding - the false-positive rate's two counts.
    clean_cases_scored: int = 0
    clean_cases_flagged: int = 0

    @property
    def all_errored(self) -> bool:
        """True when NOTHING scored - the run is broken, not a result."""
        return self.cases_scored == 0 and bool(self.errored_cases)


def _bucket_case(
    case: EvalCase,
    replays: Mapping[str, CaseReplay],
    *,
    unresolvable: dict[str, str],
    errored: list[str],
) -> CaseReplay | None:
    """Sort one case into its excluded bucket, or hand back its replay to
    score. Mutates `unresolvable`/`errored` in place - split out of
    `score()` (#895) to keep that function's branching under the
    complexity cap; the case-level buckets it decides between (a KNOWN
    unresolvable PR, an unscorable case, a missing/errored replay) have no
    shared state with each other or with the scoring loop below."""
    if case.unresolvable_reason:
        # #895: a KNOWN, permanently dead PR - never attempted (the
        # runner skips it), so it carries no replay entry either way.
        # Reported on its own, not folded into `errored_cases`, which
        # is meant to flag NEW breakage.
        unresolvable[case.case_id] = case.unresolvable_reason
        return None
    if not case.scorable:
        # Nothing replayable, but its excluded-row counts (caller's
        # out_of_taxonomy/unknown_verdicts update) must still reach the
        # report - a fully out-of-taxonomy case is not an errored case,
        # and not invisible either.
        return None
    replay = replays.get(case.case_id)
    if replay is None or replay.errored:
        errored.append(case.case_id)
        return None
    return replay


def _note_caveats(
    case_id: str,
    replay: CaseReplay,
    *,
    truncated: list[str],
    anchored: list[str],
    staged: list[str],
    output_truncated: list[str],
) -> None:
    """Append a scored replay's case id to each caveat bucket it belongs to
    (split out of `score()` to keep its branching under the complexity cap;
    the buckets are independent flags with no shared state)."""
    for flag, bucket in (
        (replay.truncated, truncated),
        (replay.anchored, anchored),
        (replay.staged, staged),
        (replay.output_truncated, output_truncated),
    ):
        if flag:
            bucket.append(case_id)


def score(
    cases: Sequence[EvalCase], replays: Mapping[str, CaseReplay]
) -> EvalReport:
    """Join cases with their replays and compute the report. A case with no
    replay entry counts as errored (it did not run)."""
    expected_cells: Counter[str] = Counter()
    caught_cells: Counter[str] = Counter()
    noise = 0
    total_emitted = 0
    errored: list[str] = []
    truncated: list[str] = []
    anchored: list[str] = []
    staged: list[str] = []
    output_truncated: list[str] = []
    attribution: Counter[str] = Counter()
    served: Counter[str] = Counter()
    out_of_taxonomy: Counter[str] = Counter()
    unknown_verdicts: Counter[str] = Counter()
    unresolvable: dict[str, str] = {}
    scored = 0
    clean_scored = 0
    clean_flagged = 0

    # An orphan replay (no matching case) would silently vanish from every
    # metric - surface it loudly, it means the join key drifted.
    orphans = set(replays) - {c.case_id for c in cases}
    if orphans:
        raise ValueError(f"replays reference unknown cases: {sorted(orphans)}")

    for case in cases:
        out_of_taxonomy.update(case.out_of_taxonomy)
        unknown_verdicts.update(case.unknown_verdicts)
        replay = _bucket_case(case, replays, unresolvable=unresolvable, errored=errored)
        if replay is None:
            continue
        _note_caveats(
            case.case_id, replay,
            truncated=truncated, anchored=anchored, staged=staged,
            output_truncated=output_truncated,
        )
        attribution.update(replay.backends)
        served.update(replay.served_models)
        scored += 1
        emitted_classes = {c for c, n in replay.emitted.items() if n > 0}
        if case.clean:
            clean_scored += 1
            clean_flagged += int(bool(emitted_classes))
        for ledger_cls, elder_set in case.expected_classes.items():
            expected_cells[ledger_cls] += 1
            if emitted_classes & elder_set:
                caught_cells[ledger_cls] += 1
        expected_elder_classes = {
            elder_class
            for elder_classes in case.expected_classes.values()
            for elder_class in elder_classes
        }
        for elder_cls, n in replay.emitted.items():
            total_emitted += n
            clean_fixture = case.fixture is not None and not case.expected_classes
            unexpected_control_class = (
                case.clean_control and elder_cls not in expected_elder_classes
            )
            if (
                clean_fixture
                or elder_cls in case.fp_only_classes
                or unexpected_control_class
            ):
                noise += n

    per_class = {
        cls: caught_cells[cls] / expected_cells[cls] for cls in expected_cells
    }
    total_expected = sum(expected_cells.values())
    return EvalReport(
        per_class_catch=per_class,
        overall_catch=(
            sum(caught_cells.values()) / total_expected if total_expected else 0.0
        ),
        noise_rate=noise / total_emitted if total_emitted else 0.0,
        errored_cases=tuple(errored),
        truncated_cases=tuple(truncated),
        out_of_taxonomy=dict(out_of_taxonomy),
        unknown_verdicts=dict(unknown_verdicts),
        cases_scored=scored,
        anchored_cases=tuple(anchored),
        staged_cases=tuple(staged),
        output_truncated_cases=tuple(output_truncated),
        backend_attribution=dict(attribution),
        served_models=dict(served),
        unresolvable_cases=unresolvable,
        clean_cases_scored=clean_scored,
        clean_cases_flagged=clean_flagged,
    )


# grug#843: a model id with this prefix is a spark-gateway ROUTING ALIAS
# (`spark:warm-any`), not a model. It names whichever tag is warm when the
# request lands, so on its own it can never say which model a score
# belongs to.
_ROUTING_ALIAS_PREFIX = "spark:"


def is_routing_alias(model: str) -> bool:
    """True when `model` is a gateway routing alias rather than a model id."""
    return model.startswith(_ROUTING_ALIAS_PREFIX)


def model_identity(entry: Mapping) -> str | None:
    """The ONE model a baseline entry measured, or None when that cannot be
    known (grug#843).

    The served model (what the responses said answered) wins over the
    configured one, because an alias or a gateway fallback can hand the
    request to a different model than the one asked for. With no served
    model on record, a concrete configured id stands in for it; a routing
    alias does not. Several served models mean the rates mix models, so
    there is no single identity to attribute them to."""
    served = entry.get("served_models") or {}
    if len(served) == 1:
        return next(iter(served))
    if served:
        return None
    configured = str(entry.get("model") or "")
    if not configured or is_routing_alias(configured):
        return None
    return configured


def describe_models(entry: Mapping) -> str:
    """One line naming what an entry says about its model, for messages."""
    served = entry.get("served_models") or {}
    served_text = (
        ", ".join(f"{name} x{n}" for name, n in sorted(served.items()))
        if served
        else "none reported"
    )
    return f"configured {entry.get('model') or '(none)'!s}, served {served_text}"


def model_entry(report: EvalReport, *, model: str) -> dict:
    """The two model-identity fields of a baseline entry, for `report` run
    against configured model id `model` (grug#843)."""
    return {
        "model": model,
        "served_models": dict(sorted(report.served_models.items())),
    }


def model_mismatch(
    report: EvalReport, backend_baseline: Mapping, *, model: str
) -> str | None:
    """Why `report` cannot be checked against `backend_baseline`, or None
    when both name the same single model (grug#843).

    A different model is not a regression: the old baseline's numbers say
    nothing about the new model, so comparing them would report a model
    swap as a prompt regression, or hide a worse model behind the old
    model's scores. Unknown on either side refuses too - that is the
    hostname-keyed baseline this issue was filed about."""
    run = model_entry(report, model=model)
    base_id = model_identity(backend_baseline)
    run_id = model_identity(run)
    if base_id is not None and base_id == run_id:
        return None
    return (
        f"baseline measured {base_id or 'an unknown model'} "
        f"({describe_models(backend_baseline)}); this run measured "
        f"{run_id or 'an unknown model'} ({describe_models(run)}). "
        "Scores from different or unknown models are not a regression "
        "signal - record a baseline for this model first"
    )


def to_baseline_dict(
    report: EvalReport, *, prompt_sha: str, backend: str, model: str
) -> dict:
    """Serialize one backend's report as the committed-baseline shape. The
    top level carries `prompt_sha` - the #537 CI gate key. `model` is the
    model id the run was CONFIGURED with (grug#843): a backend name alone
    once let a baseline recorded on one model be read as another's."""
    return {
        "prompt_sha": prompt_sha,
        "backends": {
            backend: {
                # grug#843: which model these numbers belong to. See
                # `model_identity` for how the two fields combine.
                **model_entry(report, model=model),
                # grug#1511: the prompt these numbers came from. The gate
                # compares it with the top-level sha, which a hand edit can
                # move.
                "measured_prompt_sha": prompt_sha,
                "overall_catch": report.overall_catch,
                "per_class_catch": dict(sorted(report.per_class_catch.items())),
                "noise_rate": report.noise_rate,
                "cases_scored": report.cases_scored,
                # grug#1568: the false-positive rate's counts, which the
                # replay change gate (change_gate.py) reports deltas of.
                "clean_cases_scored": report.clean_cases_scored,
                "clean_cases_flagged": report.clean_cases_flagged,
                "errored_cases": sorted(report.errored_cases),
                # Cases whose diff was hunk-bounded: their misses may be
                # amputation, not Elder - the baseline must say so.
                "truncated_cases": sorted(report.truncated_cases),
                # #545: which scored cases replayed the pre-fix snapshot vs
                # the PR's final merged diff - the anchored/unanchored split
                # a mixed corpus must keep visible, not average away.
                "anchored_cases": sorted(report.anchored_cases),
                # #859 follow-up: which scored cases were staged into
                # multiple bounded cohort calls instead of one monolithic
                # request - the comparability caveat a reader needs before
                # treating those cases' numbers as a like-for-like rerun.
                "staged_cases": sorted(report.staged_cases),
                # grug#1231: which scored cases' answers were cut off at the
                # output cap and scored on their complete findings only.
                "output_truncated_cases": sorted(report.output_truncated_cases),
                # grug#916: who actually answered. A baseline that does not
                # record this cannot be compared against a later run - the
                # two may name the same configured backend and have been
                # served by different ones.
                "backend_attribution": dict(
                    sorted(report.backend_attribution.items())
                ),
            }
        },
    }


def staged_cases_advisories(
    report: EvalReport, backend_baseline: dict
) -> list[str]:
    """Advisory-only methodology-shift notes for `--check` (#873).

    Compares `report.staged_cases` against the baseline's recorded
    `staged_cases`. A case that moved onto or off the staged path was
    measured with a different methodology (several bounded cohort calls
    sharing a review map, vs one monolithic call), so a catch/noise move
    may reflect the methodology shift rather than a real regression in
    what Elder catches. These are ADVISORY ONLY — they never fail the
    gate (see `compare_to_baseline`); `--check` prints them separately.
    """
    base_staged = set(backend_baseline.get("staged_cases", []) or [])
    new_staged = set(report.staged_cases or [])
    advisories: list[str] = []
    for case in sorted(new_staged - base_staged):
        advisories.append(
            f"case {case} is newly staged (methodology shift: staged cohort "
            "calls vs monolithic call — catch/noise moves may reflect the "
            "method, not a real regression)"
        )
    for case in sorted(base_staged - new_staged):
        advisories.append(
            f"case {case} is no longer staged (now measured the monolithic "
            "way the baseline measured it staged — catch/noise moves may "
            "reflect the method, not a real regression)"
        )
    return advisories


def compare_to_baseline(
    report: EvalReport,
    backend_baseline: dict,
    *,
    # Measured run-to-run sampling swing on the 12-case corpus (the Cave,
    # 2026-07-05) was ~0.09 overall catch; a tolerance below the noise
    # floor would page on dice rolls, not regressions.
    catch_tolerance: float = 0.10,
    noise_tolerance: float = 0.05,
) -> list[str]:
    """Regressions of `report` vs one backend's recorded scores. Empty list
    = no regression. Only classes PRESENT in the baseline are compared (a
    corpus can grow new classes without failing the check); a baseline
    class missing from the new report IS a regression (coverage lost).

    COVERAGE LOSS IS A REGRESSION: a run that errored cases or scored
    fewer cases than the baseline compares rates over a smaller corpus -
    a partial result must never read as a complete pass."""
    regressions: list[str] = []
    if report.errored_cases:
        regressions.append(
            f"{len(report.errored_cases)} case(s) errored (not scored): "
            f"{', '.join(report.errored_cases)}"
        )
    base_cases = int(backend_baseline.get("cases_scored", 0))
    if report.cases_scored < base_cases:
        regressions.append(
            f"cases_scored shrank {base_cases} -> {report.cases_scored} "
            "(coverage loss - rates are not comparable)"
        )
    base_overall = float(backend_baseline.get("overall_catch", 0.0))
    if report.overall_catch < base_overall - catch_tolerance:
        regressions.append(
            f"overall_catch regressed {base_overall:.2f} -> "
            f"{report.overall_catch:.2f}"
        )
    base_noise = float(backend_baseline.get("noise_rate", 0.0))
    if report.noise_rate > base_noise + noise_tolerance:
        regressions.append(
            f"noise_rate regressed {base_noise:.2f} -> {report.noise_rate:.2f}"
        )
    for cls, base_catch in backend_baseline.get("per_class_catch", {}).items():
        new = report.per_class_catch.get(cls)
        if new is None:
            regressions.append(f"class {cls} vanished from the report")
        elif new < float(base_catch) - catch_tolerance:
            regressions.append(
                f"class {cls} catch regressed {float(base_catch):.2f} -> {new:.2f}"
            )
    return regressions
