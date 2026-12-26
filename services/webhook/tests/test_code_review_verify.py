"""Repo-grounded verification pass tests (#708, epic #707).

Each of the three kill classes reproduces a REAL Elder marking rejected by
the PR author on 2026-07-18 (PRs #694/#698/#706) - the regression contract
is: with verification in place, that marking dies before publication, with
a machine-readable reason. The false-kill guards pin the other direction:
verification must never kill a finding whose claim the repo evidence
actually supports (or cannot refute).
"""

from __future__ import annotations

import pytest

from personas.code_reviewer.diff_parser import DiffHunk
from personas.code_reviewer.persona import Finding
from personas.code_reviewer.verify import (
    CheckEvidence,
    downgrade_unresolved_symbols,
    verify_findings,
)


def _finding(**kw) -> Finding:
    base = dict(
        file="services/webhook/x.py",
        line=5,
        severity="high",
        rule_name="some-rule",
        message="msg",
        suggestion=None,
    )
    base.update(kw)
    return Finding(**base)


# --- class 1: non-code file (PR #706: runbook prose flagged as command
# injection) ---------------------------------------------------------------

_RUNBOOK = """# Ops Runbook

Drain procedure:

1. `kubectl drain <node> --ignore-daemonsets`
2. `make dd-downtime-start SCOPE="node:<node>"`
"""


def test_code_execution_rule_on_prose_file_is_killed():
    f = _finding(
        file="docs/RUNBOOK.md",
        line=5,
        rule_name="unvalidated-external-input",
        message="command injection hole in user-supplied node name",
    )
    kept, killed = verify_findings((f,), {"docs/RUNBOOK.md": _RUNBOOK})
    assert kept == ()
    assert len(killed) == 1
    assert killed[0].reason == "non_code_file"
    assert killed[0].finding is f


def test_docs_claim_rule_on_prose_file_survives():
    """Prose files still get PROSE-class findings (claim drift, typos) -
    only code-execution-class rules die there."""
    f = _finding(
        file="docs/RUNBOOK.md",
        line=5,
        rule_name="doc-code-claim-drift",
        message="the documented cap does not match the env default",
    )
    kept, killed = verify_findings((f,), {"docs/RUNBOOK.md": _RUNBOOK})
    assert kept == (f,)
    assert killed == ()


# --- class 2: sync context (PR #698: time.sleep / missing-await flagged
# inside a plain def that runs via asyncio.to_thread) ----------------------

_SYNC_MODULE = '''\
import time


def publish_with_retry(fn):
    while True:
        try:
            fn()
            return
        except OSError:
            time.sleep(0.5)
'''

_ASYNC_MODULE = '''\
import asyncio
import time


async def handler():
    time.sleep(0.5)
    return 1
'''


def test_async_family_rule_in_sync_def_is_killed():
    f = _finding(
        file="services/x.py",
        line=9,
        rule_name="sync-io-in-async",
        message="blocking time.sleep stalls the async event loop",
    )
    kept, killed = verify_findings((f,), {"services/x.py": _SYNC_MODULE})
    assert kept == ()
    assert killed[0].reason == "sync_context"


def test_async_family_rule_in_async_def_survives():
    f = _finding(
        file="services/x.py",
        line=6,
        rule_name="sync-io-in-async",
        message="blocking time.sleep stalls the async event loop",
    )
    kept, killed = verify_findings((f,), {"services/x.py": _ASYNC_MODULE})
    assert kept == (f,)
    assert killed == ()


def test_missing_await_is_not_sync_context_killable():
    """Workflow review on PR #710 (reversing an earlier kill): an imported
    coroutine callable invoked in an all-sync module is a REAL
    coroutine-never-awaited bug - the module's own lack of async syntax
    proves nothing about imported callables. missing-await survives."""
    f = _finding(
        file="services/x.py",
        line=7,
        rule_name="missing-await",
        message="the coroutine is created but never runs; add await",
    )
    kept, killed = verify_findings((f,), {"services/x.py": _SYNC_MODULE})
    assert kept == (f,)
    assert killed == ()


def test_async_rule_at_module_level_is_inconclusive_and_survives():
    """A flagged line outside any function cannot be proven sync-context
    (module-level code CAN run inside a loop via exec/import tricks) -
    inconclusive keeps the finding."""
    f = _finding(
        file="services/x.py",
        line=1,
        rule_name="sync-io-in-async",
        message="blocking import-time sleep",
    )
    kept, killed = verify_findings((f,), {"services/x.py": _SYNC_MODULE})
    assert kept == (f,)
    assert killed == ()


def test_async_rule_on_unparseable_file_survives():
    f = _finding(
        file="services/x.py",
        line=2,
        rule_name="sync-io-in-async",
        message="blocking sleep",
    )
    kept, killed = verify_findings((f,), {"services/x.py": "def broken(:\n    pass"})
    assert kept == (f,)
    assert killed == ()


# --- class 3: fix already present (PR #694: 'strip the raw SSM value' on
# the exact line that already calls .strip()) ------------------------------

_STRIPPED_MODULE = '''\
import os


def _app_id() -> str:
    return _get(os.environ["GITHUB_APP_ID_SSM"]).strip()
'''


def test_suggested_fix_already_on_anchored_line_is_killed():
    f = _finding(
        file="services/auth.py",
        line=5,
        severity="medium",  # a high one goes on to the refute gate (#2338)
        rule_name="moderate-string-comparison-failure",
        message="app ID compared unstripped; whitespace breaks comparison",
        suggestion="apply .strip() to the raw SSM value",
    )
    kept, killed = verify_findings((f,), {"services/auth.py": _STRIPPED_MODULE})
    assert kept == ()
    assert killed[0].reason == "fix_already_present"


def test_suggested_fix_absent_from_anchor_survives():
    f = _finding(
        file="services/auth.py",
        line=5,
        rule_name="moderate-string-comparison-failure",
        message="app ID compared unstripped",
        suggestion="apply .casefold() before comparing",
    )
    kept, killed = verify_findings((f,), {"services/auth.py": _STRIPPED_MODULE})
    assert kept == (f,)
    assert killed == ()


def test_no_suggestion_skips_already_present_check():
    f = _finding(
        file="services/auth.py",
        line=5,
        rule_name="moderate-string-comparison-failure",
        message="app ID compared unstripped",
        suggestion=None,
    )
    kept, killed = verify_findings((f,), {"services/auth.py": _STRIPPED_MODULE})
    assert kept == (f,)


def test_prose_suggestion_without_code_tokens_skips_the_check():
    """A suggestion with no code-ish token ('rethink this design') must not
    trigger substring kills on ordinary words."""
    f = _finding(
        file="services/auth.py",
        line=5,
        rule_name="moderate-string-comparison-failure",
        message="msg",
        suggestion="rethink the comparison design entirely",
    )
    kept, killed = verify_findings((f,), {"services/auth.py": _STRIPPED_MODULE})
    assert kept == (f,)


# --- cross-cutting guards -------------------------------------------------


def test_file_missing_from_contents_is_inconclusive_and_survives():
    f = _finding(file="services/nowhere.py", rule_name="sync-io-in-async")
    kept, killed = verify_findings((f,), {})
    assert kept == (f,)
    assert killed == ()


def test_ordinary_finding_on_code_file_passes_through():
    f = _finding(
        file="services/x.py", line=9, rule_name="null-deref",
        message="x may be None here",
    )
    kept, killed = verify_findings((f,), {"services/x.py": _SYNC_MODULE})
    assert kept == (f,)
    assert killed == ()


def test_order_preserved_and_mixed_verdicts():
    dead = _finding(
        file="docs/a.md", line=1, rule_name="sql-injection", message="inject",
    )
    alive1 = _finding(file="services/x.py", line=9, rule_name="null-deref")
    alive2 = _finding(
        file="services/x.py", line=6, rule_name="broad-except-masks-bug",
    )
    kept, killed = verify_findings(
        (alive1, dead, alive2),
        {"docs/a.md": "# doc", "services/x.py": _SYNC_MODULE},
    )
    assert kept == (alive1, alive2)
    assert [k.finding for k in killed] == [dead]


