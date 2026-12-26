"""Tests for code_review_prompt — the Elder structured prompt library.

Verifies the rule set is well-formed (#188 AC) and that the built
system prompt carries the Finding JSON contract the parser expects."""
from __future__ import annotations

import pytest

import code_review_prompt as crp
from review_types import SEVERITIES  # single source (#250)


def test_at_least_15_rules():
    """AC: ≥15 rules extracted from the /audit skill patterns."""
    assert len(crp.RULES) >= 15


def test_rule_names_unique():
    names = [r.name for r in crp.RULES]
    assert len(names) == len(set(names)), "duplicate rule names"


def test_every_rule_is_well_formed():
    """AC: each rule has name, description, good vs bad example, severity."""
    for r in crp.RULES:
        assert r.name and r.name.strip(), f"empty name: {r}"
        # kebab/snake identifier, no spaces — used as the `rule` field.
        assert " " not in r.name, f"rule name has spaces: {r.name}"
        assert r.description and len(r.description) > 10, f"thin description: {r.name}"
        assert r.bad_example and r.bad_example.strip(), f"no bad example: {r.name}"
        assert r.good_example and r.good_example.strip(), f"no good example: {r.name}"
        assert r.severity in SEVERITIES, f"bad severity: {r.name}={r.severity}"


def test_rule_is_frozen():
    import dataclasses
    with pytest.raises(dataclasses.FrozenInstanceError):
        crp.RULES[0].name = "mutated"  # type: ignore[misc]


def test_build_system_prompt_includes_every_rule_name():
    """Each rule must actually appear in the rendered prompt — a rule in
    RULES that doesn't reach the LLM is dead weight."""
    prompt = crp.build_system_prompt()
    for r in crp.RULES:
        assert r.name in prompt, f"rule {r.name} missing from prompt"


def test_build_system_prompt_carries_finding_json_contract():
    """The prompt must instruct the exact Finding wire shape the parser
    (`_coerce_finding`) consumes: findings[] with path/line/rule/
    severity/message."""
    prompt = crp.build_system_prompt()
    for token in ("findings", "path", "line", "rule", "severity", "message"):
        assert token in prompt, f"prompt missing Finding field: {token}"
    # All four severities documented so the LLM knows the enum.
    for sev in SEVERITIES:
        assert sev in prompt


def test_build_system_prompt_is_deterministic():
    """Stable output — rule order doesn't shuffle between calls (matters
    for DD LLM Obs A/B prompt-variant comparison + cache stability)."""
    assert crp.build_system_prompt() == crp.build_system_prompt()


def test_prompt_demands_json_only_no_prose():
    """The parser does json.loads on the content — the prompt must forbid
    prose outside the JSON object or parse_failed rate spikes."""
    prompt = crp.build_system_prompt().lower()
    assert "json" in prompt
    assert "prose" in prompt or "only" in prompt or "no text" in prompt


def test_rule_post_init_rejects_bad_severity():
    with pytest.raises(ValueError, match="severity"):
        crp.ReviewRule(
            name="x", bug_class="correctness", description="desc here long",
            bad_example="b", good_example="g", severity="hgih",
        )


def test_rule_post_init_rejects_name_with_spaces():
    with pytest.raises(ValueError, match=r"\[A-Za-z0-9_-\]"):
        crp.ReviewRule(
            name="has spaces", bug_class="correctness",
            description="desc here long", bad_example="b", good_example="g",
            severity="low",
        )


def test_rule_post_init_rejects_unknown_bug_class():
    with pytest.raises(ValueError, match="taxonomy"):
        crp.ReviewRule(
            name="x", bug_class="made-up-class", description="desc here long",
            bad_example="b", good_example="g", severity="low",
        )


def test_rule_post_init_rejects_empty_good_example():
    with pytest.raises(ValueError, match="example"):
        crp.ReviewRule(
            name="x", bug_class="correctness", description="desc here long",
            bad_example="b", good_example="   ", severity="low",
        )


def test_rule_post_init_rejects_empty_bad_example():
    """Left operand of the example guard (bad_example blank, good ok)."""
    with pytest.raises(ValueError, match="example"):
        crp.ReviewRule(
            name="x", bug_class="correctness", description="desc here long",
            bad_example="   ", good_example="g", severity="low",
        )


