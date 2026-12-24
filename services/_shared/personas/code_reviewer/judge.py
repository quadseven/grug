"""LLM-as-a-judge orchestration for the Elder persona (#190).

Runs AFTER a review is published: grades each surviving finding via a
second LLM call (`llm_client.judge_findings`) and submits a per-finding
`is_real_bug` evaluation to DD LLM Obs. Ensemble findings fan the verdict
out to every producer span; legacy and deterministic findings fall back
to the response-level review span. Together with the reaction-poll
pipeline (#190b) this builds a ground-truth dataset for prompt optimization.

Best-effort contract: the developer already saw the review before this
runs. A judge failure — LLM down, parse error, DD submit error — must
never raise, never alter the review outcome. Every exit path swallows.

The judge is gated on two preconditions, both meaning "nothing useful
to record":
  - no findings (clean review - nothing to grade)
  - no finding-level or response-level span context (nowhere to attach
    the eval)
"""
from __future__ import annotations

import contextvars
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Callable, Optional, TypeVar, cast

import private_code
from llm_client import (
    BackendConfig,
    FindingJudgement,
    FindingOrigin,
    JUDGE_BATCH_SIZE,
    JUDGE_MAX_FINDINGS,
    JudgeFindingRepr,
    PrContext,
    _REVIEW_DEADLINE,
    _cave_judge_config,
    _review_deadline,
    cloud_judge_configs,
    judge_findings,
    submit_finding_evaluation,
)
from model_family import model_family
from personas.code_reviewer.intent_filter import INTENT_MISMATCH
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
from personas.code_reviewer.quarantine import quarantined_evidence, switch_on
from personas.code_reviewer.sast import EXPOSED_SECRET
from personas.code_reviewer.state_race import RULE as STATE_RACE_RULE
from personas.code_reviewer.state_race import refutation_names_guard
from personas.code_reviewer.verify_only import should_demote_inline
from ledger import VERIFIER_REVIEWER
from redact import redact_secrets
from review_evidence import ElderEvidence
from review_types import Severity

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.persona.code_reviewer.judge")

# Confidence at/above which a not-real verdict on a low/medium finding
# suppresses publication (#467, ADR-0011). A single global floor; per-repo
# thresholds learned from reactions are #361.
_JUDGE_CONFIDENCE_FLOOR = 0.7

# Only these severities are ever judge-suppressible - a high/critical finding
# ALWAYS publishes, so a judge FP on a critical can never hide it (#346).
_SUPPRESSIBLE_SEVERITIES: frozenset[Severity] = frozenset(("low", "medium"))

# Bounded concurrency caps for independent adjudication calls.
_JUDGE_MAX_WORKERS = 3
_FALSIFIER_MAX_WORKERS = 4
_FALSIFIER_MAX_WORKERS_ENV = "GRUG_FALSIFIER_MAX_WORKERS"

_T = TypeVar("_T")
_R = TypeVar("_R")


def _falsifier_max_workers() -> int:
    raw = os.getenv(_FALSIFIER_MAX_WORKERS_ENV, "").strip()
    if not raw:
        return _FALSIFIER_MAX_WORKERS
    try:
        parsed = int(raw)
    except ValueError:
        return _FALSIFIER_MAX_WORKERS
    return parsed if parsed >= 1 else _FALSIFIER_MAX_WORKERS


def _map_bounded(
    items: list[_T],
    fn: Callable[[_T], _R],
    *,
    max_workers: int,
) -> list[_R]:
    """Run `fn` across `items` in input order, bounding worker concurrency.

    Skips creating a thread pool when there is at most one item (or cap is 1).
    Each worker receives a fresh `contextvars.copy_context()` snapshot taken on
    the calling thread so `_REVIEW_DEADLINE`, `_SPARK_JOB`, and cancellation
    contextvars propagate into every worker.
    """
    if len(items) <= 1 or max_workers <= 1:
        return [fn(item) for item in items]
    workers = min(max_workers, len(items))
    contexts = [contextvars.copy_context() for _ in items]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda ctx, item: ctx.run(fn, item), contexts, items))


