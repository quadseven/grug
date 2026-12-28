"""Tests for committed-secret detection (#436, ADR-0007 Track 1 slice 2).

Pure, file-type-agnostic detection over added diff lines (CI-safe, no network)
plus two dispatch integration tests proving (a) a real leaked secret the judge
KEEPS publishes via the existing path, and (b) a known docs example the judge
SUPPRESSES is not published. No raw secret value is ever echoed into a finding
(the no-echo invariant).
"""

from __future__ import annotations

import random
import string
from unittest.mock import MagicMock, patch

from llm_client import Backend, FindingJudgement, LlmReviewResponse
from personas.guard import dispatch as guard_dispatch  # security dispatch moved to Guard (#466)
from personas.code_reviewer import secret_scan
from personas.code_reviewer.diff_parser import parse_diff
from personas.code_reviewer.secret_scan import EXPOSED_SECRET, scan_secrets

# A fake AWS access key id (canonical docs EXAMPLE shape) and a fake GitHub
# token - both are recognizable formats but NOT live credentials.
_AWS_KEY = "AKIAIOSFODNN7EXAMPLE"
_GH_TOKEN = "ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
_HIGH_ENTROPY = "aB3xY7kL9mNp2qR5sT8u"  # 20 chars, mixed -> clears the entropy gate


def _hunks(diff):
    return parse_diff(diff)


def _diff(path, *added):
    body = "".join(f"+{line}\n" for line in added)
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n+++ b/{path}\n"
        f"@@ -0,0 +1,{len(added)} @@\n"
        f"{body}"
    )


# --- provider-pattern recall (any file type) -------------------------------


def test_flags_aws_key_in_env_file():
    cands = scan_secrets(_hunks(_diff(".env", f"AWS_SECRET_ACCESS_KEY={_AWS_KEY}")))
    assert len(cands) == 1
    assert cands[0].vuln_class == EXPOSED_SECRET
    assert cands[0].file == ".env" and cands[0].line == 1


def test_flags_github_token_in_yaml():
    cands = scan_secrets(_hunks(_diff("config.yaml", f"  token: {_GH_TOKEN}")))
    assert len(cands) == 1 and cands[0].vuln_class == EXPOSED_SECRET


def test_flags_pem_private_key_header():
    cands = scan_secrets(_hunks(_diff("id_rsa", "-----BEGIN RSA PRIVATE KEY-----")))
    assert len(cands) == 1 and cands[0].vuln_class == EXPOSED_SECRET


# --- generic high-entropy assignment ---------------------------------------


def test_flags_generic_high_entropy_assignment():
    cands = scan_secrets(_hunks(_diff("app.js", f'const api_key = "{_HIGH_ENTROPY}";')))
    assert len(cands) == 1 and cands[0].vuln_class == EXPOSED_SECRET


def test_flags_generic_yaml_colon_bare_value():
    # The generic rule's `:` separator + bare (unquoted) value branch - distinct
    # from the `=`/quoted path and from provider patterns (the value is not a
    # provider format, so it exercises _GENERIC_RE, not a short-circuit).
    cands = scan_secrets(_hunks(_diff("settings.yaml", f"app_token: {_HIGH_ENTROPY}")))
    assert len(cands) == 1 and cands[0].vuln_class == EXPOSED_SECRET


def test_ignores_low_entropy_placeholder():
    # len < 16 placeholder AND a 16-char low-entropy value: neither is flagged
    # (the judge never even sees them - the detector's entropy/len gate drops
    # them so a docs snippet with `api_key = "your-key-here"` is silent).
    diff = _diff(
        "README.md",
        'api_key = "your-key-here"',
        'secret = "passwordpassword"',
    )
    assert scan_secrets(_hunks(diff)) == ()


def test_non_secret_assignment_ignored():
    # A high-entropy value with a NON-secret key name is not a generic hit.
    assert scan_secrets(_hunks(_diff("app.py", f'username = "{_HIGH_ENTROPY}"'))) == ()


def test_runtime_secret_references_are_not_committed_secret_values():
    diff = _diff(
        "app.swift",
        "guard let transactionToken = credentials?.token, !Task.isCancelled else {",
        "let token = credentials.token",
        "authToken = fetch_context()",
        "apiKey = process.env.API_KEY",
        "clientSecret = config.clientSecret",
        "password = os.environ['DB_PASSWORD']",
        "registryPassword = $REGISTRY_PASSWORD",
        "secret = f.read().strip()",
    )
    assert scan_secrets(_hunks(diff)) == ()