# --- PR #710 review tightenings (FLINT round 1) ----------------------


def test_docs_class_rule_with_execution_vocabulary_survives_on_prose():
    """A claim-drift rule quoting execution vocabulary ('timeout') must not
    prose-kill - docs-class rules legitimately anchor in markdown."""
    f = _finding(
        file="docs/RUNBOOK.md",
        line=5,
        rule_name="doc-async-claim-drift",
        message="the documented timeout does not match the env default",
    )
    kept, killed = verify_findings((f,), {"docs/RUNBOOK.md": _RUNBOOK})
    assert kept == (f,)
    assert killed == ()


def test_sync_def_in_module_with_async_code_survives():
    """A lexically-sync helper in a module that ALSO has async code could
    be called from the loop directly - inconclusive keeps it."""
    src = (
        "import time\n"
        "\n"
        "async def handler():\n"
        "    helper()\n"
        "\n"
        "def helper():\n"
        "    time.sleep(1)\n"
    )
    f = _finding(
        file="services/x.py",
        line=7,
        rule_name="sync-io-in-async",
        message="blocking sleep in a helper reachable from the handler",
    )
    kept, killed = verify_findings((f,), {"services/x.py": src})
    assert kept == (f,)
    assert killed == ()


def test_bare_assign_suggestion_token_no_longer_extracted():
    """`timeout=30` must not truncate to `timeout=` and match an unrelated
    `timeout=None` - assign-form tokens are not extracted at all."""
    src = "def f():\n    call(timeout=None)\n"
    f = _finding(
        file="services/x.py",
        line=2,
        rule_name="missing-timeout-guard",
        message="the call needs a bounded timeout",
        suggestion="pass timeout=30 to the call",
    )
    kept, killed = verify_findings((f,), {"services/x.py": src})
    assert kept == (f,)
    assert killed == ()


def test_fix_token_on_neighboring_line_only_does_not_kill():
    """The already-present check reads the ANCHOR line only - a matching
    token two lines away proves nothing about the flagged line."""
    src = (
        "def f(raw, other):\n"
        "    a = other.strip()\n"
        "    return compare(raw)\n"
    )
    f = _finding(
        file="services/x.py",
        line=3,
        rule_name="moderate-string-comparison-failure",
        message="raw compared unstripped",
        suggestion="apply .strip() to raw before comparing",
    )
    kept, killed = verify_findings((f,), {"services/x.py": src})
    assert kept == (f,)
    assert killed == ()


# --- PR #710 review tightenings (workflow round 2) ------------------------


def test_credential_leak_on_readme_survives_prose_kill():
    """Workflow review on PR #710: prose files genuinely carry leaked
    secrets - a README token is a real critical, not a category error."""
    f = _finding(
        file="README.md",
        line=3,
        severity="critical",
        rule_name="credential-leak",
        message="hardcoded API token in the curl example",
    )
    kept, killed = verify_findings((f,), {"README.md": "# x\n\ncurl -H 'tok'\n"})
    assert kept == (f,)
    assert killed == ()


def test_word_boundary_markers_do_not_collide_with_prose_words():
    """'grace' must not hit 'race', 'nullable' must not hit 'null',
    'out of sync' must not hit 'sync' - markers are word-boundaried."""
    f = _finding(
        file="docs/guide.md",
        line=2,
        rule_name="stale-guidance",
        message="the grace period for nullable fields is out of sync",
    )
    kept, killed = verify_findings((f,), {"docs/guide.md": "# g\ntext\n"})
    assert kept == (f,)
    assert killed == ()


def test_txt_files_are_not_prose():
    """CMakeLists.txt / requirements.txt are executable/dependency code -
    .txt earns no prose exemption."""
    f = _finding(
        file="CMakeLists.txt",
        line=1,
        rule_name="command-injection",
        message="unquoted variable expansion in execute_process",
    )
    kept, killed = verify_findings(
        (f,), {"CMakeLists.txt": "execute_process(COMMAND ${X})\n"},
    )
    assert kept == (f,)
    assert killed == ()


def test_thread_deadlock_rule_in_sync_code_survives():
    """A 'blocking' thread-deadlock claim is TRUE in fully synchronous
    code - bare 'blocking' rules are no longer sync_context-killable."""
    src = (
        "import threading\n"
        "lock = threading.Lock()\n"
        "\n"
        "def worker():\n"
        "    lock.acquire()\n"
        "    lock.acquire()\n"
    )
    f = _finding(
        file="services/x.py",
        line=6,
        rule_name="blocking-lock-deadlock",
        message="second acquire self-deadlocks the worker thread",
    )
    kept, killed = verify_findings((f,), {"services/x.py": src})
    assert kept == (f,)
    assert killed == ()


# --- class 4: mitigation present in a DIFFERENT form than the suggestion
# (the live grug PR #766 ssrf family) --------------------------------------
#
# PR #766 published THREE high-severity ssrf markings against a URL where
# every interpolation was already `quote(..., safe='')`. class 3
# (fix_already_present) structurally cannot catch these: it token-matches the
# model's OWN suggestion, which said "validate"/"allowlist" - words that
# appear nowhere on the line.

_SSRF_SANITIZED = (
    "from urllib.parse import quote\n"
    "\n"
    "def _discover_files(token, owner, repo):\n"
    "    url = f\"https://api.github.com/repos/{quote(owner, safe=\'\')}/{quote(repo, safe=\'\')}/git/trees/HEAD\"\n"
    "    return httpx.get(url, timeout=10)\n"
)

_SSRF_PARTIAL = (
    "from urllib.parse import quote\n"
    "\n"
    "def _discover_files(token, owner, repo):\n"
    "    url = f\"https://api.github.com/repos/{quote(owner, safe=\'\')}/{repo}/git/trees/HEAD\"\n"
    "    return httpx.get(url, timeout=10)\n"
)

_SSRF_MSG = (
    "Server-side request forgery. owner and repo are interpolated into the "
    "GitHub API URL without validation."
)


def test_fully_sanitized_interpolations_are_killed():
    f = _finding(
        file="services/x.py", line=4, rule_name="ssrf", message=_SSRF_MSG,
        suggestion="Validate owner/repo against an allowlist before use.",
    )
    kept, killed = verify_findings((f,), {"services/x.py": _SSRF_SANITIZED})
    assert kept == ()
    assert len(killed) == 1
    assert killed[0].reason == "mitigation_present"


def test_one_bare_interpolation_survives():
    """Load-bearing negative: a PARTIALLY sanitized line is exactly the
    reported vulnerability, so it must never be killed."""
    f = _finding(
        file="services/x.py", line=4, rule_name="ssrf", message=_SSRF_MSG,
        suggestion="Validate owner/repo against an allowlist before use.",
    )
    kept, killed = verify_findings((f,), {"services/x.py": _SSRF_PARTIAL})
    assert kept == (f,)
    assert killed == ()


def test_unrelated_rule_family_untouched_on_sanitized_line():
    """Only interpolation-injection families qualify - a timeout finding on
    the same sanitized line is a different claim and must survive."""
    f = _finding(
        file="services/x.py", line=4, rule_name="missing-timeout",
        message="no timeout on the outbound request", suggestion="Add timeout=10.",
    )
    kept, killed = verify_findings((f,), {"services/x.py": _SSRF_SANITIZED})
    assert kept == (f,)
    assert killed == ()


def test_line_without_interpolation_is_inconclusive():
    f = _finding(
        file="services/x.py", line=5, rule_name="ssrf", message=_SSRF_MSG,
    )
    kept, killed = verify_findings((f,), {"services/x.py": _SSRF_SANITIZED})
    assert kept == (f,)
    assert killed == ()


