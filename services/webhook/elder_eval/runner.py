"""Live replay runner for the Elder eval (#361 slice 2, #537).

Fetches each corpus case's REAL PR diff from GitHub and drives it through
Elder's actual review path - `_build_messages` (Elder's exact prompt,
production variant) and `_parse_review` (Elder's exact parser) - via the
SAST benchmark's backend transport, so the catch/noise numbers are Elder's
real behavior, never a reimplementation's.

This module makes network calls at runtime - `fetch_pr_diff` and live
`run_case` never run in the per-PR CI suite. Its pure pieces
(`classes_for_findings`, `diff_to_hunks`, `run_eval`/`run_production_eval`/
`diff_for_case` with injected fetch + anchor-resolution callables) ARE
unit-tested there. Live runs happen only from the on-demand
`benchmark.elder-eval.yml` job or a manual `python -m elder_eval`.

`diff_for_case` (#545) resolves each case's pre-fix snapshot when the
corpus row(s) carry a usable anchor (`EvalCase.anchored`) - see
`corpus.py` and `resolve_anchor_sha`/`fetch_anchored_diff` below. It is
the follow-up to the KNOWN METHODOLOGY BIAS in specs/DESIGN.md: without
it, every case replays the PR's FINAL merged diff, so a `fixed` ledger
row whose bug was fixed inside that same PR is graded against code where
the bug no longer exists.

`run_case` (#859 follow-up) STAGES an oversized diff into multiple bounded
cohort calls via the real `plan_review` packer, the same one dispatch.py
and `review_diff` pack against - instead of the pre-#859 behavior of
sending the whole diff as one monolithic backend call. A small diff still
gets exactly one call (`plan_review` returns a single cohort and this is
byte-identical to the old path), so only genuinely oversized cases change
methodology. Deliberately UNBOUNDED cohort count (`max_cohorts=None`,
unlike live production's webhook-latency-bound cap): a batch baseline
needs COMPLETENESS, not the per-request latency guarantee that cap
exists for, so nothing here reports "too big to review in full". A hunk
too large for even one cohort on its own still cannot be reviewed (the
planner refuses to truncate it - see `split_oversized_hunks`'s
docstring), and a staged case is scored ALL-OR-NOTHING: any cohort
failure errors the WHOLE case, mirroring `run_production_case`'s refusal
to score incomplete `review_diff` coverage - a partial replay's misses
would be amputation, not Elder. `CaseReplay.staged` rides into the report
and baseline (`staged_cases`) so a reader can see exactly which cases
were reviewed via multiple calls instead of one - the comparability
caveat non-negotiable in #859: those cases' numbers describe a different
methodology than an unstaged replay, not a like-for-like rerun.
"""

from __future__ import annotations

import logging
from typing import Callable, Iterable, Sequence

import httpx

from code_review_prompt import RULES

# Elder's exact prompt + parser - deliberate private imports, same
# rationale + caveat as the SAST runner: if their signatures change, this
# runner must follow (measuring the shipped prompt is the whole point).
#
# `_review_cohort_paths` is the same kind of deliberate private import: it
# is the live GRUG_REVIEW_COHORT_FILES-tunable cap the real cohort planner
# packs against (see `review_cohort_char_budget`'s own docstring on why
# the public/private split exists - "so the two layers cannot drift apart
# on a config change"). Bench mode's staging (below) reuses it for the
# same reason: measuring Elder's real behavior means packing against the
# same numbers Elder's planner packs against, not a second guess at them.
from llm_client import (
    Finding,
    FindingJudgement,
    Hunk,
    LlmReviewResponse,
    _build_messages,
    _parse_review,
    _review_cohort_paths,
    review_cohort_char_budget,
    review_diff,
)
from personas.code_reviewer.diff_parser import fit_hunks_to_cohorts, parse_diff
from personas.code_reviewer.finding_funnel import publish_funnel
from personas.code_reviewer.judge import (
    falsification_verifier_enabled,
    falsify_with_outcome,
    grade_findings,
    partition_refuted,
    refute_findings,
)
from personas.code_reviewer.persona import (
    Finding as PublishedFinding,
    evaluate_diff,
    with_findings,
)
from personas.code_reviewer.verify import verify_findings
from review_evidence import ElderEvidence, assemble_evidence
from review_pipeline import ReviewPlan, plan_review, render_review_map
from sast_benchmark.backends import BenchBackend
from sast_benchmark.runner import _post