def _batch_evidence(
    findings: list[JudgeFindingRepr], evidence: ElderEvidence,
) -> ElderEvidence:
    """The smallest evidence packet that can prove this batch: the review's
    assembled evidence narrowed to the batch's files.

    Discovery may inspect an entire review cohort, but adjudication should not
    recreate a whole-PR prompt. Cross-file snippets stay available because
    they were selected upstream as bounded dependency evidence.
    """
    return evidence.scoped_to(finding["file"] for finding in findings)


def _is_cancelled(cancel_event: threading.Event | None) -> bool:
    return cancel_event is not None and cancel_event.is_set()


def _cancel_kwargs(cancel_event: threading.Event | None) -> dict[str, threading.Event]:
    return {"cancel_event": cancel_event} if cancel_event is not None else {}


def _judge_evidence_packet(
    findings: list[JudgeFindingRepr],
    evidence: ElderEvidence,
    installation_id: int,
    *,
    refute: bool = False,
    avoid_families: frozenset[str] = frozenset(),
    cancel_event: threading.Event | None = None,
) -> tuple[FindingJudgement, ...]:
    """Grade one evidence packet, trying backends in order until one returns
    a complete verdict set.

    Under `GRUG_REVIEW_BACKEND_PRIORITY=cloud` (operator decision
    2026-09-26: the Sparks overheat) the redacted cloud judges go first and
    the in-cluster Cave judge, capped at 4,096 output tokens, is the last
    resort. Under `cave` priority the Cave goes first, then the per-install
    SaaS pick, as before. A partial or empty answer, including one cut off
    at its output cap, is a failed attempt, never a verdict. `avoid_families`
    moves a backend of those model families behind the others, so a different
    lineage answers first when the pool has one (#1567)."""
    if _is_cancelled(cancel_event):
        return ()
    expected_indices = set(range(len(findings)))

    def attempt(config: BackendConfig | None, *, redact: bool, label: str):
        if _is_cancelled(cancel_event):
            return None
        try:
            verdicts = judge_findings(
                findings,
                evidence,
                installation_id=installation_id,
                config=config,
                redact=redact,
                refute=refute,
                **_cancel_kwargs(cancel_event),
            )
        except Exception as e:  # noqa: BLE001 - bounded fallback below
            log.error(
                "judge_backend_attempt_failed",
                extra={"kind": type(e).__name__, "judge": label,
                       "findings": len(findings), "refute": refute},
                exc_info=True,
            )
            return None
        if (
            len(verdicts) == len(findings)
            and {verdict.finding_index for verdict in verdicts} == expected_indices
        ):
            return verdicts
        log.warning(
            "judge_backend_incomplete_falling_back",
            extra={"judge": label, "findings": len(findings),
                   "verdicts": len(verdicts), "refute": refute},
        )
        return None

    # An `engine:private` review's judge never leaves the house (box 3 of
    # quadseven/infra#7557 — leak-guard-allow: the fleet tracker for this repo's work): the owned Cave arm only, no cloud judge list.
    # Private code, or code whose visibility is unknown, is judged the same way.
    private = private_code.private_or_unknown(getattr(evidence, "pr_context", None))
    cave_config: BackendConfig | None = _cave_judge_config()
    cloud_configs = (
        [] if private
        else sorted(
            cloud_judge_configs(),
            key=lambda config: model_family(config.model) in avoid_families,
        )
    )
    if cloud_configs:
        for config in cloud_configs:
            verdicts = attempt(config, redact=True, label=config.backend.value)
            if verdicts is not None:
                return verdicts
            if _is_cancelled(cancel_event):
                return ()
        if cave_config is not None:
            verdicts = attempt(cave_config, redact=False, label="cave")
            if verdicts is not None:
                return verdicts
        return ()

    if cave_config is not None:
        verdicts = attempt(cave_config, redact=False, label="cave")
        if verdicts is not None:
            return verdicts
    if private or _is_cancelled(cancel_event):
        # A marked PR's judge stays on the owned arm: never the per-install
        # SaaS pick that answers for everyone else. The empty verdict set is
        # the judge's usual failed-attempt shape; the caller walks on.
        return ()
    return judge_findings(
        findings,
        evidence,
        installation_id=installation_id,
        config=None,
        redact=True,
        refute=refute,
        **_cancel_kwargs(cancel_event),
    )