def test_mitigation_kill_needs_the_file():
    f = _finding(file="services/x.py", line=4, rule_name="ssrf", message=_SSRF_MSG)
    kept, killed = verify_findings((f,), {})
    assert kept == (f,)
    assert killed == ()


# --- fix_block_present (live 2026-09-22): the model anchored on a
# docstring and proposed, as its fix, the exact block already below it ------

_MEMBERS_MODULE = """import registry


def _fetch_members() -> dict:
    \"\"\"Every group the registry lists.

    One read and one guard.
    \"\"\"
    names = registry.names()
    holes = ", ".join(["%s"] * len(names))
    conn = _connect()
    try:
        with conn.cursor() as cur:
            rows = _wide_guarded(cur, _MEMBER_QUERY.format(holes=holes),  # noqa: S608
                                 tuple(names), "", "member")
    finally:
        conn.close()
    return {"rows": rows, "names": names}


def _fetch_other() -> dict:
    conn = _connect()
    rows = conn.cursor().fetchall()
    return {"rows": rows}
"""

_MEMBERS_FIX = """    conn = _connect()
    try:
        with conn.cursor() as cur:
            rows = _wide_guarded(cur, _MEMBER_QUERY.format(holes=holes),  # noqa: S608
                                 tuple(names), "", "member")
    finally:
        conn.close()"""


def test_suggested_block_already_in_flagged_function_is_killed():
    f = _finding(
        file="map_server.py", line=5, severity="medium", rule_name="resource-leak",
        message="connection fetched outside the shelter of try",
        suggestion=_MEMBERS_FIX,
    )
    kept, killed = verify_findings((f,), {"map_server.py": _MEMBERS_MODULE})
    assert kept == ()
    assert killed[0].reason == "fix_block_present"


def test_suggested_block_absent_from_flagged_function_survives():
    # `_fetch_other` really does leak its connection; the same suggestion
    # existing in a DIFFERENT function must not prove it fixed.
    f = _finding(
        file="map_server.py", line=23, severity="medium", rule_name="resource-leak",
        message="connection never closed", suggestion=_MEMBERS_FIX,
    )
    kept, killed = verify_findings((f,), {"map_server.py": _MEMBERS_MODULE})
    assert kept == (f,)
    assert killed == ()


def test_short_suggestion_block_never_proves_anything():
    f = _finding(
        file="map_server.py", line=5, severity="medium", rule_name="resource-leak",
        message="close the connection", suggestion="    finally:\n        conn.close()",
    )
    kept, _ = verify_findings((f,), {"map_server.py": _MEMBERS_MODULE})
    assert kept == (f,)


# --- class 6: collection-lockstep caller-not-updated (grug #763, the
# PR #762 marking) ------------------------------------------------------
#
# Elder saw the DoR rule registry grow by one entry and asserted that the
# persona-purity call-target ALLOWLIST had to grow in lockstep. It did not:
# the new rule dispatches inside run_all, so it is never a call target of
# evaluate_pull_request, and the attester passed on the reviewed head. The
# caller-not-updated rule is scoped to a changed signature, return shape or
# raise; a "list A grew, so list B must grow" claim is outside it.

# infra/scripts/attest_dor_checks_five_rules.py at the PR #762 review head
# (9f7c499), lines 20-32. The marking anchored on line 29 (the registry entry).
_ATTESTER_AT_762_HEAD = "\n" * 19 + '''"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

CANONICAL_RULES: frozenset[str] = frozenset(
    {"check_why", "check_acceptance", "check_estimate", "check_scope_fence", "check_issue_link", "check_linked_issue_completeness"}
)

DOR_CHECK_PATHS: tuple[Path, ...] = (
'''

# The marking Elder published on PR #762, verbatim.
_PR_762_MESSAGE = (
    "Grug see the attester's CANONICAL_RULES list grows to include "
    "'check_linked_issue_completeness', but the attest persona purity "
    "allowlist in services/_shared/personas/tpm/dor_checks.py still names "
    "only five rules. The pure-call-list in attest_persona_purity.py line "
    "35-37 must also add check_linked_issue_completeness, else the "
    "attestation will flag an extra call target that does not exist in the "
    "spec's allowed list. So speaks Grug."
)
_ATTESTER_PATH = "infra/scripts/attest_dor_checks_five_rules.py"


def test_pr_762_registry_vs_allowlist_marking_is_killed():
    f = _finding(
        file=_ATTESTER_PATH, line=29, severity="medium",
        rule_name="caller-not-updated", message=_PR_762_MESSAGE,
    )
    kept, killed = verify_findings((f,), {_ATTESTER_PATH: _ATTESTER_AT_762_HEAD})
    assert kept == ()
    assert [k.reason for k in killed] == ["collection_lockstep"]
    assert killed[0].finding is f


def test_real_stale_caller_marking_survives():
    """The rule's own shape - a changed signature with a stale caller -
    must never die, even when the message also mentions a list."""
    source = "\n" * 4 + "def fetch(id, *, tenant):\n    return ids_list\n"
    f = _finding(
        line=5, rule_name="caller-not-updated",
        message="fetch's signature grew a required tenant parameter, but "
        "caller src/jobs.py:42 still passes the old 1-arg form from its "
        "ids list; the retry list must also add tenant.",
    )
    kept, killed = verify_findings((f,), {"services/webhook/x.py": source})
    assert kept == (f,)
    assert killed == ()


def test_lockstep_claim_anchored_on_a_signature_line_survives():
    """Message vocabulary alone never kills: when the anchored line IS a
    def/raise/return, the change may be the rule's real shape."""
    source = "\n" * 4 + "def handlers(registry):\n"
    f = _finding(
        line=5, rule_name="caller-not-updated",
        message="the HANDLERS list grows, so the dispatch allowlist must "
        "also add the new handler",
    )
    kept, killed = verify_findings((f,), {"services/webhook/x.py": source})
    assert kept == (f,)
    assert killed == ()


def test_single_collection_claim_survives():
    """One collection plus its consumer (an enum gained a member, a match
    does not handle it) is not the two-list lockstep shape - keep it."""
    source = "\n" * 4 + "    NEW_STATE = 'new'\n"
    f = _finding(
        line=5, rule_name="caller-not-updated",
        message="the State enum grows NEW_STATE but the dispatcher in "
        "jobs.py still only handles the old members",
    )
    kept, killed = verify_findings((f,), {"services/webhook/x.py": source})
    assert kept == (f,)
    assert killed == ()


def test_lockstep_kill_needs_the_source():
    """No source snapshot is no evidence: keep (inconclusive-keeps bias)."""
    f = _finding(
        file=_ATTESTER_PATH, line=29, rule_name="caller-not-updated",
        message=_PR_762_MESSAGE,
    )
    kept, killed = verify_findings((f,), {})
    assert kept == (f,)
    assert killed == ()


def test_lockstep_kill_is_scoped_to_caller_not_updated():
    f = _finding(
        file=_ATTESTER_PATH, line=29, rule_name="logic-error",
        message=_PR_762_MESSAGE,
    )
    kept, killed = verify_findings((f,), {_ATTESTER_PATH: _ATTESTER_AT_762_HEAD})
    assert kept == (f,)
    assert killed == ()


# --- covered_by_passing_check: a caller-not-updated claim a passing check
# on the reviewed head already covers (grug #763, the box the
# collection_lockstep kill left open) ------------------------------------
#
# On PR #762 the persona-purity attester printed
# "OK: evaluate_pull_request is pure" on the reviewed head while Elder
# claimed its allowlist was stale. This marking is the same claim without
# the two-list lockstep phrasing, so only the CI evidence can drop it.