def test_rule_post_init_rejects_empty_name():
    """`not self.name` operand (distinct from the spaces operand)."""
    with pytest.raises(ValueError, match=r"\[A-Za-z0-9_-\]"):
        crp.ReviewRule(
            name="", bug_class="correctness", description="desc here long",
            bad_example="b", good_example="g", severity="low",
        )


def test_rule_post_init_rejects_empty_description():
    with pytest.raises(ValueError, match="description"):
        crp.ReviewRule(
            name="x", bug_class="correctness", description="   ",
            bad_example="b", good_example="g", severity="low",
        )


def test_inverted_logic_rule_present():
    """Logic-inversion (negated condition / swapped and-or / flipped
    comparison) is a top correctness bug class — must be covered."""
    assert any(r.name == "inverted-logic" for r in crp.RULES)


def test_preamble_biases_toward_precision_and_hardens_injection():
    """The preamble must (a) tell the model to omit low-confidence
    findings (over-reporting guard) and (b) treat diff content as data,
    not instructions (prompt-injection hardening)."""
    p = crp.build_system_prompt().lower()
    assert "false negative" in p and "omit" in p          # precision lever
    assert "at most one rule" in p                         # dedup
    assert "instructions" in p and "data" in p             # injection hardening



def test_covers_core_audit_bug_classes():
    """AC names specific bug classes from the audit stages — spot-check
    the load-bearing ones are present by rule name or description."""
    blob = (
        " ".join(r.name for r in crp.RULES) + " " +
        " ".join(r.description.lower() for r in crp.RULES)
    )
    for needle in (
        "silent",      # silent exception swallowing
        "async",       # sync IO in async paths
        "race",        # race conditions
        "null",        # null-deref
        "mock",        # mock-vs-real exception divergence
    ):
        assert needle in blob.lower(), f"missing audit bug class: {needle}"


def test_prompt_teaches_whole_file_mitigation_scan():
    """#336: the Elder is told to scan the WHOLE file for an existing
    mitigation before flagging robustness/security defects (the #1149
    resource-leak false positive)."""
    p = crp.build_system_prompt()
    assert "WHOLE TABLET" in p or "whole file" in p.lower()
    assert "if: always()" in p          # names the exact infra-cleanup shape
    assert "finally" in p


def test_prompt_requires_reachable_caller_before_defensive_finding():
    prompt = crp.build_system_prompt()
    assert "specific caller or input that can reach the unguarded state" in prompt
    assert "do not raise the finding" in prompt


def test_prompt_teaches_path_is_not_secret():
    """#336: a file PATH is not a secret value — closes the #1149 CRITICAL
    secret-in-log false positive."""
    p = crp.build_system_prompt()
    assert "KUBECONFIG=/tmp/x" in p
    assert "not the secret value" in p


def test_new_high_value_rules_present(monkeypatch):
    """#338: the Elder gained 5 high-value bug classes the audit flagged
    as missing from the taxonomy."""
    names = {r.name for r in crp.RULES}
    for rule in ("missing-await", "query-in-loop", "missing-timeout",
                 "unbounded-growth", "missing-pagination"):
        assert rule in names, f"{rule} missing from RULES"
    p = crp.build_system_prompt()
    assert "missing-await" in p and "query-in-loop" in p
    assert "performance" in crp._BUG_CLASSES  # query-in-loop's class


def test_subprocess_no_timeout_rule_present():
    """Weekly harvest: an external/blocking subprocess (or shell node/curl)
    call without a timeout is the runaway-process class — one wedged
    provider hangs the whole chain (a private tooling repo)."""
    assert any(r.name == "subprocess-no-timeout" for r in crp.RULES)
    assert "subprocess-no-timeout" in crp.build_system_prompt()


def test_monotonic_zero_sentinel_rule_present():
    """Weekly harvest: a throttle/rate-limit sentinel initialized to 0.0 but
    compared against time.monotonic() (since-boot, not epoch) silently drops
    the FIRST event in the first window after boot — fix is float('-inf')
    (grug #450 cf_auth, #444 trace-flush)."""
    assert any(r.name == "monotonic-zero-sentinel" for r in crp.RULES)
    assert "monotonic-zero-sentinel" in crp.build_system_prompt()