def _finding_to_repr(f: Finding) -> JudgeFindingRepr:
    """Persona Finding → primitive `JudgeFindingRepr` for the judge LLM
    call. `llm_client` is a lower layer and must not import the persona
    `Finding`; the TypedDict (defined down there) is the typed boundary,
    so a key typo here fails type-check rather than degrading to `?` in
    the judge prompt."""
    message = f.message
    if f.evidence_ref is not None:
        message += f"\nEvidence: {f.evidence_ref.path}:{f.evidence_ref.line}"
    return {
        "rule_name": f.rule_name,
        "category": f.category,
        "file": f.file,
        "line": f.line,
        "severity": f.severity,
        "message": message,
    }


def eval_tags(
    f: Finding, *, origin: Optional[FindingOrigin] = None,
) -> dict[str, str]:
    """DD evaluation tags — finding identity for the annotation-queue
    UI to group + filter. `line` is stringified so all tag values are
    str (DD infers facet type from the first value seen)."""
    tags = {
        "rule_name": f.rule_name,
        "file": f.file,
        "line": str(f.line),
        "severity": f.severity,
        # #683: the taxonomy category rides the finding identity so the
        # reaction-time ledger row can carry it (reactions reads it back).
        "category": f.category,
    }
    if origin is not None:
        tags["source_backend"] = origin.backend.value
        tags["source_model"] = origin.model
    return tags


def _eval_targets(
    finding: Finding,
    fallback_span_context: Optional[dict],
) -> tuple[tuple[dict, Optional[FindingOrigin]], ...]:
    """Return every exported producer span, or the legacy global span.

    The fallback keeps SAST findings and records created before ensemble
    provenance trainable. An ensemble finding with origins but no exported
    origin span stays unattributed; attaching it to the response-level first
    success would train the wrong backend.
    """
    origin_targets = tuple(
        (origin.review_span_context, origin)
        for origin in finding.origins
        if origin.review_span_context is not None
    )
    if origin_targets:
        return origin_targets
    if finding.origins:
        return ()
    if fallback_span_context is not None:
        return ((fallback_span_context, None),)
    return ()


def grade_findings(
    evaluation: CodeReviewEvaluation,
    evidence: ElderEvidence,
    installation_id: int,
    *,
    cancel_event: threading.Event | None = None,
) -> tuple[FindingJudgement, ...]:
    """Run the judge LLM over the evaluation's findings and return its
    verdicts (#467). Fail-OPEN: an empty finding set or an LLM/parse error
    returns no verdict for the affected findings, so the caller suppresses
    nothing. This
    is the ONLY function that makes the judge LLM call; both the
    publication gate (`partition_findings`) and the DD evals (`submit_evals`)
    consume its result. Large ensemble outputs are split into bounded batches;
    one failed batch does not discard verdicts for the others. `evidence` is
    the review's own assembled evidence, never re-collected here."""
    if not evaluation.findings:
        return ()
    finding_reprs = [_finding_to_repr(f) for f in evaluation.findings]
    verdicts: list[FindingJudgement] = []
    failed_batches = 0
    graded_reprs = finding_reprs[:JUDGE_MAX_FINDINGS]
    ungraded_due_to_cap = len(finding_reprs) - len(graded_reprs)
    if ungraded_due_to_cap:
        log.warning(
            "judge_total_cap_reached",
            extra={
                "findings": len(finding_reprs),
                "max": JUDGE_MAX_FINDINGS,
                "ungraded": ungraded_due_to_cap,
            },
        )
    batches = [
        (start, graded_reprs[start:start + JUDGE_BATCH_SIZE])
        for start in range(0, len(graded_reprs), JUDGE_BATCH_SIZE)
    ]

    def _grade_batch(
        item: tuple[int, list[JudgeFindingRepr]],
    ) -> tuple[tuple[FindingJudgement, ...], bool]:
        start, batch = item
        if _is_cancelled(cancel_event):
            return (), False
        try:
            batch_verdicts = _judge_evidence_packet(
                batch,
                _batch_evidence(batch, evidence),
                installation_id=installation_id,
                **_cancel_kwargs(cancel_event),
            )
        except Exception as e:  # noqa: BLE001 - fail-open per bounded batch
            log.error(
                "judge_grade_batch_failed",
                extra={
                    "kind": type(e).__name__,
                    "batch_start": start,
                    "batch_size": len(batch),
                },
                exc_info=True,
            )
            return (), True
        return tuple(
            replace(verdict, finding_index=verdict.finding_index + start)
            for verdict in batch_verdicts
        ), False

    outcomes = (
        [] if _is_cancelled(cancel_event)
        else _map_bounded(batches, _grade_batch, max_workers=_JUDGE_MAX_WORKERS)
    )
    for batch_verdicts, failed in outcomes:
        if failed:
            failed_batches += 1
        else:
            verdicts.extend(batch_verdicts)
    result = tuple(verdicts)
    log.info(
        "judge_completed",
        extra={
            "findings": len(evaluation.findings),
            "batches": (len(graded_reprs) + JUDGE_BATCH_SIZE - 1)
            // JUDGE_BATCH_SIZE,
            "failed_batches": failed_batches,
            "ungraded_due_to_cap": ungraded_due_to_cap,
            "verdicts": len(result),
            "real_bugs": sum(1 for v in result if v.is_real_bug),
        },
    )
    return result