_REVIEWED_HEAD = "9f7c499" + "0" * 33
_OLDER_HEAD = "1a2b3c4" + "0" * 33
_PURITY_PATH = "infra/scripts/attest_persona_purity.py"
_PURITY_SOURCE = "\n" * 34 + "ALLOWED_CALL_NAMES = frozenset({'check_why'})\n"
_PURITY_MESSAGE = (
    "evaluate_pull_request now dispatches check_linked_issue_completeness, "
    "but attest_persona_purity.py does not name it, so the attester will "
    "reject the new call target."
)


def _purity_finding() -> Finding:
    return _finding(
        file=_PURITY_PATH, line=35, severity="medium",
        rule_name="caller-not-updated", message=_PURITY_MESSAGE,
    )


def _check(**kw) -> CheckEvidence:
    base = dict(
        name="attest persona purity", head_sha=_REVIEWED_HEAD,
        status="completed", conclusion="success",
        text="OK: evaluate_pull_request is pure",
    )
    base.update(kw)
    return CheckEvidence(**base)


def _verify_with(*checks: CheckEvidence, finding: Finding | None = None):
    f = finding or _purity_finding()
    return f, verify_findings(
        (f,), {_PURITY_PATH: _PURITY_SOURCE},
        checks=checks, head_sha=_REVIEWED_HEAD,
    )


def test_passing_attester_on_reviewed_head_drops_the_finding():
    f, (kept, killed) = _verify_with(_check())
    assert kept == ()
    assert [(k.reason, k.detail) for k in killed] == [
        ("covered_by_passing_check", "attest persona purity"),
    ]
    assert killed[0].finding is f


def test_without_check_evidence_the_same_finding_is_kept():
    """The fixture is not dropped by any other kill: only the check does."""
    f, (kept, killed) = _verify_with()
    assert kept == (f,)
    assert killed == ()


@pytest.mark.parametrize("conclusion", ["failure", "timed_out", "neutral", "skipped", "cancelled"])
def test_attester_that_did_not_pass_keeps_the_finding(conclusion):
    f, (kept, killed) = _verify_with(_check(conclusion=conclusion))
    assert kept == (f,)
    assert killed == ()


def test_attester_still_running_keeps_the_finding():
    f, (kept, killed) = _verify_with(_check(status="in_progress", conclusion=""))
    assert kept == (f,)
    assert killed == ()


def test_attester_on_an_older_head_keeps_the_finding():
    f, (kept, killed) = _verify_with(_check(head_sha=_OLDER_HEAD))
    assert kept == (f,)
    assert killed == ()


def test_check_output_naming_the_cited_symbol_covers_it():
    """An aggregate job whose name says nothing still covers the claim
    when its own output names the cited symbol."""
    f, (kept, killed) = _verify_with(_check(name="attest"))
    assert kept == ()
    assert [(k.reason, k.detail) for k in killed] == [
        ("covered_by_passing_check", "attest"),
    ]


def test_unrelated_passing_check_keeps_the_finding():
    f, (kept, killed) = _verify_with(_check(name="lint", text="All checks passed"))
    assert kept == (f,)
    assert killed == ()


def test_grug_own_check_is_not_ci_evidence():
    f, (kept, killed) = _verify_with(
        _check(name="Grug - Elder attest persona purity"),
    )
    assert kept == (f,)
    assert killed == ()


def test_coverage_kill_is_scoped_to_caller_not_updated():
    f = _finding(
        file=_PURITY_PATH, line=35, rule_name="logic-error",
        message=_PURITY_MESSAGE,
    )
    _, (kept, killed) = _verify_with(_check(), finding=f)
    assert kept == (f,)
    assert killed == ()


def test_short_file_stem_never_names_a_check():
    """`main.py` would match half the checks on a PR: too short to count."""
    f = _finding(
        file="src/main.py", line=5, rule_name="caller-not-updated",
        message="run now takes a config, but main.py still calls run().",
    )
    kept, killed = verify_findings(
        (f,), {"src/main.py": "\n" * 10},
        checks=(_check(name="main", text="ok"),), head_sha=_REVIEWED_HEAD,
    )
    assert kept == (f,)
    assert killed == ()


def test_check_run_dict_maps_to_evidence():
    run = {
        "name": "attest persona purity", "head_sha": _REVIEWED_HEAD,
        "status": "completed", "conclusion": "success",
        "output": {"title": "ok", "summary": None, "text": "evaluate_pull_request is pure"},
    }
    ev = CheckEvidence.from_check_run(run)
    assert ev == CheckEvidence(
        name="attest persona purity", head_sha=_REVIEWED_HEAD,
        status="completed", conclusion="success",
        text="ok\nevaluate_pull_request is pure",
    )


# --- return_value_used: a "return value discarded" claim refuted by the
# file's own call sites (mod-overseer PR 1083: a dead-code marking on the
# definition said the result "is discarded" while the only caller tested it
# in an `if (!...)`) ------------------------------------------------------

_CPP_PATH = "src/overseer_decisions.cpp"
_CPP_DEFINITION_LINE = 2


def _gear_source(call_line: str) -> str:
    return (
        "// GearReadOneEquipSpell(...) reads one spell; true on success\n"
        "bool GearReadOneEquipSpell(SpellEffects const& effects, Resolved& resolved)\n"
        "{\n"
        "    return effects.valid;\n"
        "}\n"
        "\n"
        "void GearReadItemSpells(Item const& spell, Resolved& resolved)\n"
        "{\n"
        f"    {call_line}\n"
        "}\n"
    )


_GEAR_CONSUMED = _gear_source(
    "if (!GearReadOneEquipSpell(spell.effects, resolved)) resolved.unresolved = true;"
)
_GEAR_BARE = _gear_source("GearReadOneEquipSpell(spell.effects, resolved);")
_DISCARDED_MESSAGE = (
    "the return value of `GearReadOneEquipSpell` is discarded, so a failed "
    "read is never reported"
)


def _discarded_finding(**kw) -> Finding:
    base = {
        "file": _CPP_PATH, "line": _CPP_DEFINITION_LINE,
        "rule_name": "dead-code", "message": _DISCARDED_MESSAGE,
    }
    base.update(kw)
    return _finding(**base)


def test_discarded_return_claim_is_killed_when_every_caller_uses_it():
    f = _discarded_finding()
    kept, killed = verify_findings((f,), {_CPP_PATH: _GEAR_CONSUMED})
    assert kept == ()
    assert [k.reason for k in killed] == ["return_value_used"]
    assert killed[0].finding is f


def test_discarded_return_claim_reads_callers_in_other_fetched_files():
    """The caller may live in another file the dispatch fetched."""
    header = "bool GearReadOneEquipSpell(SpellEffects const& e, Resolved& r);\n"
    caller = "void f() {\n    bool ok = GearReadOneEquipSpell(e, r);\n}\n"
    f = _discarded_finding(file="src/gear.h", line=1)
    kept, killed = verify_findings(
        (f,), {"src/gear.h": header, "src/gear.cpp": caller},
    )
    assert kept == ()
    assert [k.reason for k in killed] == ["return_value_used"]


def test_discarded_return_claim_survives_a_bare_call():
    """A bare statement call really discards the result: keep."""
    f = _discarded_finding()
    kept, killed = verify_findings((f,), {_CPP_PATH: _GEAR_BARE})
    assert kept == (f,)
    assert killed == ()


def test_discarded_return_claim_survives_when_one_of_two_callers_is_bare():
    source = _GEAR_CONSUMED + "void g() {\n    GearReadOneEquipSpell(e, r);\n}\n"
    f = _discarded_finding()
    kept, killed = verify_findings((f,), {_CPP_PATH: source})
    assert kept == (f,)
    assert killed == ()