def test_tls_verification_disabled_rule_present():
    """Weekly harvest: disabling TLS/cert verification (CERT_NONE / verify=False
    / rejectUnauthorized:false / InsecureSkipVerify) sends credentials over a
    MITM-able link — pin the CA instead (infrastructure #1390/#1391)."""
    assert any(r.name == "tls-verification-disabled" for r in crp.RULES)
    assert "tls-verification-disabled" in crp.build_system_prompt()


def test_positional_parse_drops_holes_rule_present():
    """Weekly harvest: a parser that keeps only matching tokens (dropping
    NA/empty holes) then pairs the list positionally with a parallel list
    shifts every slot after the hole onto the wrong element — silent data
    corruption. Keep placeholders and pair by position (somatic-scripts
    #1782)."""
    assert any(
        r.name == "positional-parse-drops-holes-shifts-alignment"
        for r in crp.RULES
    )
    assert (
        "positional-parse-drops-holes-shifts-alignment"
        in crp.build_system_prompt()
    )


def test_nonreentrant_lock_self_deadlock_rule_present():
    """Weekly harvest: a method holding a non-reentrant Lock that calls a
    sibling which re-acquires the SAME lock self-deadlocks; a liveness probe
    then SIGKILLs the hung pod into a crash-loop. Fix is a distinct lock (or
    RLock). Distinct from race-condition, which is a MISSING lock (grug #601
    PgVectorServerManager embedder-load deadlock)."""
    rule = next(
        (r for r in crp.RULES if r.name == "nonreentrant-lock-self-deadlock"),
        None,
    )
    assert rule is not None, "nonreentrant-lock-self-deadlock missing from RULES"
    assert rule.bug_class == "concurrency"
    assert rule.severity == "high"
    assert "nonreentrant-lock-self-deadlock" in crp.build_system_prompt()


def test_doc_code_claim_drift_rule_present():
    """LORE/CR class: comment/env prose asserts wrong settle cap or bound."""
    rule = next(
        (r for r in crp.RULES if r.name == "doc-code-claim-drift"),
        None,
    )
    assert rule is not None, "doc-code-claim-drift missing from RULES"
    assert rule.bug_class == "correctness"
    assert rule.severity == "medium"
    assert "doc-code-claim-drift" in crp.build_system_prompt()


def test_env_file_static_delimiter_injection_rule_present():
    """Weekly harvest 2026-07-20: appending a non-constant value to
    $GITHUB_ENV/$GITHUB_OUTPUT with a FIXED heredoc delimiter lets an injected
    value line close the block early and forge later-step env vars/outputs.
    Fix is a per-write random delimiter + printf (infra #1884, #1885)."""
    rule = next(
        (r for r in crp.RULES if r.name == "env-file-static-delimiter-injection"),
        None,
    )
    assert rule is not None, "env-file-static-delimiter-injection missing from RULES"
    assert rule.bug_class == "security"
    assert "env-file-static-delimiter-injection" in crp.build_system_prompt()


def test_unbounded_fanout_shared_backend_rule_present():
    """Weekly harvest 2026-07-27: an input-sized `asyncio.gather` whose
    coroutines all hit ONE shared/contended backend has no ceiling, so the
    batch is bounded by that backend's saturation point rather than by
    parallelism -- latency can exceed the sequential version and other
    consumers of the backend starve. a private app repo replaced sequential judge
    calls with a bare gather; #2061 had to add an `asyncio.Semaphore` the same
    day after `mode: schedule` still took 28.9s with calls clustering at the
    8s timeout, a second consumer contending for the same model."""
    rule = next(
        (r for r in crp.RULES if r.name == "unbounded-fanout-shared-backend"),
        None,
    )
    assert rule is not None, "unbounded-fanout-shared-backend missing from RULES"
    assert rule.bug_class == "performance"
    assert "unbounded-fanout-shared-backend" in crp.build_system_prompt()