def test_multiline_lambda_call_is_not_a_committed_token():
    diff = _diff(
        "dispatch.py",
        "lambda token: _fetch_pr_diff_with_scope(",
        "lambda token: _fetch_current_review_snapshot(",
    )
    assert scan_secrets(_hunks(diff)) == ()


def test_quoted_secret_punctuation_is_literal_material():
    value = "Ab3$Cd4?Ef5(Gh6)Ij7"
    cands = scan_secrets(_hunks(_diff("config.py", f'api_key = "{value}"')))
    assert len(cands) == 1
    assert value not in cands[0].snippet


def test_bare_secret_punctuation_is_literal_material():
    value = "Ab3$Cd4?Ef5(Gh6)Ij7"
    cands = scan_secrets(_hunks(_diff("settings.yaml", f"api_key: {value}")))
    assert len(cands) == 1
    assert value not in cands[0].snippet


def test_quoted_whole_value_runtime_references_are_not_literals():
    diff = _diff(
        "config.txt",
        'registryPassword = "$REGISTRY_PASSWORD"',
        'password = "${DB_PASSWORD}"',
        'authToken = "$env:AUTH_TOKEN"',
        'clientSecret = "${{ secrets.CLIENT_SECRET }}"',
        'token = "\\(credentials.token)"',
    )
    assert scan_secrets(_hunks(diff)) == ()


def test_a_call_through_a_module_that_goes_on_is_not_a_committed_token():
    for line in ("    fetch = lambda token: github_app_auth.installation_repositories(",
                 "    token = clients?.vault.read_secret("):
        assert _scan("services/webhook/silent_repos.py", line) == ()


def test_a_random_value_that_ends_like_a_dotted_call_is_still_reported():
    # Each one is a valid chain of names, so only its look tells it from code.
    # Assembled here, so no line of this file holds a token-like literal.
    for parts in (("aKqTz", "Lm2Xw9Rt4vBn6"), ("aKqTzPw", "LmXwRtvBnHjKs"), ("akqtz", "lm2xw9rt4vbn6")):
        value = ".".join(parts) + "("
        assert _scan("services/webhook/silent_repos.py", f"token = {value}"), value


def test_random_values_that_end_like_a_dotted_call_are_all_reported():
    rng = random.Random(7)
    for alphabet in (string.ascii_lowercase, string.ascii_letters, string.ascii_letters + string.digits):
        for _ in range(300):
            parts = (rng.choice(string.ascii_lowercase) + "".join(rng.choices(alphabet, k=n - 1)) for n in (10, 16))
            value = ".".join(parts) + "("
            assert _scan("services/webhook/silent_repos.py", f"token = {value}"), value


def test_an_unquoted_random_value_in_the_form_of_names_is_reported():
    """A share, not every one: a few random strings look like names."""
    rng, signs = random.Random(7), string.ascii_letters + string.digits
    for form in ("{}.{}", "{}{}(", "{}.{}("):
        values = [
            form.format(*("k" + "".join(rng.choices(signs, k=n)) for n in (9, 23))) for _ in range(300)
        ]
        found = [v for v in values if _scan("deploy/values.yaml", f"token: {v}")]
        assert len(found) >= 270, form


def test_a_long_name_with_a_digit_is_not_a_random_value():
    for value in ("settings.oauth2_refresh_token", "getOauth2AccessToken(", "createHmacSha256Key(",
                  "secrets.PROD_API_TOKEN_V2", "config.base64UrlEncodedToken", "client.x509CertSha256"):
        assert _scan("web/src/lib/session.ts", f"token: {value}") == (), value


def test_chained_subscript_and_call_runtime_expressions_are_not_literals():
    """Chains with MORE than one call/subscript segment (`config["a"]["b"]`,
    `credential_provider()[0]`) must be recognized as runtime references too,
    not just a single-anchor member/call/subscript access."""
    diff = _diff(
        "app.py",
        'token = config["credentials"]["token"]',
        "apiKey = credential_provider()[0]",
        'secret = get_creds()["secret"].strip()',
    )
    assert scan_secrets(_hunks(diff)) == ()


def test_powershell_env_reference_is_case_insensitive():
    diff = _diff(
        "deploy.ps1",
        'authToken = "$Env:AUTH_TOKEN"',
        'apiKey = "$ENV:API_KEY"',
    )
    assert scan_secrets(_hunks(diff)) == ()