def partition_findings(
    findings: tuple[Finding, ...],
    verdicts: tuple[FindingJudgement, ...],
    *,
    confidence_floor: float = _JUDGE_CONFIDENCE_FLOOR,
) -> tuple[tuple[Finding, ...], tuple[Finding, ...]]:
    """Split findings into (KEPT, SUPPRESSED) on the judge verdicts (#467).

    A finding is SUPPRESSED iff ALL hold: the judge graded it, called it
    not-real, with `confidence >= confidence_floor`, AND its severity is
    low/medium. High/critical findings always publish (#346). A finding with
    no verdict (judge outage, hallucinated index, over budget) is KEPT - fail-open.
    Pure - no IO."""
    # First verdict per index wins (a misbehaving judge emitting two verdicts
    # for one finding must not get a second vote).
    by_index: dict[int, FindingJudgement] = {}
    for v in verdicts:
        if 0 <= v.finding_index < len(findings) and v.finding_index not in by_index:
            by_index[v.finding_index] = v

    kept: list[Finding] = []
    suppressed: list[Finding] = []
    for i, f in enumerate(findings):
        v = by_index.get(i)
        if (
            v is not None
            and not v.is_real_bug
            and v.confidence >= confidence_floor
            and f.severity in _SUPPRESSIBLE_SEVERITIES
            and not should_demote_inline(f.message, f.severity)
        ):
            suppressed.append(f)
        else:
            kept.append(f)
    return tuple(kept), tuple(suppressed)


def submit_evals(
    findings: tuple[Finding, ...],
    verdicts: tuple[FindingJudgement, ...],
    *,
    review_span_context: Optional[dict],
) -> None:
    """Submit one DD LLM-Obs `is_real_bug` eval per finding origin (#190).

    Called for ALL findings - kept AND suppressed (#467) - so the
    precision-metric denominator and learning corpus keep every judged row.
    Legacy/global span attribution is the fallback. Best-effort: never raises.
    """
    if not findings:
        return
    skipped_no_span = 0
    # Dedupe on index (first verdict wins) - a double verdict for one
    # finding would otherwise submit two evals, skewing the dataset.
    seen_indices: set[int] = set()
    for v in verdicts:
        if not (0 <= v.finding_index < len(findings)):
            continue
        if v.finding_index in seen_indices:
            continue
        seen_indices.add(v.finding_index)
        f = findings[v.finding_index]
        targets = _eval_targets(f, review_span_context)
        if not targets:
            skipped_no_span += 1
            continue
        # An exposed-secret finding's judge reasoning is generated from the
        # full raw file content (#336) and can quote the credential; never
        # ship that free text to DD. The is_real_bug label + tags (the
        # ground-truth signal this dataset is for) are still recorded.
        reasoning = (
            "[redacted: exposed-secret]"
            if f.rule_name == EXPOSED_SECRET
            else v.reasoning
        )
        for span_context, origin in targets:
            try:
                submit_finding_evaluation(
                    is_real_bug=v.is_real_bug,
                    reasoning=reasoning,
                    review_span_context=span_context,
                    tags=eval_tags(f, origin=origin),
                )
            except Exception as e:  # noqa: BLE001 - best-effort per producer span
                log.error(
                    "judge_submit_failed",
                    extra={
                        "kind": type(e).__name__,
                        "source_backend": (
                            origin.backend.value if origin is not None else None
                        ),
                    },
                    exc_info=True,
                )
    if skipped_no_span:
        log.info(
            "judge_evals_skipped_no_review_span",
            extra={"findings": skipped_no_span},
        )