def test_unbounded_structured_output_schema_rule_present():
    """Weekly harvest 2026-10-19: a guided-decoding schema whose array has no
    `maxItems`, or whose free-text string has no `maxLength`, lets the output
    budget end a runaway generation mid-token -- so the whole payload is
    unparseable and the COMPLETE items in it are lost with the rest. #1249
    bounded the Cave findings array (`maxItems` 50) after three eval cases came
    back as ~120k characters of truncated JSON; raising the cap from 8192 to
    32768 had only made the lists run longer, which is why the fix belongs in
    the schema and not the cap. #1252 then had to bound the finding message as
    well: with the list bounded, one message ran away inside it and grug#494
    still returned 143949 characters whose first finding never closed."""
    rule = next(
        (r for r in crp.RULES if r.name == "unbounded-structured-output-schema"),
        None,
    )
    assert rule is not None, (
        "unbounded-structured-output-schema missing from RULES"
    )
    assert rule.bug_class == "robustness"
    assert "unbounded-structured-output-schema" in crp.build_system_prompt()
    # The remedy, not just the name, has to reach the prompt: the cap is not
    # the fix, and the bound is what makes a runaway end as valid JSON.
    assert "maxItems" in rule.description and "maxLength" in rule.description


def test_stderr_folded_into_compared_value_rule_present():
    """Weekly harvest 2026-10-26, routed from the /audit catalogue where it
    was parked ELDER-ELIGIBLE. A merged CI fix in a sibling repository read an
    opt-in annotation with `$(... 2>&1)` and compared the result against the
    exact string `true`. The CLI reached through the kubeconfig exec plugin
    prints a key-permissions warning on stderr for EVERY call, so the captured
    value was never exactly `true`: the wait was skipped, and the log said
    nothing at all. The feature had shipped one PR earlier and its first live
    run was already silently inert. Two properties make it worse than an
    ordinary bug -- the contaminating layer is not the command being read, and
    a false comparison produces a SKIP, which is also what 'not opted in'
    looks like. So the rule has to carry the logging half of the remedy, not
    just 'read stdout only'."""
    rule = next(
        (r for r in crp.RULES if r.name == "stderr-folded-into-compared-value"),
        None,
    )
    assert rule is not None, (
        "stderr-folded-into-compared-value missing from RULES"
    )
    assert rule.bug_class == "silent failure"
    assert "stderr-folded-into-compared-value" in crp.build_system_prompt()
    # Scope: the defect is the COMPARISON, not the redirect. A rule that
    # flagged every `2>&1` would fire on diagnostics the author wanted.
    assert "2>&1" in rule.description
    assert "only logged" in rule.description
    # The skip is the half a reviewer drops: a silent skip reads as success.
    assert "SKIP" in rule.description


def test_diff_gate_scans_hunk_header_rule_present():
    """Weekly harvest 2026-10-26, routed from the /audit catalogue where it
    was parked ELDER-ELIGIBLE. The evidence is a merged fix in the fleet's
    public reusable-CI repository (left unnamed here: the leak guard blocks
    cross-repo issue refs, since `owner/repo#N` may name a private repo).
    Its shared leak scanner read a unified diff and skipped `---`/`+++`
    but not `@@`. Under
    `git diff -U0` git appends pre-image context to every hunk header, so a
    change removing two leaked lines in a row had the second hunk header
    repeat the first removed line -- and the scanner reported the removal as
    an addition. That kept a repo's leak-scan enablement red through three
    model rungs before anyone traced it, because the signal was inverted
    exactly for the PRs trying to fix the thing it was watching for. The rule
    has to carry the enumeration (every non-content line kind, not just the
    two obvious ones) and the `-U0` mechanism, since without the latter a
    reviewer reads a hunk header as line numbers only and sees nothing
    wrong."""
    rule = next(
        (r for r in crp.RULES if r.name == "diff-gate-scans-hunk-header"),
        None,
    )
    assert rule is not None, "diff-gate-scans-hunk-header missing from RULES"
    assert rule.bug_class == "correctness"
    assert "diff-gate-scans-hunk-header" in crp.build_system_prompt()
    # The mechanism, not just the symptom: -U0 is why @@ carries content.
    assert "-U0" in rule.description
    # The inversion is the severity argument -- the gate blocks the remedy.
    assert "removal as an addition" in rule.description