def test_filtered_reference_does_not_hide_later_literal_on_same_line():
    line = f'token = credentials.token; api_key = "{_HIGH_ENTROPY}"'
    cands = scan_secrets(_hunks(_diff("app.py", line)))
    assert len(cands) == 1
    assert "api_key" in cands[0].snippet


def test_reports_each_generic_literal_on_same_line():
    other = "Zx8Cv6Bn4Mm2Qq9Ww7Ee"
    line = f'api_key = "{_HIGH_ENTROPY}"; client_secret = "{other}"'
    cands = scan_secrets(_hunks(_diff("app.py", line)))
    assert len(cands) == 2
    assert {"api_key", "client_secret"} == {
        "api_key" if "api_key" in candidate.snippet else "client_secret"
        for candidate in cands
    }


# --- diff-scoping + dedup + cap --------------------------------------------


def test_ignores_removed_and_context_lines():
    diff = (
        "diff --git a/.env b/.env\n--- a/.env\n+++ b/.env\n"
        "@@ -1,2 +1,2 @@\n"
        f"-OLD={_AWS_KEY}\n"          # removed -> not introduced
        f" CONTEXT={_GH_TOKEN}\n"     # context -> not introduced
        "+NEW=plainvalue\n"
    )
    assert scan_secrets(_hunks(diff)) == ()


def test_skips_oversized_line():
    # A real token buried in a 4 KB+ minified blob is skipped (ReDoS/cost bound).
    giant = "x" * (secret_scan._MAX_LINE_LEN + 1) + _AWS_KEY
    assert scan_secrets(_hunks(_diff("bundle.min.js", giant))) == ()