@pytest.mark.parametrize("call_line", [
    "(void)GearReadOneEquipSpell(spell.effects, resolved);",
    "if (spell.valid) GearReadOneEquipSpell(spell.effects, resolved);",
    'Log("GearReadOneEquipSpell(spell) failed");',
])
def test_discarded_return_claim_survives_a_discard_or_unreadable_site(call_line):
    """An explicit discard is evidence for the claim; a call after `)` or
    inside a string is no evidence either way. Both keep the finding."""
    source = _GEAR_CONSUMED + "void g() {\n    " + call_line + "\n}\n"
    f = _discarded_finding()
    kept, killed = verify_findings((f,), {_CPP_PATH: source})
    assert kept == (f,)
    assert killed == ()


def test_discarded_return_claim_with_no_call_site_is_kept():
    """Only the definition and a comment mention it: inconclusive, keep."""
    source = _gear_source("return;")
    f = _discarded_finding()
    kept, killed = verify_findings((f,), {_CPP_PATH: source})
    assert kept == (f,)
    assert killed == ()


def test_discarded_return_claim_in_python_reads_not_and_assignment():
    source = (
        "def save(row):\n"
        "    return db.write(row)\n"
        "\n"
        "def handler(row):\n"
        "    if not save(row):\n"
        "        raise RuntimeError('lost')\n"
        "    ok = save(row)\n"
    )
    f = _finding(
        line=1, rule_name="unused-return-value",
        message="the result of `save` is ignored by its callers",
    )
    kept, killed = verify_findings((f,), {"services/webhook/x.py": source})
    assert kept == ()
    assert [k.reason for k in killed] == ["return_value_used"]


def test_other_dead_code_claims_are_not_read_as_return_value_claims():
    """A dead-code marking about an unused function is a different claim."""
    f = _discarded_finding(
        message="`GearReadOneEquipSpell` is never called and can be removed",
    )
    kept, killed = verify_findings((f,), {_CPP_PATH: _GEAR_CONSUMED})
    assert kept == (f,)
    assert killed == ()


# --- callee_not_async: a missing-await claim whose callee is a plain `def`
# in the fetched files (every sampled marking of this class was declined;
# one PR got the same claim three times). Adding the `await` it asks for
# would raise TypeError on the returned value. ------------------------------

_LEGS_PATH = "services/probe/legs.py"
_RUNNER_PATH = "services/probe/runner.py"
_RUNNER = (
    "from probe.legs import Legs\n"
    "\n"
    "\n"
    "async def run(a: Legs) -> bool:\n"
    "    ok = a._probe(a.paths[0])\n"
    "    return ok\n"
)
_RUNNER_LINE = 5
_AWAIT_MESSAGE = (
    "`a._probe(a.paths[0])` is a coroutine that is never awaited, so `ok` "
    "is always a truthy coroutine object"
)


def _legs(prefix: str = "def") -> str:
    return (
        "class Legs:\n"
        "    paths = ()\n"
        "\n"
        f"    {prefix} _probe(self, leg):\n"
        "        return leg.ok\n"
    )


def _await_finding(**kw) -> Finding:
    base = {
        "file": _RUNNER_PATH, "line": _RUNNER_LINE,
        "rule_name": "missing-await", "message": _AWAIT_MESSAGE,
    }
    base.update(kw)
    return _finding(**base)


def test_missing_await_on_a_plain_def_callee_is_killed():
    f = _await_finding()
    kept, killed = verify_findings(
        (f,), {_RUNNER_PATH: _RUNNER, _LEGS_PATH: _legs()},
    )
    assert kept == ()
    assert [k.reason for k in killed] == ["callee_not_async"]
    assert killed[0].finding is f


def test_missing_await_claim_in_the_message_alone_is_read():
    """The slug may be generic; the claim can live in the message only."""
    f = _await_finding(rule_name="async-correctness")
    kept, killed = verify_findings(
        (f,), {_RUNNER_PATH: _RUNNER, _LEGS_PATH: _legs()},
    )
    assert kept == ()
    assert [k.reason for k in killed] == ["callee_not_async"]


def test_missing_await_on_an_async_def_callee_survives():
    f = _await_finding()
    kept, killed = verify_findings(
        (f,), {_RUNNER_PATH: _RUNNER, _LEGS_PATH: _legs("async def")},
    )
    assert kept == (f,)
    assert killed == ()


def test_missing_await_on_a_callee_in_no_fetched_file_survives():
    """The definition was not fetched: inconclusive, keep."""
    f = _await_finding()
    kept, killed = verify_findings((f,), {_RUNNER_PATH: _RUNNER})
    assert kept == (f,)
    assert killed == ()


def test_missing_await_survives_when_any_same_named_def_is_async():
    """Two classes share the method name and one is async: keep."""
    other = "class Other:\n    async def _probe(self, leg):\n        return leg\n"
    f = _await_finding()
    kept, killed = verify_findings(
        (f,),
        {_RUNNER_PATH: _RUNNER, _LEGS_PATH: _legs(), "services/probe/o.py": other},
    )
    assert kept == (f,)
    assert killed == ()


@pytest.mark.parametrize("legs", [
    # a plain def that hands back a coroutine still has to be awaited
    (
        "async def _real(leg):\n    return leg\n\n"
        "class Legs:\n    def _probe(self, leg):\n        return _real(leg)\n"
    ),
    (
        "import asyncio\n\nclass Legs:\n    def _probe(self, leg):\n"
        "        return asyncio.ensure_future(leg)\n"
    ),
    (
        "from typing import Awaitable\n\nclass Legs:\n"
        "    def _probe(self, leg) -> Awaitable[bool]:\n        return leg\n"
    ),
    # rebound to something awaitable elsewhere in the fetched files
    (
        "class Legs:\n    def _probe(self, leg):\n        return leg\n\n"
        "def patch(a):\n    a._probe = make_async(a._probe)\n"
    ),
])
def test_missing_await_survives_a_plain_def_that_may_return_an_awaitable(legs):
    f = _await_finding()
    kept, killed = verify_findings(
        (f,), {_RUNNER_PATH: _RUNNER, _LEGS_PATH: legs},
    )
    assert kept == (f,)
    assert killed == ()


def test_missing_await_on_a_non_python_anchor_survives():
    f = _await_finding(file="web/src/run.ts", line=1)
    kept, killed = verify_findings(
        (f,), {"web/src/run.ts": "const ok = a._probe(a.paths[0]);\n",
               _LEGS_PATH: _legs()},
    )
    assert kept == (f,)
    assert killed == ()


# --- redaction_artifact: a finding built on Grug's own input redaction.
# The env-secret pattern rewrote a test lambda's `api_key: fake_achievements`
# to `api_key: [REDACTED:env-secret]`, and Elder posted two high findings
# (a NameError, and "str has no .get") against a test that passes. ---------

_TEST_PATH = "tests/test_achievements.py"
_TEST_SOURCE = (
    "from unittest import mock\n"
    "\n"
    "fake_achievements = {1: ['a']}\n"
    "\n"
    "def test_sync():\n"
    "    client = mock.Mock()\n"
    "    client.side_effect = lambda steam_id, app_id, api_key: fake_achievements.get(app_id, [])\n"
    "    assert client(1, 1, 'k') == ['a']\n"
)
_TEST_LINE = 7


def _redaction_finding(**kw) -> Finding:
    base = {
        "file": _TEST_PATH, "line": _TEST_LINE,
        "rule_name": "test-fidelity",
        "message": (
            "`[REDACTED:env-secret].get(app_id, [])` calls .get on a str, "
            "so the side_effect raises AttributeError"
        ),
    }
    base.update(kw)
    return _finding(**base)


def test_finding_built_on_the_redaction_placeholder_is_killed():
    f = _redaction_finding()
    kept, killed = verify_findings((f,), {_TEST_PATH: _TEST_SOURCE})
    assert kept == ()
    assert [k.reason for k in killed] == ["redaction_artifact"]
    assert killed[0].finding is f


def test_secret_class_finding_citing_a_placeholder_survives():
    f = _redaction_finding(
        rule_name="secret-in-log-or-trace",
        message="`[REDACTED:github-pat]` is written to the trace output",
    )
    kept, killed = verify_findings((f,), {_TEST_PATH: _TEST_SOURCE})
    assert kept == (f,)
    assert killed == ()