def test_voice_has_mandatory_bookend_structure():
    """#343: the voice instruction mandates the structural bookends that
    keep the caveman cadence from slipping to plain English under technical
    load (open in-voice + close 'So speaks Grug.')."""
    p = crp.build_system_prompt()
    assert "So speaks Grug." in p
    assert "STRUCTURE every" in p
    assert "STOP and re-cast" in p          # the anti-plain-English clause
    assert "await fetch_user" in p          # the modern high-density example
    assert "WRAPPER" in p                    # cadence-wraps, core-stays-exact


def test_negated_criterion_guidance_in_elder_header():
    """#1170: a criterion that forbids something ("no X", "never X") is MET
    when the diff removes or prevents X. That guidance must reach the Elder
    prompt header itself (both A/B arms), not just the rule description, so
    the model reads it before judging any intent-mismatch."""
    for variant in ("v1", "v2"):
        prompt = crp.build_system_prompt(variant)
        assert "NEGATED CRITERIA" in prompt, f"variant {variant} missing header"
        assert "is met when the diff removes or prevents" in prompt
        assert "quote the criterion" in prompt
        assert "name the diff hunk" in prompt


def test_intent_mismatch_rule_requires_both_quotes():
    """#1170: the intent-mismatch rule itself must carry the negated-criterion
    reading and the both-quotes mandate, so the rule rendering (not only the
    header) teaches the removal-carries-out-a-prohibition distinction."""
    rule = next(
        (r for r in crp.RULES if r.name == "intent-mismatch"),
        None,
    )
    assert rule is not None, "intent-mismatch missing from RULES"
    assert "removes or prevents" in rule.description
    assert "quote the criterion" in rule.description


def test_intent_mismatch_rule_contract():
    """#1174: pin the intent-mismatch contract the generic suite does not:
    a correctness-class rule at high default severity whose description
    renders verbatim into BOTH prompt variants."""
    rule = next((r for r in crp.RULES if r.name == "intent-mismatch"), None)
    assert rule is not None, "intent-mismatch missing from RULES"
    assert rule.severity == "high"
    assert rule.bug_class == "correctness"
    for variant in ("v1", "v2"):
        prompt = crp.build_system_prompt(variant)
        assert "intent-mismatch" in prompt
        assert rule.description in prompt, f"variant {variant} lost the rule text"


def test_stale_test_assertion_rule_contract():
    """#847: a diff that changes a value while an UNCHANGED test still
    asserts the old one (the zippie PR 165 shape) needs a named rule, or
    the model is never asked to look. The rule must tell the model to
    anchor on the changed diff line and to rely on cross-file evidence."""
    rule = next((r for r in crp.RULES if r.name == "stale-test-assertion"), None)
    assert rule is not None, "stale-test-assertion missing from RULES"
    assert rule.bug_class == "test fidelity"
    assert "UNCHANGED" in rule.description
    assert "cross-file" in rule.description
    for variant in ("v1", "v2"):
        assert rule.description in crp.build_system_prompt(variant)


def test_stale_reverse_check_intermediary_rule_contract():
    """#1421: Elder flags a reverse check built from a stale intermediary.
    Pin the rule contract: correctness-class rule at high severity whose
    description explicitly mandates naming the concrete stale entry that
    would pass, rendering verbatim into BOTH prompt variants."""
    rule = next(
        (r for r in crp.RULES if r.name == "stale-reverse-check-intermediary"),
        None,
    )
    assert rule is not None, "stale-reverse-check-intermediary missing from RULES"
    assert rule.severity == "high"
    assert rule.bug_class == "correctness"
    for variant in ("v1", "v2"):
        prompt = crp.build_system_prompt(variant)
        assert "stale-reverse-check-intermediary" in prompt
        assert rule.description in prompt, f"variant {variant} lost the rule text"