def run_judge(
    evaluation: CodeReviewEvaluation,
    evidence: ElderEvidence,
    installation_id: int,
    *,
    review_span_context: Optional[dict],
) -> None:
    """Grade the evaluation's findings and submit DD LLM Obs evals - the
    eval-only compose (`grade_findings` + `submit_evals`), NO publication
    filtering. No production code calls it; only the judge test suites do.
    The judge-gated publish path (dispatch, #467) calls `grade_findings`
    directly so it can filter between grading and submission, and sast
    calls `judge_findings`. Each of those callers passes an `ElderEvidence`
    from `assemble_evidence`, and dispatch reuses the one it built for the
    reviewer (#1189).
    Best-effort - never raises."""
    if not any(
        _eval_targets(finding, review_span_context)
        for finding in evaluation.findings
    ):
        if evaluation.findings:
            log.info(
                "judge_skipped_no_review_span",
                extra={"findings": len(evaluation.findings)},
            )
        return
    verdicts = grade_findings(evaluation, evidence, installation_id)
    submit_evals(
        evaluation.findings, verdicts, review_span_context=review_span_context,
    )


# --- Refute gate (#714, epic #707) ------------------------------------

# Kill bar for the refute gate: deliberately far above the suppression
# floor - an evidence-backed confident refutation is a different epistemic
# standard from a plausibility grade, and it is allowed to kill
# HIGH/CRITICAL findings (narrowing the #467-era always-publish rule for
# exactly this gate).
_REFUTE_CONFIDENCE_FLOOR = 0.9
# Wall-clock cap on one arm's verifier calls. Past it the remaining findings
# stay unverified, so the job timeout cannot cut the review short.
_VERIFIER_BUDGET_SECONDS = 120.0


@dataclass(frozen=True)
class RefuteOutcome:
    """The refute gate's answer (#714, #1400). `verdicts` index into the
    findings the gate was asked about. `unavailable` holds the indices whose
    batch got no answer from any backend (every backend errored, timed out,
    or answered unparseably). A finding a backend answered for but whose
    index is missing from the answer is NOT unavailable."""

    verdicts: tuple[FindingJudgement, ...]
    unavailable: frozenset[int]