def test_placeholder_that_really_is_in_the_head_file_survives():
    """The code itself carries the placeholder text: not our artifact."""
    source = _TEST_SOURCE.replace(
        "fake_achievements.get(app_id, [])", "'[REDACTED:env-secret]'.get(app_id, [])",
    )
    f = _redaction_finding()
    kept, killed = verify_findings((f,), {_TEST_PATH: source})
    assert kept == (f,)
    assert killed == ()


@pytest.mark.parametrize("line", [
    # a quoted literal is a real secret, whatever the rule says
    "    client.side_effect = lambda steam_id, app_id, api_key='hunter2222xy': None\n",
    # a key=value inside a string is a real secret too
    "    client.side_effect = 'password=hunter2222xy'\n",
    # nothing near the anchor matches the redaction pattern at all
    "    client.side_effect = lambda steam_id, app_id, key: fake.get(app_id, [])\n",
])
def test_placeholder_over_a_literal_or_unmatched_line_survives(line):
    source = _TEST_SOURCE.splitlines(keepends=True)
    source[_TEST_LINE - 1] = line
    f = _redaction_finding()
    kept, killed = verify_findings((f,), {_TEST_PATH: "".join(source)})
    assert kept == (f,)
    assert killed == ()


# --- quoted_code_absent (#1957): Elder posted a critical secret-in-log marking
# saying `subprocess.run` echoes `f'key={key}'`, on a file with no
# subprocess.run call, no such f-string and no key at all. -----------------

_ABSENT_PATH = "services/webhook/report.py"
_ABSENT_SOURCE = (
    "import json\n"
    "\n"
    "\n"
    "def render(rows):\n"
    "    body = json.dumps(rows, sort_keys=True)\n"
    "    return body.encode()\n"
)


def _absent_finding(**kw) -> Finding:
    base = {
        "file": _ABSENT_PATH, "line": 5, "severity": "critical",
        "rule_name": "secret-in-log-or-trace",
        "message": (
            "`subprocess.run` echoes `f'key={key}'` into its captured output, "
            "so the key lands in the job log"
        ),
    }
    base.update(kw)
    return _finding(**base)


def test_a_claim_quoting_only_code_the_file_lacks_is_killed():
    f = _absent_finding()
    kept, killed = verify_findings((f,), {_ABSENT_PATH: _ABSENT_SOURCE})
    assert kept == ()
    assert [k.reason for k in killed] == ["quoted_code_absent"]


def test_one_exact_quote_present_keeps_the_finding():
    # A paraphrase next to one real quote is a real finding.
    f = _absent_finding(message="`json.dumps(rows, sort_keys=True)` echoes `f'key={key}'` into the log")
    kept, killed = verify_findings((f,), {_ABSENT_PATH: _ABSENT_SOURCE})
    assert kept == (f,)
    assert killed == ()


def test_an_abbreviated_quote_of_real_code_keeps_the_finding():
    # Elder shortens calls: `json.dumps(...)` and `body.encode()` name code
    # that is there, with its arguments left out.
    for message in ("`json.dumps(...)` sorts keys the caller did not ask for",
                    "`body.encode()` uses the default codec"):
        f = _absent_finding(message=message)
        kept, _killed = verify_findings((f,), {_ABSENT_PATH: _ABSENT_SOURCE})
        assert kept == (f,), message


def test_bare_words_and_paths_are_no_evidence_either_way():
    for message in ("`render` hides a `KeyError` from callers",
                    "see `services/webhook/other.py` and `helpers.py`"):
        f = _absent_finding(message=message)
        kept, killed = verify_findings((f,), {_ABSENT_PATH: _ABSENT_SOURCE})
        assert kept == (f,), message
        assert killed == ()


def test_a_message_with_no_backticks_is_kept():
    f = _absent_finding(message="the key is echoed into the log by a subprocess call")
    kept, _killed = verify_findings((f,), {_ABSENT_PATH: _ABSENT_SOURCE})
    assert kept == (f,)


def test_a_prose_file_is_out_of_scope():
    f = _absent_finding(file="docs/RUNBOOK.md", rule_name="claim-drift")
    kept, _killed = verify_findings((f,), {"docs/RUNBOOK.md": "# Runbook\n\nNothing here.\n"})
    assert kept == (f,)


def test_a_redaction_placeholder_span_is_no_evidence():
    f = _absent_finding(message="`[REDACTED:env-secret].get(key)` leaks into the log")
    kept, _killed = verify_findings((f,), {_ABSENT_PATH: _ABSENT_SOURCE})
    assert kept == (f,)


def test_a_rule_outside_the_presence_claims_is_out_of_scope():
    # A missing-pagination or cross-file claim legitimately quotes code the
    # anchored file lacks.
    f = _absent_finding(rule_name="missing-pagination",
                        message="the loop reads one page and ignores `rel=\"next\"`")
    kept, _killed = verify_findings((f,), {_ABSENT_PATH: _ABSENT_SOURCE})
    assert kept == (f,)


def test_a_claim_about_removed_code_is_kept():
    # The head file rightly lacks what the diff took out.
    f = _absent_finding(rule_name="weakened-test",
                        message="this diff removes the `if not token: raise ValueError()` guard")
    kept, _killed = verify_findings((f,), {_ABSENT_PATH: _ABSENT_SOURCE})
    assert kept == (f,)


def test_no_fetched_source_keeps_the_finding():
    f = _absent_finding()
    kept, killed = verify_findings((f,), {})
    assert kept == (f,)
    assert killed == ()


# --- asserted text the diff adds (#1975) -------------------------------------

_BRIEF_TEST = '''import unittest


class FamilyDirectors(unittest.TestCase):
    FAMILIES = ("grug", "jug")

    def test_every_director_owns_the_fix(self):
        shipped = read("kustomization.yaml")
        for family in self.FAMILIES:
            brief = read(f"agents/family-{family}.md")
            self.assertIn(f"- fleet/agents/family-{family}.md", shipped)
            self.assertIn("Fix it yourself.", brief)
            self.assertIn(f"SWEEP family-{family} ", brief)
            self.assertIn(f"family='{family.capitalize()}'", brief)
'''

_BRIEF_ADDED = (
    "- fleet/agents/family-grug.md",
    "Fix it yourself.",
    "1. Plan: select from intent WHERE family='Grug'.",
    "SWEEP family-grug <UTC time>: members N, stuck N.",
)

_BRIEF_TEST_PATH = "fleet/tests/test_fleet.py"

# The two live messages, both anchored above the assertion they quote.
_SWEEP_CLAIM = (
    "Line 9 asserts a SWEEP line of the form 'SWEEP family-grug ' with "
    "trailing space. Nothing in the diff produces or supports this expected "
    "value."
)
_FAMILY_CLAIM = (
    "Grug see the test speak in Grug's own name but the brief never claims "
    "it. Line 8 asserts 'family=Grug' capitalized. Nothing in the diff "
    "produces it."
)


def _added_hunk(path: str, *lines: str) -> DiffHunk:
    body = f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{x}\n" for x in lines)
    return DiffHunk(
        file_path=path, new_start=1,
        new_lines=frozenset(range(1, len(lines) + 1)), body=body,
    )


def _brief_claim(line: int = 9, message: str = _SWEEP_CLAIM, **kw) -> Finding:
    base = dict(
        file=_BRIEF_TEST_PATH, line=line, severity="medium",
        rule_name="unsupported-claim", message=message,
    )
    base.update(kw)
    return _finding(**base)


def _verify_brief(finding, source=_BRIEF_TEST, path="fleet/agents/family-grug.md",
                  lines=_BRIEF_ADDED):
    hunks = (_added_hunk(path, *lines),) if lines else ()
    return verify_findings((finding,), {finding.file: source}, hunks=hunks)


