"""Persona registry — the declarative table of grug's personas (#465, epic #464).

This captures, in one place, the per-persona facts that used to live
scattered across `dispatcher._handle_pull_request` (hand-written if-blocks),
`pg_install_store._DEFAULT_PERSONA_CONFIG`, and each persona module's check-run
constant. `dispatcher._handle_pull_request` iterates REGISTRY (ADR-0010): for
each spec it resolves enablement + blocking, builds a `PullRequestContext`,
imports `dispatch_module`, and calls its `dispatch_pull_request(ctx)`.

Adding a persona = one `PersonaSpec` entry here + one
`personas/<key>/webhook_dispatch.py` module + its flag keys in
`pg_install_store._DEFAULT_PERSONA_CONFIG` (+ the frontend toggle). See
ADR-0002 (canonical caveman name is authoritative; the code `key` stays
historical), ADR-0003 (verdict model), and ADR-0010 (registry dispatch).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from personas.tribe import (
    CHECK_CHIEF,
    CHECK_ELDER,
    CHECK_GUARD,
    CHECK_PULSE,
    CHECK_SENTINEL,
    CHECK_SMASHER,
    CHECK_TELLER,
    CHECK_WARDER,
)

# How a persona runs relative to the webhook ACK path.
#   "inline" — runs synchronously in dispatch (fast, no LLM), like Chief/TPM.
#   "async"  — offloaded off the ACK path (LLM latency), like Elder.
DispatchStyle = Literal["inline", "async"]

# What to do when the webhook payload lacks a repo_id (a rare malformed event).
# The two live personas chose OPPOSITE defaults by hand; the registry makes the
# choice explicit per persona instead of folklore in the dispatcher.
#   "enabled"  — treat as on (Chief's choice: a missing id must not skip DoR).
#   "disabled" — treat as off (Elder's choice: never run an LLM review blind).
MissingRepoPolicy = Literal["enabled", "disabled"]

# The PR-update actions Chief/Elder/Guard dispatch on - the historical
# hand-wired set (moved here from the dispatcher gate with #471, which
# added the first non-update action, "closed").
PR_UPDATE_ACTIONS: tuple[str, ...] = (
    "opened",
    "edited",
    "synchronize",
    "ready_for_review",
    "reopened",
)


@dataclass(frozen=True, slots=True)
class PersonaSpec:
    """One persona's dispatch-relevant facts. `key` is the historical code key
    (RepoConfig flags, activity-log persona_key); `canonical` is the caveman
    name rendered to users (ADR-0002). `enabled_flag` / `blocking_flag` name the
    RepoConfig booleans; `blocking_flag` is None for personas with no blocking
    mode. `check_run_name` is the GitHub check-run title the persona posts.
    `events` lists the webhook events the persona dispatches on;
    `dispatch_module` is the import path of the module exposing the
    `dispatch_pull_request(ctx: PullRequestContext) -> dict[str, str]`
    entrypoint (resolved lazily at dispatch time, ADR-0010)."""

    key: str
    canonical: str
    check_run_name: str
    enabled_flag: str
    enabled_default: bool
    blocking_flag: str | None
    blocking_default: bool
    dispatch_style: DispatchStyle
    missing_repo_policy: MissingRepoPolicy
    events: tuple[str, ...]
    dispatch_module: str
    # Which pull_request ACTIONS the persona dispatches on. Defaults to the
    # PR-update set the original three personas share; Warder (#471) is the
    # first off it (merged-PR = action "closed" + merged flag, checked in
    # its own dispatch). Filtered BEFORE enablement in the loop, so a
    # non-matching action costs no store read.
    actions: tuple[str, ...] = PR_UPDATE_ACTIONS
    # grug#1202: True only for a persona whose check run is PROVEN to reach a
    # terminal conclusion on every PR head it is dispatched for. Enforcement
    # then makes `check_run_name` a REQUIRED context on the Grug-managed
    # ruleset while the repo's mode is BLOCK (enabled + blocking flag), and
    # removes it at WARN/OFF. A persona that can end without posting a
    # terminal check would leave a PR waiting forever on a required check
    # that never arrives, so the default is False; flipping it needs the
    # proof written next to the spec and a test.
    may_be_required: bool = False
    # grug#1431: True only for a persona that posts a real GitHub check-run
    # on an open PR (via post_check_run). Comment-only personas (Teller,
    # Sentinel) carry a check_run_name only as a roster / activity-feed
    # identity and never post one, so the default is False. The check-run
    # reconciler expects a check-run only from personas with this set (and
    # `synchronize` in `actions`): expecting one from a comment-only or
    # closed-only persona reports it missing forever and re-dispatches
    # every open PR on every poller tick.
    posts_pr_check_run: bool = False

    def __post_init__(self) -> None:
        # The store's is_persona_enabled derives its lookup key as
        # f"{persona}_enabled" (an AST-attested shape, see attest_repo_config_default_dict.py),
        # so a non-convention enabled_flag would silently fail OPEN to
        # enabled with no repo-level off switch (audit #477 H1). Make the
        # naming convention structural instead of folklore.
        if self.enabled_flag != f"{self.key}_enabled":
            raise ValueError(
                f"PersonaSpec({self.key!r}): enabled_flag must be "
                f"'{self.key}_enabled', got {self.enabled_flag!r}"
            )
        # blocking_default is only ever read when blocking_flag exists;
        # a flagless True would mean always-blocking with no off switch
        # (audit #477 M1) - forbid the illegal state at construction.
        if self.blocking_flag is None and self.blocking_default:
            raise ValueError(
                f"PersonaSpec({self.key!r}): blocking_default=True "
                "requires a blocking_flag"
            )
        # Required-while-BLOCK needs a BLOCK mode to key off; without a
        # blocking flag the persona would be required unconditionally.
        if self.may_be_required and self.blocking_flag is None:
            raise ValueError(
                f"PersonaSpec({self.key!r}): may_be_required=True "
                "requires a blocking_flag"
            )


@dataclass(frozen=True, slots=True)
class PullRequestContext:
    """The uniform payload the dispatch loop hands every persona's
    `dispatch_pull_request` (ADR-0010). Personas read what they need; new
    personas get the full event coordinates without a signature change.
    `payload` is the full webhook payload (Elder's enqueue ships it to the
    async worker); `blocking` is the persona's own blocking flag resolved
    from RepoConfig (always False for personas with no `blocking_flag`).

    ISOLATION: the dispatch loop hands each persona its OWN deep copy of
    `payload` (audit #477 H2 / codex peer-review), so a persona that
    mutates `ctx.payload` cannot corrupt what later personas - or Elder's
    async enqueue - receive. The guarantee is structural, not by
    convention; still, personas SHOULD treat it as read-only. Locked by
    test_dispatch_leaves_payload_unmutated +
    test_mutating_persona_cannot_corrupt_later_personas."""

    installation_id: int
    owner: str
    repo_name: str
    head_sha: str
    pr_number: int
    pr_body: str
    payload: dict[str, Any]
    delivery_id: str
    blocking: bool
    repo_config: dict[str, Any] | None = None


# The personas that ship today (Guard extracted from Elder, #466), declared
# exactly as the previously
# hand-wired code behaved (locked in by test_registry.py + the dispatcher
# suite). New personas (Guard #466, Warder #471, Pulse #472) append here
# as they land.
REGISTRY: tuple[PersonaSpec, ...] = (
    PersonaSpec(
        key="tpm",
        canonical="chief",
        check_run_name=CHECK_CHIEF,
        enabled_flag="tpm_enabled",
        enabled_default=True,
        blocking_flag=None,
        blocking_default=False,
        dispatch_style="inline",
        missing_repo_policy="enabled",
        events=("pull_request",),
        dispatch_module="personas.tpm.webhook_dispatch",
        posts_pr_check_run=True,
    ),
    PersonaSpec(
        key="code_reviewer",
        canonical="elder",
        check_run_name=CHECK_ELDER,
        enabled_flag="code_reviewer_enabled",
        enabled_default=True,
        blocking_flag="code_reviewer_blocking",
        # blocking_default=True: Elder BLOCKS merge on real findings (FLINT
        # style) - conclusion "failure" + REQUEST_CHANGES. Safe because the gate
        # in dispatch.py fails OPEN on any degraded review (LLM outage, parse
        # failure, empty/huge diff) -> neutral, never a block; and the block
        # clears when findings are fixed and re-pushed: the clean re-review
        # dismisses Elder's earlier REQUEST_CHANGES (a COMMENT alone would not).
        # NOTE: GitHub only *enforces* the block if "Grug - Elder" (or the
        # legacy alias "Grug - Code Review") is a REQUIRED status check -
        # the persona conclusion alone shows a red X but does not prevent merge.
        blocking_default=True,
        dispatch_style="async",
        # "enabled": Elder reviews EVERY repo the app is installed on, even with
        # no explicit repo config (was "disabled" = opt-in per repo). Safe now
        # that review runs on the owned Cave (no SaaS spend per repo). Guard
        # stays opt-in ("disabled") - security gating is a per-repo decision, and
        # it currently struggles on very large diffs.
        missing_repo_policy="enabled",
        events=("pull_request",),
        dispatch_module="personas.code_reviewer.webhook_dispatch",
        # grug#1202: Elder always reaches a terminal conclusion on a PR that
        # can merge. The enqueue posts `in_progress` first, so the required
        # check reads "pending", never "missing" (rerun.py
        # _post_elder_in_progress_check). The durable consumer then either
        # publishes a real pass/fail or completes the check neutral through
        # _complete_elder_check_open ("Post a TERMINAL Elder check so
        # required-status never sticks in_progress"): superseded head,
        # freshness outage, unknown skip, and the intent-drift redrive cap
        # all end there, and a completion that did not land raises for SQS
        # redrive instead of finishing silently. The only exits that leave
        # the check pending are draft/closed PRs (which cannot merge) and
        # same-head redrives (a fresh review on that head completes it).
        # A push held by auto-pause (grug#1188) enqueues nothing, so that
        # head has no Elder check until `/grug resume` or `/grug review`
        # reviews it: the PR waits on the required check, fail-closed, and
        # the pause note on the PR names both commands.
        # Residual: a job exhausted to the DLQ stays in_progress until a
        # push, `/grug improve`, or the opt-in check-run sweeper closes it -
        # that is fail-closed, the posture a BLOCK mode asks for.
        may_be_required=True,
        posts_pr_check_run=True,
    ),
    PersonaSpec(
        key="guard",
        canonical="guard",
        check_run_name=CHECK_GUARD,
        enabled_flag="guard_enabled",
        enabled_default=True,
        blocking_flag="guard_blocking",
        blocking_default=False,
        dispatch_style="async",
        missing_repo_policy="disabled",
        events=("pull_request",),
        dispatch_module="personas.guard.webhook_dispatch",
        # grug#1202: NOT requirable yet. Guard posts no in_progress check at
        # enqueue, and dispatch_guard_review logs and returns when its
        # completed check-run POST fails (guard_check_run_publish_failed,
        # guard_degraded_publish_failed) with no redrive - that head then
        # has no Guard check at all, and a required context would wait on
        # it forever. Prove a terminal-or-redrive guarantee before flipping.
        may_be_required=False,
        posts_pr_check_run=True,
    ),
    PersonaSpec(
        key="warder",
        canonical="totem",
        check_run_name=CHECK_WARDER,
        enabled_flag="warder_enabled",
        enabled_default=False,  # tracer: opt-in per repo (#471)
        # grug#533: the release-tracer itself never blocks (its own
        # conclusion is hardcoded "neutral"); this flag governs ONLY the
        # optional SLO/monitor deploy-gate section - advisory by default.
        blocking_flag="warder_gate_blocking",
        blocking_default=False,
        dispatch_style="inline",
        missing_repo_policy="disabled",
        events=("pull_request",),
        dispatch_module="personas.warder.webhook_dispatch",
        actions=("closed",),  # merged-PR seam; merged flag checked in-module
        # grug#1202: never requirable. Totem runs only after merge, so an
        # open PR head never gets its check; requiring it would block every
        # merge. Its BLOCK flag gates the release-time SLO section only.
        may_be_required=False,
    ),
    PersonaSpec(
        key="sentinel",
        canonical="haunt",
        # No real check-run posts (comment-only, like Teller/Pulse); this
        # name is the roster/Activity-feed identity record_check_verdict
        # carries.
        check_run_name=CHECK_SENTINEL,
        enabled_flag="sentinel_enabled",
        # Safety net, not an opt-in feature (grug#721: a PR closed over an
        # unresolved critical finding and nobody noticed for days) -
        # maximum default coverage, same stance as Elder, not Warder's
        # opt-in tracer stance.
        enabled_default=True,
        blocking_flag=None,  # purely advisory - the PR is already closed
        blocking_default=False,
        dispatch_style="inline",  # one store read + at most one comment,
        # no LLM call
        missing_repo_policy="enabled",
        events=("pull_request",),
        dispatch_module="personas.sentinel.webhook_dispatch",
        actions=("closed",),  # same seam as Warder (#471) - the PR's
        # terminal state, merged or not
    ),
    PersonaSpec(
        key="smasher",
        canonical="smasher",
        # Matches the existing check-run family ("Grug - Guard" etc.) so the
        # checks group consistently in the GitHub UI.
        check_run_name=CHECK_SMASHER,
        enabled_flag="smasher_enabled",
        enabled_default=False,  # execution tracer: opt-in per repo (#469)
        blocking_flag=None,  # mutation findings are inherently advisory
        blocking_default=False,
        dispatch_style="async",  # the Job round-trip is far over the ACK budget
        missing_repo_policy="disabled",  # never run author code blind
        events=("pull_request",),
        dispatch_module="personas.smasher.webhook_dispatch",
        posts_pr_check_run=True,
    ),
    PersonaSpec(
        key="walkthrough",
        canonical="teller",
        # The walkthrough rides this check run's summary (T1432); Teller
        # posts no comment of its own.
        check_run_name=CHECK_TELLER,
        enabled_flag="walkthrough_enabled",
        enabled_default=True,  # trial-harvest gap 1: default ON (#554, #522)
        blocking_flag=None,
        blocking_default=False,
        dispatch_style="async",  # summary LLM call + comment upsert I/O
        missing_repo_policy="disabled",  # never run an LLM summary blind
        events=("pull_request",),
        dispatch_module="personas.walkthrough.webhook_dispatch",
    ),
    PersonaSpec(
        key="pulse",
        canonical="drum",
        check_run_name=CHECK_PULSE,
        enabled_flag="pulse_enabled",
        enabled_default=False,  # tracer: opt-in per repo (#472)
        blocking_flag=None,
        blocking_default=False,
        dispatch_style="inline",
        missing_repo_policy="disabled",
        # SCHEDULED persona: no webhook events - runs on the poller
        # cadence (personas/pulse/nudge.py). The registry entry gives it
        # the store flags + roster identity; the dispatch loop skips it.
        events=(),
        dispatch_module="personas.pulse.nudge",
        actions=(),
    ),
    PersonaSpec(
        key="pulse_comment_nudge",
        canonical="drum-nudge",
        check_run_name=CHECK_PULSE,
        enabled_flag="pulse_comment_nudge_enabled",
        enabled_default=False,  # tracer: opt-in per repo (#656)
        blocking_flag=None,
        blocking_default=False,
        dispatch_style="inline",
        missing_repo_policy="disabled",
        # SCHEDULED persona: no webhook events - runs on the poller
        # cadence (personas/pulse/comment_nudge.py), like pulse above.
        events=(),
        dispatch_module="personas.pulse.comment_nudge",
        actions=(),
    ),
)

_BY_KEY = {p.key: p for p in REGISTRY}
_BY_CANONICAL = {p.canonical: p for p in REGISTRY}

# A duplicate key/canonical would silently last-win in the lookup maps
# while the dispatch loop still runs BOTH entries (double check-runs,
# double enqueues) - make uniqueness structural (audit #477 M2). Same
# import-time-assert idiom as llm_client's backend-count gate.
assert len(_BY_KEY) == len(REGISTRY), "duplicate persona key in REGISTRY"
assert len(_BY_CANONICAL) == len(REGISTRY), "duplicate canonical name in REGISTRY"


def by_key(key: str) -> PersonaSpec | None:
    """Look up a persona by its historical code key (e.g. `code_reviewer`)."""
    return _BY_KEY.get(key)


def by_canonical(name: str) -> PersonaSpec | None:
    """Look up a persona by its canonical caveman name (e.g. `elder`)."""
    return _BY_CANONICAL.get(name)


def default_persona_config() -> dict[str, bool]:
    """Derive the RepoConfig persona-flag defaults from the registry. The
    store's `_DEFAULT_PERSONA_CONFIG` stays a LITERAL dict (attest_repo_config_default_dict.py
    attests that shape as the extension point); registry<->dict equality is
    locked by test_registry.py so the two cannot drift (ADR-0010)."""
    cfg: dict[str, bool] = {}
    for p in REGISTRY:
        cfg[p.enabled_flag] = p.enabled_default
        if p.blocking_flag is not None:
            cfg[p.blocking_flag] = p.blocking_default
    return cfg