def refute_with_outcome(
    findings: tuple[Finding, ...],
    evidence: ElderEvidence,
    installation_id: int,
    *,
    cancel_event: threading.Event | None = None,
) -> RefuteOutcome:
    """Adversarial evidence-check (#714) for the HIGH/CRITICAL findings
    that survived the deterministic verification pass. One refute-framed
    judge call per batch of `JUDGE_BATCH_SIZE` (the burden inverts: the
    adjudicator must ground the claim in quoted code or refute it); the
    semantic-misreading class - two same-day production instances (grug PR
    #710, a private repo) - passed the plausibility judge because nothing
    forced a line-level check of the claim itself. Every finding is refuted:
    there is no cap, so a finding never lacks a verdict just for being
    late in the list. Fail-open per batch: a batch no backend answered is
    recorded in `unavailable` and grades nothing. Callers pass ONLY the
    high/critical subset (cost bound: typically 0-2 findings)."""
    if not findings:
        return RefuteOutcome((), frozenset())
    if _is_cancelled(cancel_event):
        return RefuteOutcome((), frozenset(range(len(findings))))
    batches = [
        (start, findings[start:start + JUDGE_BATCH_SIZE])
        for start in range(0, len(findings), JUDGE_BATCH_SIZE)
    ]

    def _refute_batch(
        item: tuple[int, tuple[Finding, ...]],
    ) -> tuple[tuple[FindingJudgement, ...], tuple[int, ...]]:
        start, batch = item
        if _is_cancelled(cancel_event):
            return (), tuple(range(start, start + len(batch)))
        reprs = [_finding_to_repr(f) for f in batch]
        try:
            answered = _judge_evidence_packet(
                reprs,
                _batch_evidence(reprs, evidence),
                installation_id=installation_id,
                refute=True,
                **_cancel_kwargs(cancel_event),
            )
        except Exception as e:  # noqa: BLE001 - fail-open, mirror grade_findings
            log.error(
                "refute_gate_failed",
                extra={"kind": type(e).__name__, "count": len(reprs)},
                exc_info=True,
            )
            answered = ()
        if not answered:
            log.warning(
                "refute_gate_unavailable",
                extra={"batch_start": start, "count": len(reprs)},
            )
            return (), tuple(range(start, start + len(reprs)))
        return tuple(
            replace(v, finding_index=v.finding_index + start)
            for v in answered
            if 0 <= v.finding_index < len(reprs)
        ), ()

    outcomes = _map_bounded(batches, _refute_batch, max_workers=_JUDGE_MAX_WORKERS)
    verdicts: list[FindingJudgement] = []
    unavailable: list[int] = []
    for batch_verdicts, batch_unavailable in outcomes:
        verdicts.extend(batch_verdicts)
        unavailable.extend(batch_unavailable)
    return RefuteOutcome(tuple(verdicts), frozenset(unavailable))


def falsification_verifier_enabled() -> bool:
    """`GRUG_FALSIFICATION_VERIFIER`, off unless set. When on, each blocking
    finding gets its own fresh-context call in place of the batched gate."""
    return switch_on("GRUG_FALSIFICATION_VERIFIER")


def _verifier_evidence(finding: Finding, evidence: ElderEvidence) -> ElderEvidence:
    """The candidate's file diff and code, with no author text and no scope
    line. A requirement finding keeps the linked criteria: without them it
    looks unsupported and is wrongly refuted (#904)."""
    fresh = quarantined_evidence(evidence, (finding.file,))
    context = cast(dict, dict(fresh.pr_context or {}))
    context.pop("review_scope", None)
    context["fresh_verifier"] = True
    criteria = (evidence.pr_context or {}).get("linked_issue_context")
    if finding.rule_name == INTENT_MISMATCH and criteria:
        context["linked_issue_context"] = criteria
    return replace(fresh, pr_context=cast(PrContext, context))


def _reviewer_families(finding: Finding) -> frozenset[str]:
    """Known families only: an unknown model names no lineage to avoid."""
    families = (model_family(origin.model) for origin in finding.origins)
    return frozenset(family for family in families if family)


@dataclass(frozen=True)
class VerifierCost:
    """What one verifier run spent, so its precision gain can be priced.
    Tokens are estimated at four characters each, retries excluded."""

    model_calls: int
    estimated_prompt_tokens: int


def keep_unguarded_race_refutation(
    rule_name: str, verdict: FindingJudgement,
) -> FindingJudgement:
    """A race finding is refuted only by code that shows its guard (grug#2150).

    "No test shows the race" is not a counter-argument. Such a refutation
    drops to zero confidence, so the refute floor keeps the finding."""
    if rule_name != STATE_RACE_RULE or verdict.is_real_bug:
        return verdict
    if refutation_names_guard(verdict.reasoning):
        return verdict
    return replace(verdict, confidence=0.0)