@pytest.mark.parametrize("line,message", [(9, _SWEEP_CLAIM), (8, _FAMILY_CLAIM)])
def test_asserted_text_the_diff_adds_kills_the_unsupported_claim(line, message):
    kept, killed = _verify_brief(_brief_claim(line, message))
    assert kept == ()
    assert [k.reason for k in killed] == ["asserted_text_added"]


def test_a_plain_containment_assert_is_read_too():
    source = 'def test_brief():\n    assert "Fix it yourself." in brief()\n'
    _, killed = _verify_brief(_brief_claim(2), source=source)
    assert [k.reason for k in killed] == ["asserted_text_added"]


@pytest.mark.parametrize("lines", [_BRIEF_ADDED[:-1], ()])
def test_an_expected_string_the_diff_never_adds_keeps_the_claim(lines):
    kept, killed = _verify_brief(_brief_claim(), lines=lines)
    assert len(kept) == 1 and killed == ()


def test_text_added_only_to_a_test_file_is_no_support():
    kept, _ = _verify_brief(_brief_claim(), path="fleet/tests/test_other.py")
    assert len(kept) == 1


@pytest.mark.parametrize("extra", [
    "self.assertEqual(brief.count('x'), 2)",
    "self.assertNotIn('retired director', brief)",
    "self.assertIn(EXPECTED, brief)",
    'self.assertIn(f"SWEEP {family!r} trailing", brief)',
    "self.assertIn('ok', brief)",
    "assert count == 2",
])
def test_any_other_assertion_in_the_test_keeps_the_claim(extra):
    kept, _ = _verify_brief(_brief_claim(), source=f"{_BRIEF_TEST}            {extra}\n")
    assert len(kept) == 1


@pytest.mark.parametrize("finding", [
    _brief_claim(message="The docstring promises a retry this test never runs."),
    _brief_claim(rule_name="insufficient-assertion"),
    _brief_claim(file="fleet/director.py"),
    _brief_claim(line=5),  # outside any test function
])
def test_other_markings_are_left_alone(finding):
    kept, _ = _verify_brief(finding)
    assert len(kept) == 1


# --- unresolved-symbol downgrade (grug#2040): the live finding in a private tracker
# named `paces_by_engine(c)` and a ledger key `pace_by_engine` that exist
# nowhere in the head or base tree. It also named the real, resolving
# `scale_spec(c, paces)` as context, anchored on unrelated code, and suggested
# a call to the absent function. It still publishes, as a non-blocking note. --

_INCIDENT_PATH = "path/to/herd-worker"
_INCIDENT_HEAD = (
    "def model_is_private(model):\n"
    "    return model.startswith('spark/')\n"
)
_INCIDENT_CONTEXT_PATH = "path/to/lead"
_INCIDENT_CONTEXT = (
    "def scale_spec(c, paces):\n"
    "    return paces, c\n"
)

_UNRESOLVED_PATH = "services/lead/lead.py"
_UNRESOLVED_HEAD = (
    "def home(root):\n"
    "    root.mkdir(parents=True, exist_ok=True)\n"
    "    return root\n"
)


def _incident_finding(**kw) -> Finding:
    base = dict(
        file=_INCIDENT_PATH,
        line=1187,
        severity="high",
        rule_name="mock-vs-real-divergence",
        message=(
            "Grug see a guard that keys on a name the real ledger never writes. "
            "`scale_spec(c, paces)` calls `paces_by_engine(c)` and expects a "
            "dict keyed by engine name, but the ledger emits `pace_by_engine` "
            "under key `pace_by_engine`, not `paces`. Rename the ledger key or "
            "the read so both sides name the same stone."
        ),
    )
    base.update(kw)
    return _finding(**base)


def _unresolved_finding(**kw) -> Finding:
    base = dict(
        file=_UNRESOLVED_PATH,
        line=2,
        severity="high",
        rule_name="mock-vs-real-divergence",
        message=(
            "`paces_by_engine(c)` diverges from the mock, whose ledger key "
            "`pace_by_engine` is never written. Call `pace_by_engine(c)` here."
        ),
    )
    base.update(kw)
    return _finding(**base)


def test_the_infra_9591_finding_is_downgraded_despite_resolving_context():
    f = _incident_finding()
    kept, downgraded = downgrade_unresolved_symbols(
        (f,),
        {_INCIDENT_PATH: _INCIDENT_HEAD, _INCIDENT_CONTEXT_PATH: _INCIDENT_CONTEXT},
    )
    assert len(kept) == 1
    assert kept[0].severity == "low"
    assert "Downgraded" in kept[0].message
    assert downgraded[0].names == ("paces_by_engine",)
    assert downgraded[0].finding is f


def test_a_blocking_finding_naming_only_absent_symbols_is_downgraded():
    f = _unresolved_finding()
    kept, downgraded = downgrade_unresolved_symbols(
        (f,), {_UNRESOLVED_PATH: _UNRESOLVED_HEAD},
    )
    assert len(kept) == 1
    assert kept[0].severity == "low"
    assert "Downgraded" in kept[0].message
    assert downgraded[0].names == ("paces_by_engine", "pace_by_engine")
    assert downgraded[0].finding is f


def test_a_cross_file_symbol_resolving_without_local_grounding_is_kept():
    f = _incident_finding(message="`scale_spec(c, paces)` keys the wrong dict")
    kept, downgraded = downgrade_unresolved_symbols(
        (f,),
        {_INCIDENT_PATH: _INCIDENT_HEAD, _INCIDENT_CONTEXT_PATH: _INCIDENT_CONTEXT},
    )
    assert kept == (f,)
    assert downgraded == ()


def test_a_named_symbol_the_head_file_has_keeps_the_finding():
    f = _unresolved_finding(message="`home(root)` is called twice")
    kept, downgraded = downgrade_unresolved_symbols(
        (f,), {_UNRESOLVED_PATH: _UNRESOLVED_HEAD},
    )
    assert kept == (f,)
    assert downgraded == ()


def test_a_symbol_only_the_base_file_has_still_resolves():
    f = _unresolved_finding(message="`legacy_home()` was the old entry point")
    kept, downgraded = downgrade_unresolved_symbols(
        (f,), {_UNRESOLVED_PATH: _UNRESOLVED_HEAD},
        {_UNRESOLVED_PATH: "def legacy_home():\n    return None\n"},
    )
    assert kept == (f,)
    assert downgraded == ()


def test_one_resolving_symbol_keeps_the_finding():
    f = _unresolved_finding(message="`paces_by_engine(c)` bypasses `home(root)`")
    kept, downgraded = downgrade_unresolved_symbols(
        (f,), {_UNRESOLVED_PATH: _UNRESOLVED_HEAD},
    )
    assert kept == (f,)
    assert downgraded == ()


def test_a_low_severity_finding_is_left_alone():
    f = _unresolved_finding(severity="low")
    kept, downgraded = downgrade_unresolved_symbols(
        (f,), {_UNRESOLVED_PATH: _UNRESOLVED_HEAD},
    )
    assert kept == (f,)
    assert downgraded == ()


def test_a_prose_file_is_out_of_scope_for_unresolved_symbols():
    f = _unresolved_finding(file="docs/RUNBOOK.md")
    kept, downgraded = downgrade_unresolved_symbols(
        (f,), {"docs/RUNBOOK.md": "# Runbook\n\nNothing here.\n"},
    )
    assert kept == (f,)
    assert downgraded == ()


def test_a_file_with_no_head_text_is_not_judged():
    f = _unresolved_finding()
    kept, downgraded = downgrade_unresolved_symbols((f,), {})
    assert kept == (f,)
    assert downgraded == ()


# --- grug#2179: a helper copied from a past finding ---------------------------
#
# Shape of the 2026-12-13 instance: a blocking race-condition finding copied
# from another pull request's accepted finding. It names one private helper
# the head does not hold, as a bare backticked name, beside plain words
# (`once`, `claim`, `done`) the anchored file does use.