from .corpus import EvalCase, normalize_class
from .scoring import CaseReplay

log = logging.getLogger("grug.elder_eval")

# Measure the SHIPPED prompt (see sast_benchmark.runner._BENCH_PROMPT_VARIANT).
_PROMPT_VARIANT = "v2"
_GITHUB_API = "https://api.github.com"
_DIFF_TIMEOUT_SECONDS = 30.0
# Bound the replay context like the live review path bounds its own input.
_MAX_DIFF_BYTES = 200_000

# Finding.rule -> normalized bug class, from Elder's own RULES table.
_RULE_TO_CLASS: dict[str, str] = {
    r.name: normalize_class(r.bug_class) for r in RULES
}
# A duplicate rule name would silently keep the last entry - fail at import.
if len(_RULE_TO_CLASS) != len(RULES):
    raise ValueError("duplicate ReviewRule.name in RULES")


def classes_for_findings(
    findings: Iterable[Finding | PublishedFinding],
) -> dict[str, int]:
    """ELDER-normalized class -> finding count. A rule outside the RULES
    table (the model improvised a name) falls back to its own normalized
    name - it can never match an expected cell, so it only widens the
    noise denominator honestly."""
    out: dict[str, int] = {}
    for f in findings:
        rule = f.rule if isinstance(f, Finding) else f.rule_name
        cls = _RULE_TO_CLASS.get(rule, normalize_class(rule))
        out[cls] = out.get(cls, 0) + 1
    return out


def production_refute(
    findings: tuple[PublishedFinding, ...],
    evidence: ElderEvidence,
    installation_id: int,
) -> tuple[FindingJudgement, ...]:
    """The refute verdicts production would use: the falsification verifier
    (#1567) when its switch is on, the batched refute gate otherwise."""
    if not findings:
        return ()
    if falsification_verifier_enabled():
        return falsify_with_outcome(findings, evidence, installation_id)[0].verdicts
    return refute_findings(findings, evidence, installation_id)


def _published_findings(
    response: LlmReviewResponse,
    hunks,
    evidence: ElderEvidence,
    *,
    grade: Callable[..., tuple[FindingJudgement, ...]] = grade_findings,
    refute: Callable[..., tuple[FindingJudgement, ...]] = production_refute,
) -> tuple[PublishedFinding, ...]:
    """Replay publication through the same finding funnel dispatch uses
    (#1586), against the evidence's own file contents.

    The judge and refute gates receive the exact evidence the replay's
    review read. Bound-name downgrades and outage softening change severity
    only, so the replay leaves them out.
    """
    contents = dict(evidence.file_contents or {})

    def verify(evaluation):
        verified, _ = verify_findings(
            evaluation.findings, contents, hunks=tuple(hunks),
        )
        return with_findings(evaluation, verified)

    def falsify(findings, _plain, _verdicts):
        high = tuple(f for f in findings if f.severity in ("high", "critical"))
        if not high:
            return findings
        _, refuted = partition_refuted(high, refute(high, evidence, 0))
        refuted_ids = {id(finding) for finding in refuted}
        return tuple(f for f in findings if id(f) not in refuted_ids)

    return publish_funnel(
        evaluate_diff(tuple(hunks), response, cross_file_contents=evidence.cross_file_contents),
        contents,
        evidence.pr_context or {},
        grade=lambda evaluation: grade(evaluation, evidence, 0),
        verify=verify,
        falsify=falsify,
    ).evaluation.findings


def diff_to_hunks(diff_text: str) -> list[Hunk]:
    """Unified diff -> Elder's Hunk units, via the production diff parser.

    Hunks bigger than one cohort go through the SAME preparation step live
    Elder runs (`fit_hunks_to_cohorts`, #1747): split into line-anchored
    pieces within the bounds, otherwise kept whole so `run_case` refuses the
    case instead of scoring a partial read."""
    fitted, _split, _oversized = fit_hunks_to_cohorts(
        parse_diff(diff_text), review_cohort_char_budget(), drop_oversized=False,
    )
    return [Hunk(path=h.file_path, body=h.body) for h in fitted]