def test_aggregate_scan_budget_stops():
    # Past _MAX_SCAN_BYTES of added text, scanning stops - a real token on a line
    # beyond the budget is not found (aggregate work bound, mirrors SAST).
    filler = [f"comment line {i} " + "x" * 200 for i in range(secret_scan._MAX_SCAN_BYTES // 200 + 50)]
    added = [*filler, f"LEAK={_AWS_KEY}"]  # token is past the byte budget
    assert scan_secrets(_hunks(_diff("big.txt", *added))) == ()


def test_pathological_line_is_linear_time():
    # A 4095-char near-miss of the generic key regex (no `=`) must NOT backtrack
    # super-linearly. Bounded windows keep it linear; this returns fast.
    import time
    line = "apikey" + "a" * 4000  # matches the key class, never reaches `:=`
    start = time.monotonic()
    assert scan_secrets(_hunks(_diff("x.txt", line))) == ()
    assert time.monotonic() - start < 1.0


def test_line_number_anchored_after_context_lines():
    # A secret added after N context lines in a hunk that does NOT start at line
    # 1 must anchor to its true new-side line number (the `lineno += 1` on the
    # context-line branch). Every other test's hunk starts at line 1 with only
    # added lines, so this is the only guard against mis-anchoring real hunks.
    diff = (
        "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
        "@@ -10,4 +10,5 @@\n"
        " def f():\n"                                   # context -> new line 10
        "     x = 1\n"                                   # context -> new line 11
        f'+    api_key = "{_HIGH_ENTROPY}"\n'            # added   -> new line 12
        "     return x\n"                                # context -> new line 13
    )
    cands = scan_secrets(_hunks(diff))
    assert len(cands) == 1 and cands[0].line == 12


def test_dedups_same_secret_across_lines():
    # Same credential repeated in a file -> reported once (content-dedup, like
    # SCA; bounds judge cost).
    diff = _diff(".env", f"K1={_AWS_KEY}", f"K2={_AWS_KEY}")
    assert len(scan_secrets(_hunks(diff))) == 1


def test_dedups_same_generic_secret_across_different_keys():
    diff = _diff(
        "config.yaml",
        f"api_key: {_HIGH_ENTROPY}",
        f"client_secret: {_HIGH_ENTROPY}",
    )
    assert len(scan_secrets(_hunks(diff))) == 1


def test_distinct_secrets_sharing_mask_not_collapsed():
    # Two DIFFERENT credentials that mask to the same first4...last4 must both be
    # reported - dedup is on the exact value, not the lossy mask.
    a, b = "AKIABBBBBBBBBBBBWXYZ", "AKIACCCCCCCCCCCCWXYZ"  # both -> AKIA...WXYZ
    cands = scan_secrets(_hunks(_diff(".env", f"K1={a}", f"K2={b}")))
    assert len(cands) == 2


def test_caps_at_max_secrets():
    # Distinct tokens (unique 36-char suffix) so content-dedup does not collapse
    # them; the cap is what bounds the count.
    added = [f"KEY{i}=ghp_{i:036d}" for i in range(secret_scan._MAX_SECRETS + 25)]
    cands = scan_secrets(_hunks(_diff(".env", *added)))
    assert len(cands) == secret_scan._MAX_SECRETS


# --- no-echo invariant -----------------------------------------------------


def test_snippet_masks_secret_value():
    cands = scan_secrets(_hunks(_diff(".env", f"AWS_SECRET_ACCESS_KEY={_AWS_KEY}")))
    snippet = cands[0].snippet
    assert _AWS_KEY not in snippet  # the raw value is never echoed
    assert "AKIA" in snippet         # but a recognizable prefix survives for the judge


def test_generic_snippet_masks_value():
    cands = scan_secrets(_hunks(_diff("app.js", f'api_key = "{_HIGH_ENTROPY}";')))
    assert _HIGH_ENTROPY not in cands[0].snippet


# --- dispatch integration --------------------------------------------------


def _base_payload():
    return {
        "action": "opened", "installation": {"id": 11},
        "repository": {"id": 22, "name": "myrepo", "owner": {"login": "myorg"}},
        "pull_request": {"number": 7, "head": {"sha": "abcd1234"}},
    }


def _wire_common(monkeypatch, posted_check, posted_review):
    # Secret candidates are judged in the cluster only; the judge itself is
    # replaced by each test.
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://judge.test")
    monkeypatch.setattr(guard_dispatch, "with_install_token_retry", lambda iid, fn: fn("tok"))
    monkeypatch.setattr(guard_dispatch, "withdraw_approvals_awaiting_judge", lambda *a: 0)
    monkeypatch.setattr(guard_dispatch, "scan_candidates", lambda *a, **kw: ())
    monkeypatch.setattr(guard_dispatch, "scan_dependencies", lambda hunks: ())
    monkeypatch.setattr(guard_dispatch, "post_check_run", lambda t, o, r, result, external_id=None: posted_check.append(result) or {"id": 1})
    monkeypatch.setattr(guard_dispatch, "post_review", lambda t, o, r, *, pull_number, result, timeout=10.0: posted_review.append(result) or {"id": 2})


def test_dispatch_publishes_exposed_secret_finding(monkeypatch):
    """#436 AC: a real leaked secret the judge KEEPS publishes via the existing
    check-run + inline-review path."""
    posted_check, posted_review = [], []
    _wire_common(monkeypatch, posted_check, posted_review)
    monkeypatch.setattr(
        "personas.code_reviewer.sast.judge_findings",
        lambda *a, **kw: (FindingJudgement(finding_index=0, is_real_bug=True, reasoning="a live-looking AWS key committed to .env"),),
    )
    secret_diff = _diff(".env", f"AWS_SECRET_ACCESS_KEY={_AWS_KEY}")
    r = MagicMock(); r.status_code = 200; r.raise_for_status = MagicMock(); r.text = secret_diff
    with patch("httpx.get", return_value=r):
        guard_dispatch.dispatch_guard_review(_base_payload(), blocking=True)
    assert posted_review, "a review should be posted"
    inline = posted_review[0].comments
    assert any(c.path == ".env" and c.line == 1 for c in inline)
    assert _AWS_KEY not in inline[0].body  # no-echo invariant holds end-to-end
    assert posted_check[0].conclusion == "failure"  # blocking + high-severity secret


def test_dispatch_suppresses_example_secret(monkeypatch):
    """#436 AC2: a candidate the judge rejects (a docs example) is NOT published."""
    posted_check, posted_review = [], []
    _wire_common(monkeypatch, posted_check, posted_review)
    monkeypatch.setattr(
        "personas.code_reviewer.sast.judge_findings",
        lambda *a, **kw: (FindingJudgement(finding_index=0, is_real_bug=False, reasoning="canonical AWS docs EXAMPLE key, not a real credential"),),
    )
    secret_diff = _diff("README.md", f"export AWS_ACCESS_KEY_ID={_AWS_KEY}  # docs example")
    r = MagicMock(); r.status_code = 200; r.raise_for_status = MagicMock(); r.text = secret_diff
    with patch("httpx.get", return_value=r):
        guard_dispatch.dispatch_guard_review(_base_payload(), blocking=True)
    # judge suppressed the only candidate -> no inline secret finding published.
    # Unconditional: if suppression broke and a README.md finding leaked, this
    # fails regardless of what else was posted.
    assert posted_check and posted_check[0].conclusion != "failure"
    leaked = [c for c in (posted_review[0].comments if posted_review else []) if c.path == "README.md"]
    assert not leaked, "a judge-suppressed example secret must not be published"


def test_judge_reasoning_cannot_leak_secret(monkeypatch):
    """#436 no-echo (peer-review BLOCK fix): the judge sees full file content and
    could quote the raw secret in its reasoning, which is published verbatim for
    other classes. An exposed-secret finding must use a FIXED rationale, never
    the judge's free text."""
    posted_check, posted_review = [], []
    _wire_common(monkeypatch, posted_check, posted_review)
    monkeypatch.setattr(
        "personas.code_reviewer.sast.judge_findings",
        lambda *a, **kw: (FindingJudgement(finding_index=0, is_real_bug=True, reasoning=f"the key {_AWS_KEY} is live and reaches prod"),),
    )
    r = MagicMock(); r.status_code = 200; r.raise_for_status = MagicMock()
    r.text = _diff(".env", f"AWS_SECRET_ACCESS_KEY={_AWS_KEY}")
    with patch("httpx.get", return_value=r):
        guard_dispatch.dispatch_guard_review(_base_payload(), blocking=True)
    assert posted_review and posted_review[0].comments
    body = posted_review[0].comments[0].body
    assert _AWS_KEY not in body, "judge reasoning must not echo the raw secret"
    assert "rotate" in body.lower()  # the fixed rationale is used instead


def test_dispatch_bounds_candidates_to_judge_budget(monkeypatch):
    """#436 (peer-review BLOCK fix): a flood of candidates must NOT exceed the
    judge cap (which fail-closes to zero findings); dispatch truncates first."""
    from personas.code_reviewer.sast import Candidate

    posted_check, posted_review = [], []
    _wire_common(monkeypatch, posted_check, posted_review)
    flood = tuple(Candidate(EXPOSED_SECRET, ".env", i + 1, f"masked-{i}") for i in range(40))
    monkeypatch.setattr(guard_dispatch, "scan_secrets", lambda hunks: flood)
    captured = {}

    def _judge(reprs, *a, **kw):
        captured["n"] = len(reprs)
        return ()

    monkeypatch.setattr("personas.code_reviewer.sast.judge_findings", _judge)
    r = MagicMock(); r.status_code = 200; r.raise_for_status = MagicMock()
    r.text = _diff("app.py", "x = 1")
    with patch("httpx.get", return_value=r):
        guard_dispatch.dispatch_guard_review(_base_payload(), blocking=True)
    from llm_client import _JUDGE_MAX_FINDINGS
    assert captured.get("n", 0) <= _JUDGE_MAX_FINDINGS  # judge ran on a bounded set


def test_secret_candidates_survive_truncation(monkeypatch):
    """#436 (peer-review BLOCK fix): under a candidate flood, secret candidates
    (highest exploitability) are judged FIRST - they must not be the ones the
    budget truncation drops."""
    from personas.code_reviewer.sast import Candidate
    from llm_client import _JUDGE_MAX_FINDINGS

    posted_check, posted_review = [], []
    _wire_common(monkeypatch, posted_check, posted_review)
    sast_flood = tuple(Candidate("sql-injection", "a.py", i + 1, f"s{i}") for i in range(30))
    secrets = (
        Candidate(EXPOSED_SECRET, ".env", 1, "AWS access key id (value masked: AKIA...MPLE)"),
        Candidate(EXPOSED_SECRET, ".env", 2, "GitHub token (value masked: ghp_...0009)"),
    )
    monkeypatch.setattr(guard_dispatch, "scan_candidates", lambda *a, **kw: sast_flood)
    monkeypatch.setattr(guard_dispatch, "scan_secrets", lambda hunks: secrets)
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "personas.code_reviewer.sast.judge_findings",
        lambda reprs, *a, **kw: calls.append([r["rule_name"] for r in reprs]) or (),
    )
    r = MagicMock(); r.status_code = 200; r.raise_for_status = MagicMock()
    r.text = _diff("app.py", "x = 1")
    with patch("httpx.get", return_value=r):
        guard_dispatch.dispatch_guard_review(_base_payload(), blocking=True)
    assert all(len(classes) <= _JUDGE_MAX_FINDINGS for classes in calls)
    assert calls[0] == [EXPOSED_SECRET] * 2, "both secrets survived truncation"


def test_dispatch_survives_secret_scan_failure(monkeypatch):
    """#436 AC4 (no regression): the wiring's core promise - a scan_secrets
    exception is swallowed by the dispatch security-block guard and the core
    review still publishes."""
    posted_check, posted_review = [], []
    _wire_common(monkeypatch, posted_check, posted_review)

    def _boom(hunks):
        raise RuntimeError("secret scan exploded")

    monkeypatch.setattr(guard_dispatch, "scan_secrets", _boom)
    r = MagicMock(); r.status_code = 200; r.raise_for_status = MagicMock()
    r.text = _diff("app.py", "x = 1")
    with patch("httpx.get", return_value=r):
        guard_dispatch.dispatch_guard_review(_base_payload(), blocking=True)
    assert posted_check, "core review still publishes despite a scan failure"


# --- test fixtures: placeholders are not leaked secrets --------------------
# Live 2026-10-08: a test constant `TOKEN = "fake-token-for-tests-1234"` was
# published as a HIGH `exposed-secret` marking (and, separately, as ruff S105),
# which failed a PR's Elder check. Fake values in test files are everywhere.


def _scan(path, line):
    return scan_secrets(_hunks(_diff(path, line)))


def test_a_placeholder_assignment_in_a_test_file_is_not_a_secret():
    assert _scan("scratch/tests/test_smoke.py", 'TOKEN = "fake-token-for-tests-1234"') == ()
    assert _scan("pkg/test_auth.py", 'api_key = "dummy-api-key-for-the-mock-0001"') == ()
    assert _scan("pkg/auth_test.py", 'password = "example-password-value-xyz-99"') == ()
    assert _scan("pkg/conftest.py", 'SECRET = "placeholder-secret-value-0000"') == ()


def test_the_same_placeholder_outside_tests_is_still_a_candidate():
    """Non-test files keep today's behavior exactly (the judge decides)."""
    assert len(_scan("src/app.py", 'TOKEN = "fake-token-for-tests-1234"')) == 1


def test_a_random_looking_value_in_a_test_file_is_still_flagged():
    # ~5 bits/char, 40 chars, no placeholder word: a real key pasted into a test.
    # Assembled at runtime: a single 40-char literal like this one trips the
    # host's own push protection (it reads as an AWS secret key).
    real = "".join(["q7Zr2kLp9W", "xVb4NcM8yT", "f3HjD6sGa1", "UeR5oXi0Yt"])
    assert len(_scan("tests/test_live.py", f'API_KEY = "{real}"')) == 1


def test_provider_formats_are_flagged_in_test_files_too():
    """A recognizable credential format is real evidence wherever it lives."""
    assert len(_scan("tests/test_aws.py", f'KEY = "{_AWS_KEY}"')) == 1
    assert len(_scan("tests/test_gh.py", f'T = "{_GH_TOKEN}"')) == 1
    assert len(_scan("tests/test_pem.py", '"-----BEGIN RSA PRIVATE KEY-----"')) == 1


def test_test_file_detection_is_by_path_component_not_substring():
    assert len(_scan("src/contests/x.py", 'TOKEN = "fake-token-for-tests-1234"')) == 1
    assert len(_scan("src/latest.py", 'TOKEN = "fake-token-for-tests-1234"')) == 1


def test_added_line_starting_with_two_pluses_does_not_shift_later_line_numbers():
    """`++count;` is an added line. The scanner's private walk used to skip
    it as a file header, so every candidate after it was anchored one line
    too low and dropped by the hallucination filter (or posted on the
    wrong line). The walk is now the parser's own."""
    diff = (
        "diff --git a/a.js b/a.js\n--- a/a.js\n+++ b/a.js\n"
        "@@ -1,1 +1,3 @@\n let n;\n+++n;\n"
        f"+const token = \"{_GH_TOKEN}\";\n"
    )
    hunk = parse_diff(diff)[0]
    assert secret_scan._added_lines(hunk) == [
        (2, "++n;"), (3, f'const token = "{_GH_TOKEN}";'),
    ]
    found = scan_secrets((hunk,))
    assert [f.line for f in found] == [3]