_ECHO_PATH = "tools/preflight.py"
_ECHO_HEAD = (
    "import os\n"
    "\n"
    "def once(claim, done):\n"
    "    # claim the work once, then mark it done\n"
    "    fd = os.open(claim, os.O_CREAT | os.O_EXCL)\n"
    "    os.close(fd)\n"
    "    return done\n"
)
_ECHO_MESSAGE = (
    "Grug see two hunters claim the same stone at once. `once` creates the "
    "claim with O_EXCL; when `FileExistsError` it waits for the done file. "
    "But on line 6 `_await_marker` reads `claim` and `done` without holding "
    "any lock, so a second caller returns a verdict it never produced."
)


def _echo_finding(**kw) -> Finding:
    base = dict(
        file=_ECHO_PATH, line=6, severity="high", rule_name="race-condition",
        message=_ECHO_MESSAGE,
    )
    base.update(kw)
    return _finding(**base)


def test_a_finding_naming_an_absent_private_function_is_not_blocking():
    f = _echo_finding()
    kept, downgraded = downgrade_unresolved_symbols((f,), {_ECHO_PATH: _ECHO_HEAD})
    assert kept[0].severity not in ("high", "critical")
    assert "Downgraded" in kept[0].message
    assert downgraded[0].names == ("_await_marker",)


def test_an_absent_snake_case_function_is_not_blocking():
    f = _echo_finding(message=_ECHO_MESSAGE.replace("_await_marker", "wait_for_marker"))
    kept, downgraded = downgrade_unresolved_symbols((f,), {_ECHO_PATH: _ECHO_HEAD})
    assert kept[0].severity == "low"
    assert downgraded[0].names == ("wait_for_marker",)


def test_a_bare_private_name_the_head_file_holds_keeps_the_finding():
    head = _ECHO_HEAD + "\n\ndef _await_marker(claim, done):\n    return done\n"
    f = _echo_finding()
    kept, downgraded = downgrade_unresolved_symbols((f,), {_ECHO_PATH: head})
    assert kept == (f,)
    assert downgraded == ()


def test_an_absence_claim_security_finding_stays_blocking():
    f = _echo_finding(
        rule_name="unvalidated-external-input", category="security",
        message="`validate_input` is missing, so the endpoint accepts raw input.",
    )
    kept, downgraded = downgrade_unresolved_symbols((f,), {_ECHO_PATH: _ECHO_HEAD})
    assert kept == (f,)
    assert downgraded == ()


def test_a_security_finding_is_never_demoted_on_a_bare_name_alone():
    f = _echo_finding(
        rule_name="auth-bypass", category="security",
        message="`check_token_scope` accepts any token, so a read key can write.",
    )
    kept, downgraded = downgrade_unresolved_symbols((f,), {_ECHO_PATH: _ECHO_HEAD})
    assert kept == (f,)
    assert downgraded == ()


@pytest.mark.parametrize("message", [
    "`validate_input` is missing, so the endpoint accepts raw input.",
    "Add `verify_signature` before the body is trusted.",
    "The handler should call `verify_signature` first.",
    "`verify_signature` is not defined anywhere in the module.",
    "`validate_input` lacks a caller, so raw input passes.",
    "`validate_input` misses the lock on the shared map.",
    "`validate_input` needs a guard before the write.",
    "`validate_input` suggests adding a retry here.",
])
def test_a_name_the_finding_says_is_absent_or_proposes_is_kept(message):
    f = _echo_finding(rule_name="missing-error-handling", message=message)
    kept, downgraded = downgrade_unresolved_symbols((f,), {_ECHO_PATH: _ECHO_HEAD})
    assert kept == (f,)
    assert downgraded == ()


def test_plain_words_and_stdlib_names_alone_are_still_not_judged():
    message = "`once` races: `FileExistsError` is caught but `done` is read unlocked."
    f = _echo_finding(message=message)
    kept, downgraded = downgrade_unresolved_symbols((f,), {_ECHO_PATH: _ECHO_HEAD})
    assert kept == (f,)
    assert downgraded == ()


# --- unreviewed_path_claim (#2061): a missing hunk for a withheld path ------
#
# Live instance (#2059): the body described an edit to a single-line JSON
# file Elder withheld as oversized, and Elder reported an unsupported-claim
# saying the diff had no hunk for it. The hunk existed; Elder never read it.

_WITHHELD = "tests/fixtures/pr_903581e4.json"
_READ_PATH = "services/api/parser.py"
_NO_HUNK_CLAIM = (
    f"The PR body says `{_WITHHELD}` was updated, but the diff has no hunk "
    "for that file, so the claim is unsupported."
)


def _withheld_claim(message: str = _NO_HUNK_CLAIM, **kw) -> Finding:
    base = dict(
        file=_READ_PATH, line=3, severity="medium",
        rule_name="unsupported-claim", message=message,
    )
    base.update(kw)
    return _finding(**base)


def _verify_withheld(finding, *, unreviewed=(_WITHHELD,)):
    hunks = (_added_hunk(_READ_PATH, "a = 1", "b = 2", "c = 3"),)
    return verify_findings(
        (finding,), {_READ_PATH: "a = 1\nb = 2\nc = 3\n"}, hunks=hunks,
        unreviewed_paths=tuple(unreviewed),
    )


@pytest.mark.parametrize("message", [
    _NO_HUNK_CLAIM,
    f"Nothing in the diff changes `{_WITHHELD}`, which the description claims.",
    f"The description cites {_WITHHELD}, which is not in the diff.",
    f"No change to `{_WITHHELD}` appears in the diff.",
    # Live shape (#2059): the finding named the bare file name.
    "The PR body describes a change to `pr_903581e4.json` but the diff has no hunk for it.",
])
def test_a_missing_hunk_claim_about_a_withheld_path_is_killed(message):
    kept, killed = _verify_withheld(_withheld_claim(message))
    assert kept == ()
    assert [k.reason for k in killed] == ["unreviewed_path_claim"]
    assert killed[0].detail == _WITHHELD


def test_a_claim_anchored_in_a_withheld_file_is_killed():
    f = _withheld_claim("This file has no matching hunk in the diff.", file=_WITHHELD)
    kept, killed = _verify_withheld(f)
    assert kept == ()
    assert [k.reason for k in killed] == ["unreviewed_path_claim"]


@pytest.mark.parametrize("finding,unreviewed", [
    # Another rule is never touched.
    (_withheld_claim(rule_name="doc-claim-drift"), (_WITHHELD,)),
    # The path was read, so a missing hunk would be a real gap.
    (_withheld_claim(), ()),
    (_withheld_claim(), ("other/file.json",)),
    # Missing-hunk wording must be present.
    (_withheld_claim(f"`{_WITHHELD}` is described as sorted, but the value is not."),
     (_WITHHELD,)),
    # A reviewed path named too: the claim may be about that one.
    (_withheld_claim(
        f"The body claims `{_WITHHELD}` and `{_READ_PATH}` changed, but the "
        "diff has no hunk for either."), (_WITHHELD,)),
    # A reviewed path is the anchor and no withheld path is named.
    (_withheld_claim("The body claims a retry but the diff has no hunk for it."),
     (_WITHHELD,)),
    # A path that only shares a prefix is not the withheld path.
    (_withheld_claim(f"The diff has no hunk for `{_WITHHELD}.bak`."), (_WITHHELD,)),
])
def test_near_misses_keep_the_claim(finding, unreviewed):
    kept, killed = _verify_withheld(finding, unreviewed=unreviewed)
    assert kept == (finding,)
    assert killed == ()


def test_without_unreviewed_paths_the_kill_never_fires():
    f = _withheld_claim()
    kept, killed = verify_findings((f,), {}, hunks=())
    assert kept == (f,) and killed == ()