def _falsify_one(
    item: tuple[int, Finding],
    *,
    evidence: ElderEvidence,
    installation_id: int,
    effective_deadline: float,
    cancel_event: threading.Event | None,
) -> tuple[FindingJudgement | None, int | None, int, int]:
    index, finding = item
    if time.monotonic() >= effective_deadline or _is_cancelled(cancel_event):
        return None, index, 0, 0
    packet = _verifier_evidence(finding, evidence)
    item_chars = len(packet.judge_view().text)
    try:
        answered = _judge_evidence_packet(
            [_finding_to_repr(finding)], packet,
            installation_id=installation_id, refute=True,
            avoid_families=_reviewer_families(finding),
            **_cancel_kwargs(cancel_event),
        )
    except Exception as e:  # noqa: BLE001 - fail-open, mirror the gate
        log.error(
            "falsification_verifier_failed",
            extra={"kind": type(e).__name__, "rule": finding.rule_name},
            exc_info=True,
        )
        answered = ()
    if not answered or answered[0].finding_index != 0:
        return None, index, 1, item_chars
    verdict = replace(answered[0], finding_index=index)
    verdict = keep_unguarded_race_refutation(finding.rule_name, verdict)
    if not verdict.is_real_bug and not verdict.reasoning.strip():
        # A refutation must name its counter-argument.
        verdict = replace(verdict, confidence=0.0)
    return verdict, None, 1, item_chars