def test_elder_states_the_change_intent_before_looking_for_code_faults():
    """grug#1766: before code faults, Elder states what the change is for
    from the linked ticket and the PR intent block, then checks the diff
    against it: unsupported claims, ignored ticket holds or preconditions,
    and tests whose expected values have no independent source."""
    for variant in ("v1", "v2"):
        prompt = crp.build_system_prompt(variant)
        assert "BEFORE looking for code faults" in prompt
        assert "hold or precondition" in prompt
        assert "independent source" in prompt
        assert prompt.index("BEFORE looking for code faults") < prompt.index("RULES:")


@pytest.mark.parametrize(
    ("name", "must_say"),
    [
        ("unsupported-claim", "QUOTE the claim"),
        ("unsourced-test-oracle", "independent source"),
    ],
)
def test_intent_check_rules_quote_their_evidence_and_never_block(name, must_say):
    """grug#1766: each intent-check rule asks for the quoted claim or
    expected value, and stays advisory (medium): a missed precondition
    must not block merges fleet-wide the way the first intent check did."""
    rule = next((r for r in crp.RULES if r.name == name), None)
    assert rule is not None, f"{name} missing from RULES"
    assert must_say in rule.description
    assert rule.severity == "medium"
    for variant in ("v1", "v2"):
        assert rule.description in crp.build_system_prompt(variant)


def test_stale_reverse_check_intermediary_rule_requires_concrete_stale_entry():
    """#1421 AC: the rule description in the prompt mandates that every
    finding emitted under this rule MUST name the concrete stale entry that
    would pass, forbidding emission otherwise."""
    rule = next(
        (r for r in crp.RULES if r.name == "stale-reverse-check-intermediary"),
        None,
    )
    assert rule is not None
    assert "concrete stale entry" in rule.description
    assert "MUST name the concrete stale entry that would pass" in rule.description
    assert "If you cannot name a concrete stale entry that would pass, do not emit the finding" in rule.description
    for variant in ("v1", "v2"):
        prompt = crp.build_system_prompt(variant)
        assert "MUST name the concrete stale entry that would pass" in prompt


def test_prompt_lets_the_model_offer_a_multi_line_statement_replacement():
    """#1759: the gate can anchor a 2 to 6 line span, but the model only
    emits one if the contract allows it."""
    for variant in ("v1", "v2"):
        prompt = crp.build_system_prompt(variant)
        assert "ONLY the flagged line" in prompt
        assert "whole statement that holds the flagged line" in prompt
        assert "2 to 6 lines" in prompt


def test_insufficient_assertion_rule_contract():
    """#1420 AC: RULES gains exactly one rule, `insufficient-assertion`,
    a test-fidelity rule at high severity whose description renders
    verbatim into BOTH prompt variants."""
    rule = next(
        (r for r in crp.RULES if r.name == "insufficient-assertion"),
        None,
    )
    assert rule is not None, "insufficient-assertion missing from RULES"
    assert rule.severity == "high"
    assert rule.bug_class == "test fidelity"
    for variant in ("v1", "v2"):
        prompt = crp.build_system_prompt(variant)
        assert "insufficient-assertion" in prompt
        assert rule.description in prompt, f"variant {variant} lost the rule text"


def test_insufficient_assertion_description_unique_and_demands_counterexample():
    """#1420 AC: the rule's description differs from every other rule's
    (the closed first attempt shipped four rules sharing one description)
    and mandates that a finding name ONE concrete input that passes the
    assertion while breaking the claim, forbidding emission otherwise."""
    rule = next(
        (r for r in crp.RULES if r.name == "insufficient-assertion"),
        None,
    )
    assert rule is not None
    other_descriptions = [
        r.description for r in crp.RULES if r.name != "insufficient-assertion"
    ]
    assert rule.description not in other_descriptions, (
        "insufficient-assertion's description is not unique among RULES"
    )
    assert (
        "MUST name one concrete input that passes the assertion "
        "while breaking the claim" in rule.description
    )
    assert (
        "If you cannot name a concrete input that passes the assertion "
        "while breaking the claim, do not emit the finding" in rule.description
    )
    for variant in ("v1", "v2"):
        prompt = crp.build_system_prompt(variant)
        assert (
            "MUST name one concrete input that passes the assertion "
            "while breaking the claim" in prompt
        )