def bounded_hunks(
    diff_text: str, budget: int = _MAX_DIFF_BYTES
) -> tuple[list[Hunk], bool]:
    """Bound the replay context at WHOLE-HUNK boundaries. A flat character
    slice corrupts the final hunk (Elder reviews garbage) and, worse,
    silently amputates expected findings - the two heaviest corpus PRs
    exceed the budget TODAY, so truncation is steady-state, not an edge.
    Returns (kept_hunks, truncated); the caller must surface `truncated`
    all the way into the report, never just a log line. A single hunk
    larger than the whole budget is kept alone (an empty replay would be
    a worse lie than an oversized prompt)."""
    hunks = diff_to_hunks(diff_text)
    kept: list[Hunk] = []
    used = 0
    for h in hunks:
        if kept and used + len(h.body) > budget:
            return kept, True
        kept.append(h)
        used += len(h.body)
    return kept, False


def fetch_pr_diff(repo: str, pr: int, token: str = "") -> str:
    """One PR's current unified diff from the GitHub API. Public repos work
    tokenless; `token` lifts the rate limit."""
    headers = {"Accept": "application/vnd.github.v3.diff"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = httpx.get(
        f"{_GITHUB_API}/repos/{repo}/pulls/{pr}",
        headers=headers,
        timeout=_DIFF_TIMEOUT_SECONDS,
        follow_redirects=True,
    )
    resp.raise_for_status()
    return resp.text


def _github_headers(token: str, accept: str) -> dict[str, str]:
    headers = {"Accept": accept}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_pr_base_sha(repo: str, pr: int, token: str = "") -> str:
    """The PR's base-branch SHA (#545) - the immutable start point for an
    anchored compare. A separate JSON call from `fetch_pr_diff`: that one
    requests the diff media type and returns text, this needs the `base`
    object out of the default JSON representation."""
    resp = httpx.get(
        f"{_GITHUB_API}/repos/{repo}/pulls/{pr}",
        headers=_github_headers(token, "application/vnd.github+json"),
        timeout=_DIFF_TIMEOUT_SECONDS,
        follow_redirects=True,
    )
    resp.raise_for_status()
    return resp.json()["base"]["sha"]


def fetch_commit_parent_sha(repo: str, commit_sha: str, token: str = "") -> str | None:
    """The first parent of `commit_sha` (#545), or None if it has none (a
    root commit - degenerate, cannot derive a pre-fix state from it). Used
    to turn a historical ledger row's `commit` (the FIX commit, per
    `EvalCase.anchor_fix_commit`) into the pre-fix snapshot: the state just
    before the fix landed still carries the bug."""
    resp = httpx.get(
        f"{_GITHUB_API}/repos/{repo}/commits/{commit_sha}",
        headers=_github_headers(token, "application/vnd.github+json"),
        timeout=_DIFF_TIMEOUT_SECONDS,
        follow_redirects=True,
    )
    resp.raise_for_status()
    parents = resp.json().get("parents") or []
    return parents[0]["sha"] if parents else None


def resolve_anchor_sha(
    case: EvalCase,
    token: str = "",
    *,
    fetch_parent: Callable[[str, str, str], str | None] = fetch_commit_parent_sha,
) -> str | None:
    """The SHA to diff the PR's base against for case (#545), or None when
    the case carries no usable anchor (final-diff replay, unanchored)."""
    if case.anchor_head_sha:
        return case.anchor_head_sha
    if case.anchor_fix_commit:
        return fetch_parent(case.repo, case.anchor_fix_commit, token)
    return None


def fetch_anchored_diff(
    repo: str,
    pr: int,
    anchor_sha: str,
    token: str = "",
    *,
    fetch_base: Callable[[str, int, str], str] = fetch_pr_base_sha,
) -> str:
    """The unified diff from the PR's base to `anchor_sha` (#545) - the
    pre-fix snapshot the finding was actually recorded against, immutable
    (a real commit SHA, unlike the PR's mutable current head)."""
    base_sha = fetch_base(repo, pr, token)
    resp = httpx.get(
        f"{_GITHUB_API}/repos/{repo}/compare/{base_sha}...{anchor_sha}",
        headers=_github_headers(token, "application/vnd.github.v3.diff"),
        timeout=_DIFF_TIMEOUT_SECONDS,
        follow_redirects=True,
    )
    resp.raise_for_status()
    return resp.text


def diff_for_case(
    case: EvalCase,
    token: str = "",
    *,
    fetch_final: Callable[[str, int, str], str] = fetch_pr_diff,
    resolve_anchor: Callable[..., str | None] = resolve_anchor_sha,
    fetch_anchored: Callable[..., str] = fetch_anchored_diff,
) -> tuple[str, bool]:
    """The diff to replay `case` against, plus whether it is anchored to the
    pre-fix snapshot (#545).

    An anchored case tries `base...anchor_sha` first - the state the
    finding was actually recorded against, still carrying the bug. Anything
    that keeps that from resolving (no usable anchor on the case, the
    fix-commit's parent lookup fails, the compare call fails) falls back to
    `fetch_final` (the PR's current merged diff) and reports unanchored -
    resolution trouble must never turn a replayable case into an errored
    one, it only widens the KNOWN METHODOLOGY BIAS slice honestly."""
    if case.fixture is not None:
        return case.fixture.diff, False
    if case.anchored:
        try:
            anchor_sha = resolve_anchor(case, token)
            if anchor_sha:
                return fetch_anchored(case.repo, case.pr, anchor_sha, token), True
        except Exception as e:  # noqa: BLE001 - fall back, never abort the case
            log.warning(
                "eval_case_anchor_resolution_failed case=%s kind=%s",
                case.case_id, type(e).__name__,
            )
    return fetch_final(case.repo, case.pr, token), False


def _bench_plan(hunks: list[Hunk]) -> ReviewPlan:
    """Pack `hunks` into bounded cohorts via the REAL planner Elder's own
    `review_diff` packs against - same char/path budgets
    (`review_cohort_char_budget`/`_review_cohort_paths`), so a bench replay
    stages a diff exactly where production would.

    `max_cohorts=None` (unbounded) is the one deliberate divergence from
    the live webhook path, which caps cohort count to protect a single
    request's wall-clock budget. A batch baseline recording is not on that
    clock - what it needs is COMPLETENESS, and `--record` already refuses
    a baseline built from any incomplete case (see `run_case` below), so
    there is no honest number to be had from truncating the plan instead
    of the diff. If a future corpus case needs so many cohorts that this
    becomes a real wall-clock problem, that will show up as `errored` (a
    cohort call timing out) rather than as a silently truncated plan."""
    return plan_review(
        hunks,
        max_cohort_chars=review_cohort_char_budget(),
        max_cohort_paths=_review_cohort_paths(),
        max_cohorts=None,
    )


def _findings_bound(backend: BenchBackend) -> int | None:
    """The `maxItems` the backend's response schema puts on the findings
    array (grug#989: the Cave's), or None when it sets none. A cohort that
    returns this many findings was stopped by the bound, not finished."""
    response_format = backend.extra_body.get("response_format")
    if not isinstance(response_format, dict):
        return None
    schema = (response_format.get("json_schema") or {}).get("schema") or {}
    bound = (
        (schema.get("properties") or {}).get("findings", {}).get("maxItems")
    )
    return bound if isinstance(bound, int) and bound > 0 else None


def run_case(
    backend: BenchBackend,
    case: EvalCase,
    diff_text: str,
    *,
    team_practices: str = "",
    few_shot: str = "",
    anchored: bool = False,
) -> CaseReplay:
    """Replay ONE case. Any failure (empty/unparseable diff, transport,
    parse) returns errored=True + logs - it must never abort the sweep, and
    a non-run must never read as "Elder found nothing" (honest-zero rule).
    `anchored` (#545) just rides straight into the CaseReplay - the caller
    (`run_eval`, via `diff_for_case`) already decided whether `diff_text`
    is the pre-fix snapshot or the PR's final merged diff.

    A diff too big for one bounded cohort is STAGED (#859 follow-up) into
    several `_post` calls via `_bench_plan`, instead of the pre-existing
    behavior of sending the whole thing as one monolithic call - the
    latter is what made a 56-file/5236-line corpus case (grug#494)
    unrecordable even at a 900s per-request ceiling: not slow because the
    model is slow, but because nothing this large should ever have been
    one request. A diff that already fits in one cohort takes the exact
    same single-call path as before (`plan_review` returns one cohort
    covering every hunk in its original order), so this changes nothing
    for the rest of the corpus. `CaseReplay.staged` reports which cases
    took the multi-call path, so the baseline says so rather than the
    change being invisible.

    A hunk too large for even a lone cohort cannot be reviewed at all (see
    `ReviewCohort.oversized` / `plan_review`'s docstring: the planner
    refuses to truncate it, unlike the cross-hunk budget above, because
    truncation corrupts line anchors) - staging never fabricates a partial
    answer for it, and neither does an ordinary parse failure on any one
    cohort: the WHOLE case errors, mirroring `run_production_case`'s
    refusal to score incomplete `review_diff` coverage. A partial staged
    replay's misses would be amputation, not Elder, exactly like a partial
    production cohort run - never a case ELDER SCORED WORSE ON, only ever
    a case that did not finish running."""
    try:
        hunks, truncated = bounded_hunks(diff_text)
        if truncated:
            # Truncation changes what is measured - findings in the dropped
            # hunks become misses. It rides the CaseReplay into the report
            # and baseline, not just this log line.
            log.warning(
                "eval_diff_truncated case=%s original=%d budget=%d",
                case.case_id, len(diff_text), _MAX_DIFF_BYTES,
            )
        if not hunks:
            log.warning("eval_case_empty_diff case=%s", case.case_id)
            return CaseReplay(case_id=case.case_id, emitted={}, errored=True)

        plan = _bench_plan(hunks)
        oversized = next(
            (c for c in plan.concerns if c.kind == "oversized-hunk"), None
        )
        if oversized is not None:
            log.warning(
                "eval_case_hunks_oversized case=%s count=%d paths=%s",
                case.case_id, len(oversized.paths), ",".join(oversized.paths[:10]),
            )
            return CaseReplay(case_id=case.case_id, emitted={}, errored=True)

        review_map = render_review_map(plan) if plan.staged else ""
        findings: list[Finding] = []
        served_models: set[str] = set()
        output_truncated = False
        findings_bound = _findings_bound(backend)
        for cohort in plan.cohorts:
            cohort_hunks = [hunks[index] for index in cohort.hunk_indexes]
            messages = _build_messages(
                assemble_evidence(cohort_hunks, cross_file_contents=case.cross_file_contents),
                _PROMPT_VARIANT,
                team_practices=team_practices,
                few_shot_examples=few_shot,
                review_map=review_map,
            )
            resp = _post(backend, messages)
            served_models.update(_served_model(resp))
            parsed = _parse_review(resp)
            if parsed.error and not parsed.findings:
                # ALL-OR-NOTHING (see docstring): one bad cohort must not
                # silently shrink a staged case's findings into a fake
                # complete-looking replay.
                log.warning(
                    "eval_case_parse_failed case=%s err=%s",
                    case.case_id, parsed.error,
                )
                return CaseReplay(case_id=case.case_id, emitted={}, errored=True)
            if parsed.truncated_findings:
                # grug#1231: the answer hit the output cap mid-list. Its
                # complete findings are the model's real answer, so the case
                # scores, and `output_truncated` names it in the report: the
                # model meant to write more, so a miss here may be the cap.
                log.warning(
                    "eval_case_output_truncated case=%s kept=%d",
                    case.case_id, len(parsed.findings),
                )
                output_truncated = True
            elif findings_bound is not None and len(parsed.findings) >= findings_bound:
                # grug#989: the schema's maxItems closed the list as valid
                # JSON, so nothing above fired, but the model was still
                # listing findings. Same caveat as a cut-off answer: it
                # scores on the findings it wrote, and the report names it.
                log.warning(
                    "eval_case_findings_bound_hit case=%s kept=%d bound=%d",
                    case.case_id, len(parsed.findings), findings_bound,
                )
                output_truncated = True
            findings.extend(parsed.findings)
    except Exception as e:  # noqa: BLE001 - one case must not abort the sweep
        # grug#881: a run that logged only `kind=TypeError` (no message, no
        # offending field) cost 90 minutes of CI to diagnose by inference.
        # `str(e)` is bounded (some exceptions embed large payloads) and
        # kept on the SAME line as `kind` so a log search on either still
        # finds the real cause, not just the exception class.
        log.warning(
            "eval_case_errored case=%s kind=%s err=%s",
            case.case_id, type(e).__name__, str(e)[:300],
        )
        return CaseReplay(case_id=case.case_id, emitted={}, errored=True)
    return CaseReplay(
        case_id=case.case_id,
        emitted=classes_for_findings(findings),
        errored=False,
        truncated=truncated,
        anchored=anchored,
        staged=plan.staged,
        output_truncated=output_truncated,
        served_models=tuple(sorted(served_models)),
    )


def _served_model(resp: httpx.Response) -> tuple[str, ...]:
    """The model id this chat-completions response says answered it, as a
    0- or 1-tuple (grug#843). The spark gateway rewrites `spark:warm-any`
    to the tag it chose, so this is the model that was measured. A body
    that is not JSON, or names no model, yields () - the parse step below
    decides whether the case errors, not this lookup."""
    try:
        body = resp.json()
    except (AttributeError, TypeError, ValueError):
        # Not a JSON response object at all: leave the error to
        # `_parse_review`, whose message names the real fault.
        return ()
    model = body.get("model") if isinstance(body, dict) else None
    return (model,) if isinstance(model, str) and model else ()


def _response_backends(response: LlmReviewResponse) -> tuple[str, ...]:
    """The backend(s) that ACTUALLY answered this review (grug#916).

    `review_diff`'s chain degrades WITHOUT raising: with
    `GRUG_REVIEW_BACKEND_PRIORITY=cloud`, a tier-1 timeout is caught,
    logged, and control falls through to the Cave arms - the response
    still comes back `kind="reviewed"`, so the case scores normally and
    nothing in the replay says a different backend produced it. Reading
    such a run as a measurement of the CONFIGURED backend is exactly the
    mistake grug#916 was opened to correct: two `--production` runs, one
    per priority setting, reported near-identical per-class catch rates
    because both were in fact served by the same fallback.

    Prefers the plural `backends_used` (deep/staged reviews merge several
    arms) and falls back to the singular legacy field, so an older
    response shape still attributes rather than reporting nothing."""
    used = response.backends_used or (
        (response.backend_used,) if response.backend_used else ()
    )
    return tuple(sorted({b.value if hasattr(b, "value") else str(b) for b in used}))


def run_production_case(
    case: EvalCase,
    diff_text: str,
    *,
    review: Callable[..., LlmReviewResponse] = review_diff,
    published: bool = False,
    grade: Callable[..., tuple[FindingJudgement, ...]] = grade_findings,
    refute: Callable[..., tuple[FindingJudgement, ...]] = production_refute,
    anchored: bool = False,
) -> CaseReplay:
    """Replay one case through production's staged discovery path.

    Unlike the historical backend bakeoff, this deliberately sends every
    parsed hunk to ``review_diff`` so its real cohort planner, specialist
    routing, merge, and coverage contract are measured. Partial coverage is a
    non-run for scoring: its apparent misses cannot honestly be compared with
    a complete baseline. `anchored` (#545): see `run_case`.
    """
    try:
        diff_hunks = parse_diff(diff_text)
        hunks = [Hunk(path=hunk.file_path, body=hunk.body) for hunk in diff_hunks]
        if not diff_hunks:
            return CaseReplay(case_id=case.case_id, emitted={}, errored=True)
        evidence = assemble_evidence(
            hunks,
            cross_file_contents=case.cross_file_contents,
            pr_context={
                "repo": case.repo,
                "pr_number": case.pr,
                "review_phase": "eval-production",
                "repo_private": False,  # the corpus ships in this public repo
            },
        )
        response = review(evidence, installation_id=0)
    except Exception as e:  # noqa: BLE001 - one case must not abort the sweep
        log.warning(
            "eval_production_case_errored case=%s kind=%s",
            case.case_id,
            type(e).__name__,
        )
        return CaseReplay(case_id=case.case_id, emitted={}, errored=True)

    incomplete = (
        response.coverage is not None and not response.coverage.complete
    ) or response.error.startswith("partial review:")
    if response.kind != "reviewed" or incomplete:
        log.warning(
            "eval_production_case_incomplete case=%s kind=%s error=%s",
            case.case_id,
            response.kind,
            response.error,
        )
        return CaseReplay(case_id=case.case_id, emitted={}, errored=True)
    findings: Iterable[Finding | PublishedFinding] = response.findings
    if published:
        findings = _published_findings(
            response,
            diff_hunks,
            evidence,
            grade=grade,
            refute=refute,
        )
    return CaseReplay(
        case_id=case.case_id,
        emitted=classes_for_findings(findings),
        errored=False,
        anchored=anchored,
        backends=_response_backends(response),
    )


def run_production_eval(
    cases: Sequence[EvalCase],
    *,
    fetch: Callable[[str, int, str], str] = fetch_pr_diff,
    token: str = "",
    review: Callable[..., LlmReviewResponse] = review_diff,
    published: bool = False,
    before_case: Callable[[str], None] | None = None,
) -> dict[str, CaseReplay]:
    """Replay the corpus through the shipped staged discovery pipeline.
    `fetch` is the FINAL-diff fallback (injectable for tests, same as
    `run_eval`); `diff_for_case` (#545) tries each case's anchored pre-fix
    snapshot first and falls back to it. `before_case` is as in `run_eval`."""
    replays: dict[str, CaseReplay] = {}
    for case in cases:
        if case.unresolvable_reason:
            # #895: a KNOWN, permanently dead PR - `diff_for_case` would
            # only rediscover the same 404 every run. `scoring.score`
            # reports it without needing a replay entry.
            continue
        if before_case is not None:
            before_case(case.case_id)
        try:
            diff, anchored = diff_for_case(case, token, fetch_final=fetch)
        except Exception as e:  # noqa: BLE001 - fetch failure is an errored case
            log.warning(
                "eval_diff_fetch_failed case=%s kind=%s",
                case.case_id,
                type(e).__name__,
            )
            replays[case.case_id] = CaseReplay(
                case_id=case.case_id,
                emitted={},
                errored=True,
            )
            continue
        replays[case.case_id] = run_production_case(
            case, diff, review=review, published=published, anchored=anchored,
        )
    return replays


def run_eval(
    backend: BenchBackend,
    cases: Sequence[EvalCase],
    *,
    fetch: Callable[[str, int, str], str] = fetch_pr_diff,
    token: str = "",
    team_practices: str = "",
    few_shot: str = "",
    before_case: Callable[[str], None] | None = None,
) -> dict[str, CaseReplay]:
    """Replay the whole corpus through one backend. `fetch` is the
    FINAL-diff fallback and is injectable for tests; `diff_for_case` (#545)
    tries each case's anchored pre-fix snapshot first and falls back to it
    on any resolution trouble. Returns case_id -> CaseReplay for
    `scoring.score`.

    `before_case` (grug#989) runs before each case is fetched and replayed:
    the thermal pacer blocks there until the Sparks are cool and raises
    `ThermalAbort` to end the run."""
    log.info("eval_start backend=%s cases=%d", backend.name, len(cases))
    replays: dict[str, CaseReplay] = {}
    for case in cases:
        if case.unresolvable_reason:
            # #895: a KNOWN, permanently dead PR - this is exactly the
            # "prune or annotate it" case the 404/406 branch below already
            # calls out; pruned here means never re-attempted.
            continue
        if before_case is not None:
            before_case(case.case_id)
        try:
            diff, anchored = diff_for_case(case, token, fetch_final=fetch)
        except httpx.HTTPStatusError as e:
            # Transient (401/403/429: auth or rate limit - the rest of the
            # sweep is probably doomed too) vs PERMANENT (404: the corpus
            # references a deleted PR and should be pruned) must read
            # differently, or corpus rot silently shrinks denominators
            # run after run.
            status = e.response.status_code
            if status in (404, 406):
                # 404: deleted/inaccessible PR. 406: GitHub refuses the
                # diff media type over 20k lines / 300 files. Both are
                # PERMANENT corpus rot, not transient failures.
                log.warning(
                    "eval_corpus_pr_unfetchable case=%s status=%d - the ledger "
                    "references a PR whose diff cannot be fetched; prune or "
                    "annotate it",
                    case.case_id, status,
                )
            else:
                log.warning(
                    "eval_diff_fetch_failed case=%s status=%d", case.case_id, status
                )
            replays[case.case_id] = CaseReplay(
                case_id=case.case_id, emitted={}, errored=True
            )
            continue
        except Exception as e:  # noqa: BLE001 - fetch failure = errored case
            log.warning(
                "eval_diff_fetch_failed case=%s kind=%s",
                case.case_id, type(e).__name__,
            )
            replays[case.case_id] = CaseReplay(
                case_id=case.case_id, emitted={}, errored=True
            )
            continue
        replays[case.case_id] = run_case(
            backend, case, diff, team_practices=team_practices,
            few_shot=few_shot, anchored=anchored,
        )
    errored = sum(1 for r in replays.values() if r.errored)
    if errored:
        log.warning(
            "eval_errors backend=%s errors=%d total=%d",
            backend.name, errored, len(cases),
        )
    return replays