def falsify_with_outcome(
    findings: tuple[Finding, ...],
    evidence: ElderEvidence,
    installation_id: int,
    *,
    cancel_event: threading.Event | None = None,
) -> tuple[RefuteOutcome, VerifierCost]:
    """The falsification verifier (#1567): one fresh-context call per
    blocking finding, in the same outcome shape as the batched gate, so the
    kill floor and outage softening stay the same. Fail-open per finding."""
    if not findings:
        return RefuteOutcome((), frozenset()), VerifierCost(0, 0)
    verifier_deadline = time.monotonic() + _VERIFIER_BUDGET_SECONDS
    with _review_deadline(verifier_deadline):
        clamped = _REVIEW_DEADLINE.get()
        effective_deadline = verifier_deadline if clamped is None else clamped
        if time.monotonic() >= effective_deadline or _is_cancelled(cancel_event):
            return (
                RefuteOutcome((), frozenset(range(len(findings)))),
                VerifierCost(0, 0),
            )
        outcomes = _map_bounded(
            list(enumerate(findings)),
            lambda item: _falsify_one(
                item,
                evidence=evidence,
                installation_id=installation_id,
                effective_deadline=effective_deadline,
                cancel_event=cancel_event,
            ),
            max_workers=_falsifier_max_workers(),
        )
    verdicts: list[FindingJudgement] = []
    unavailable: list[int] = []
    calls = chars = 0
    for verdict, missing_index, item_calls, item_chars in outcomes:
        calls += item_calls
        chars += item_chars
        if verdict is not None:
            verdicts.append(verdict)
        if missing_index is not None:
            unavailable.append(missing_index)
    outcome = RefuteOutcome(tuple(verdicts), frozenset(unavailable))
    return outcome, VerifierCost(calls, chars // 4)


def verifier_rows(
    findings: tuple[Finding, ...],
    outcome: RefuteOutcome,
    refuted: tuple[Finding, ...],
    *,
    repo: str,
    pull_number: int,
    head_sha: str,
    arm: str,
) -> list[dict]:
    """One ledger row per finding, so precision can be measured per tier.
    `reviewer` keeps these out of the reaction-labeled rows, and these
    verdicts count as neither accepted nor false-positive."""
    by_index = {v.finding_index: v for v in outcome.verdicts}
    killed = {id(f) for f in refuted}
    rows: list[dict] = []
    for index, finding in enumerate(findings):
        verdict = by_index.get(index)
        if verdict is None:
            label = "unavailable"
        elif id(finding) in killed:
            label = "refuted"
        else:
            label = "confirmed" if verdict.is_real_bug else "doubted"
        rows.append({
            "repo": repo,
            "pr": pull_number,
            "reviewer": VERIFIER_REVIEWER,
            "severity": finding.severity,
            "class": finding.rule_name,
            "category": finding.category,
            "finding": redact_secrets(finding.message),
            "verdict": label,
            "evidence": f"elder-verifier:{head_sha}:{finding.file}:{finding.line}",
            "refutation": redact_secrets(verdict.reasoning) if verdict else "",
            "confidence": verdict.confidence if verdict else None,
            "is_real_bug": verdict.is_real_bug if verdict else None,
            "arm": arm,
            "ts": "",
            "commit": head_sha or None,
            "head_sha": head_sha or None,
        })
    return rows


def refute_findings(
    findings: tuple[Finding, ...],
    evidence: ElderEvidence,
    installation_id: int,
) -> tuple[FindingJudgement, ...]:
    """The refute gate's verdicts alone; see `refute_with_outcome`."""
    if not findings:
        return ()
    return refute_with_outcome(findings, evidence, installation_id).verdicts


def partition_refuted(
    findings: tuple[Finding, ...],
    verdicts: tuple[FindingJudgement, ...],
    *,
    confidence_floor: float = _REFUTE_CONFIDENCE_FLOOR,
) -> tuple[tuple[Finding, ...], tuple[Finding, ...]]:
    """Split (KEPT, REFUTED) on the refute-gate verdicts. A finding is
    REFUTED iff the gate graded it not-real with confidence >= the refute
    floor. No verdict (outage, index miss, over budget) = KEPT - the gate
    only ever kills on decisive quoted-evidence refutation. Pure - no IO."""
    by_index: dict[int, FindingJudgement] = {}
    for v in verdicts:
        if 0 <= v.finding_index < len(findings) and v.finding_index not in by_index:
            by_index[v.finding_index] = v
    kept: list[Finding] = []
    refuted: list[Finding] = []
    for i, f in enumerate(findings):
        v = by_index.get(i)
        if v is not None and not v.is_real_bug and v.confidence >= confidence_floor:
            refuted.append(f)
        else:
            kept.append(f)
    return tuple(kept), tuple(refuted)


# Severity an unrefuted HIGH drops to when the plain judge called it not real
# (#1400): medium still posts inline but never blocks a merge.
_ADVISORY_SEVERITY: Severity = "medium"

_ADVISORY_NOTE = (
    " [Downgraded to advisory: the refute gate was unavailable and the plain "
    "judge rated this not real (confidence {confidence:.2f}). Not blocking; "
    "confirm by hand.]"
)


def _finding_identity(f: Finding) -> tuple[str, int, str, str]:
    return (f.file, f.line, f.rule_name, f.message)


def advisory_when_unrefuted(
    findings: tuple[Finding, ...],
    unavailable: frozenset[int],
    *,
    plain_findings: tuple[Finding, ...],
    plain_verdicts: tuple[FindingJudgement, ...],
    confidence_floor: float = _REFUTE_CONFIDENCE_FLOOR,
) -> tuple[tuple[Finding, ...], tuple[tuple[Finding, FindingJudgement], ...]]:
    """Soften the refute gate's fail-open (#1400). Returns (findings,
    downgraded) where `downgraded` pairs each original finding with the
    plain verdict that softened it.

    `findings` is the list the refute gate was asked about, and
    `unavailable` the indices no refute backend answered for (see
    `RefuteOutcome`). Only a HIGH finding in `unavailable` whose plain judge
    verdict (`plain_verdicts`, indexed into `plain_findings`) is not-real at
    `confidence_floor` or above becomes an advisory medium carrying a
    marker note. It still publishes: nothing is hidden. A critical always
    keeps blocking, and so does any finding the refute gate answered for.
    Pure - no IO."""
    plain: dict[tuple[str, int, str, str], FindingJudgement] = {}
    for v in plain_verdicts:
        if 0 <= v.finding_index < len(plain_findings):
            plain.setdefault(_finding_identity(plain_findings[v.finding_index]), v)
    out: list[Finding] = []
    downgraded: list[tuple[Finding, FindingJudgement]] = []
    for i, f in enumerate(findings):
        v = plain.get(_finding_identity(f)) if i in unavailable else None
        if (
            v is None
            or v.is_real_bug
            or v.confidence < confidence_floor
            or f.severity != "high"
        ):
            out.append(f)
            continue
        note = _ADVISORY_NOTE.format(confidence=v.confidence)
        out.append(replace(f, severity=_ADVISORY_SEVERITY, message=f.message + note))
        downgraded.append((f, v))
    return tuple(out), tuple(downgraded)
