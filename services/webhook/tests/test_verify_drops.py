"""A check drops a finding only on proof, and the review says how many (#2338).

"Fix already present" used to compare the calls and attributes a suggestion
names with the flagged line. A fix that turns a comparison names the same
ones. The right findings below must publish; the ones each check was made for
must still be dropped, up to severity medium."""
from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

import llm_client as lc
from llm_client import Backend, LlmReviewResponse
from llm_client import Finding as LlmFinding
from personas.code_reviewer import dispatch as cr_dispatch
from personas.code_reviewer.finding_funnel import filter_findings
from personas.code_reviewer.markings import _review_stack_body, _summary_markdown
from personas.code_reviewer.persona import (
    CodeReviewEvaluation, DroppedFinding, Finding, with_degradation, with_dropped,
    with_extra_findings, with_findings,
)
from personas.code_reviewer.verify import verify_findings
from review_evidence import assemble_evidence

_ALL = ("low", "medium", "high", "critical")


def _finding(line: int = 2, **kw) -> Finding:
    base = {
        "file": "src/x.py", "line": line, "severity": "medium",
        "rule_name": "inverted-logic", "message": "wrong", "suggestion": None,
    }
    return Finding(**{**base, **kw})


def _reasons(source: str, finding: Finding) -> list[str]:
    kept, killed = verify_findings((finding,), {finding.file: source})
    assert len(kept) + len(killed) == 1
    return [k.reason for k in killed]


# flagged line, suggested line: the fix names nothing the line does not hold.
_REAL_FIXES = {
    "turned comparison": ("if session.expires > moment:", "if session.expires <= moment:"),
    "missing + 1": ("rows = items.slice(0, end)", "rows = items.slice(0, end + 1)"),
    "a number": ("rows = items.slice(0, 9)", "rows = items.slice(0, 10)"),
    "and for or": ("if user.active or user.admin:", "if user.active and user.admin:"),
    "a missing not": ("if user.blocked():", "if not user.blocked():"),
    "a guard before the call": ("send(user.mail)", "if user.mail: send(user.mail)"),
    "swapped arguments": ("copy(src.path, dst.path)", "copy(dst.path, src.path)"),
    "another key": ("total = row.get('net')", "total = row.get('gross')"),
    "a dropped await": ("await user.save()", "user.save()"),
    "a keyword": ("run(cmd.args, check=False)", "run(cmd.args, check=True)"),
    "in words": ("if session.expires > moment:", "compare session.expires with <= instead"),
    "in words, both sides": ("return key.strip() == other", "apply .strip() to both sides"),
    "in words, one named": ("return join(key, rest).strip()", "apply .strip() to key"),
    "in words, deeper": ("return join(raw.strip())", "apply .strip() to the joined text"),
    "in words, order": ("return raw.strip()", "call .strip() on the text before the lookup"),
    "in words, two calls": ("return raw.strip()", "apply .strip() and .lower()"),
    "in words, other argument": ("return raw.strip('/')", "apply .strip() to the text"),
    "two lines for one": ("send(user.mail)", "check(user.mail)\nsend(user.mail)"),
}


@pytest.mark.parametrize("severity", _ALL)
@pytest.mark.parametrize(("line", "fix"), _REAL_FIXES.values(), ids=_REAL_FIXES.keys())
def test_a_fix_that_changes_the_line_keeps_the_finding(line, fix, severity) -> None:
    source = f"def f():\n    {line}\n"
    for suggestion in (fix, f"    {fix}", f"`{fix}`"):
        assert _reasons(source, _finding(suggestion=suggestion, severity=severity)) == []


_REPAIRS = Path(__file__).parent / "fixtures" / "one_line_repairs.ndjson"


def test_no_real_repair_reads_as_already_present() -> None:
    """One-line repairs from this repository's fix commits up to 2026-12-25:
    the line as it was, and the line that repaired it, as its suggested fix.
    A rule that compares names drops 160 of these 529. Commit 5caf93da is
    left out: its lines only change names."""
    rows = [json.loads(row) for row in _REPAIRS.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 529
    dropped = [
        row for row in rows
        if _reasons(f"def f():\n{row['was']}\n", _finding(suggestion=row["fix"].strip()))
    ]
    assert dropped == []


def test_a_fix_that_moves_the_line_out_of_the_loop_keeps_the_finding() -> None:
    source = "def f(rows):\n    for row in rows:\n        return row.total()\n"
    assert _reasons(source, _finding(line=3, suggestion="    return row.total()")) == []


_NO_CHANGE = {
    "the same line": ("total = row.get('net')", "total = row.get('net')"),
    "with its indentation": ("total = row.get('net')", "    total = row.get('net')"),
    "other spaces": ("total = row.get('net')", "total  =  row.get('net') "),
    "in words": ('return _get(os.environ["APP_ID"]).strip()', "apply .strip() to the raw SSM value"),
    "in words, assigned": ("name = read(path).strip()", "call `.strip()` on the value."),
}


@pytest.mark.parametrize(("line", "fix"), _NO_CHANGE.values(), ids=_NO_CHANGE.keys())
def test_a_fix_that_changes_nothing_drops_the_finding(line, fix) -> None:
    source = f"def f():\n    {line}\n"
    assert _reasons(source, _finding(suggestion=fix)) == ["fix_already_present"]
    assert _reasons(source, _finding(suggestion=fix, severity="low")) == ["fix_already_present"]
    for severity in ("high", "critical"):
        assert _reasons(source, _finding(suggestion=fix, severity=severity)) == []


_BLOCK = "    conn = connect()\n    try:\n        read(conn)\n    finally:\n        conn.close()"


def test_a_block_that_already_stands_there_is_dropped_up_to_medium() -> None:
    source = f"def f():\n    '''Reads.'''\n{_BLOCK}\n"
    for suggestion in (_BLOCK, _BLOCK.lstrip()):
        assert _reasons(source, _finding(suggestion=suggestion)) == ["fix_block_present"]
        assert _reasons(source, _finding(suggestion=suggestion, severity="high")) == []


def test_a_block_with_another_nesting_keeps_the_finding() -> None:
    source = "def f(rows):\n    for row in rows:\n        add(row)\n        save(row)\n        close()\n"
    fix = "    for row in rows:\n        add(row)\n        save(row)\n    close()"
    assert _reasons(source, _finding(line=5, suggestion=fix)) == []


@pytest.mark.parametrize(("rule", "message", "dropped"), [
    ("ssrf", "the value reaches the host unchecked", True),
    ("url-injection", "the value is not validated", True),
    ("missing-timeout", "the call to this url never ends when the host hangs", False),
    ("wrong-constant", "the url names /user, the service answers on /users", False),
])
def test_a_quoted_address_answers_only_an_injection_claim(rule, message, dropped) -> None:
    source = "def f(name):\n    return get(f\"https://h.test/user/{quote(name, safe='')}\")\n"
    reasons = _reasons(source, _finding(rule_name=rule, message=message, severity="high"))
    assert reasons == (["mitigation_present"] if dropped else [])


# `mitigation_present` reads the name of the call that wraps a value, not the
# code around it. The standard library's `urllib.parse.quote` leaves `/`
# unescaped unless it is given `safe=''` (its default is `safe='/'`):
# `quote('../admin')` is `'../admin'`, and only `quote('../admin', safe='')`
# is `'..%2Fadmin'`.
_UNESCAPED = {
    "quote without safe": "quote(name)",
    "quote with safe='/'": "quote(name, safe='/')",
    "quote with a safe that is a name": "quote(name, safe=SAFE)",
    "quote_from_bytes without safe": "quote_from_bytes(name)",
    "urllib.parse.quote without safe": "urllib.parse.quote(name)",
    "escape for HTML": "escape(name)",
    "shlex.quote for a shell": "shlex.quote(name)",
    "quote or a fallback": "quote(name, safe='') or fallback",
    "quote, then the slash put back": "quote(name, safe='').replace('%2F', '/')",
    "quote on one branch only": "quote(name, safe='') if name else fallback",
    "a sanitizer in a format spec": "name:{quote(width)}",
}
_ESCAPED = {
    "quote with safe=''": "quote(name, safe='')",
    "quote with safe='' by position": "quote(name, '')",
    "urllib.parse.quote with safe=''": "urllib.parse.quote(name, safe='')",
    "quote_plus": "quote_plus(name)",
    "urlencode": "urlencode(name)",
}


def _ssrf_on(call: str) -> tuple[str, Finding]:
    source = 'def f(name, fallback, SAFE, width):\n    return get(f"https://h.test/user/{' + call + '}")\n'
    return source, _finding(rule_name="ssrf", message="the value reaches the path unchecked", severity="high")


@pytest.mark.parametrize("call", _UNESCAPED.values(), ids=_UNESCAPED.keys())
def test_a_sanitizer_by_name_only_keeps_the_finding(call) -> None:
    """Every line below still interpolates a value that can hold `/`, although
    the name of a sanitizer stands on it."""
    source, finding = _ssrf_on(call)
    assert _reasons(source, finding) == []


@pytest.mark.parametrize("call", _ESCAPED.values(), ids=_ESCAPED.keys())
def test_a_sanitizer_that_escapes_the_slash_still_drops_the_finding(call) -> None:
    source, finding = _ssrf_on(call)
    assert _reasons(source, finding) == ["mitigation_present"]


# --- a high finding goes on to the refute gate ------------------------------

_SOURCE = "def f(session, moment):\n    if session.expires > moment:\n        return session.user()\n"
_BODY = "@@ -0,0 +1,3 @@\n" + "".join(f"+{row}\n" for row in _SOURCE.splitlines())
_DIFF = f"diff --git a/src/x.py b/src/x.py\n--- a/src/x.py\n+++ b/src/x.py\n{_BODY}"


def _llm_finding(**kw) -> LlmFinding:
    base = {
        "path": "src/x.py", "line": 2, "severity": "high", "rule": "inverted-logic",
        "message": "`session.expires > moment` lets an ended session in",
        "suggestion": "if session.expires > moment:",
    }
    return LlmFinding(**{**base, **kw})


def _response(*findings: LlmFinding) -> LlmReviewResponse:
    return LlmReviewResponse(
        kind="reviewed", findings=findings, backend_used=Backend.POOLSIDE, model_name="m",
    )


def _grade(*findings: LlmFinding):
    hunks = tuple(cr_dispatch.parse_diff(_DIFF))
    evidence = assemble_evidence(
        [lc.Hunk(path=h.file_path, body=h.body) for h in hunks],
        pr_context={"repo": "o/r", "pr_number": 7, "repo_private": False},
        file_contents={"src/x.py": _SOURCE},
    )
    graded, _, _, _ = cr_dispatch._grade_deep_response(
        _response(*findings), hunks, evidence, 11,
        pr_context=evidence.pr_context, owner="o", repo_name="r", pull_number=7,
    )
    return graded


@pytest.mark.parametrize("real", [True, False], ids=["stands", "refuted"])
@pytest.mark.parametrize("severity", ["high", "critical"])
def test_a_high_finding_whose_fix_already_stands_reaches_the_judge(monkeypatch, severity, real) -> None:
    """Shown at the wire: the refute gate's question names the finding, and its
    answer decides."""
    asked: list[str] = []

    def answer(url, **kwargs):
        asked.append(json.dumps(kwargs["json"]))
        verdict = {
            "index": 0, "is_real_bug": real, "confidence": 0.95, "reasoning": "r",
            "defending_line": "" if real else "if session.expires > moment:",
        }
        content = json.dumps({"verdicts": [verdict]})
        return httpx.Response(
            200, json={"model": "m", "choices": [{"message": {"content": content}}]},
            request=httpx.Request("POST", url),
        )

    for name in ("_load_poolside_key", "_load_openrouter_key", "_load_opencode_go_key"):
        monkeypatch.setattr(lc, name, lambda: "k")
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda _s: None)
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *a, **kw: ())
    monkeypatch.setattr(cr_dispatch, "falsification_verifier_enabled", lambda: False)
    monkeypatch.setattr(httpx, "post", answer)
    graded = _grade(_llm_finding(severity=severity))
    assert asked and "lets an ended session in" in asked[0]
    assert len(graded.findings) == (1 if real else 0)
    assert graded.dropped_by_check == (() if real else (("refuted", 1),))
    assert [d.check for d in graded.dropped_blocking] == ([] if real else ["refuted"])


# --- the review says how many -----------------------------------------------


@pytest.fixture
def no_model(monkeypatch):
    monkeypatch.setattr(cr_dispatch, "grade_findings", lambda *a, **kw: ())
    monkeypatch.setattr(cr_dispatch, "_apply_refute_gate", lambda findings, *a, **kw: findings)
    monkeypatch.setattr(cr_dispatch, "submit_evals", lambda *a, **kw: None)


_DROPPED = (
    _llm_finding(severity="medium"),
    _llm_finding(severity="medium", line=3, rule="dead-code", suggestion="return session.user()"),
    # A direction claim that quotes no condition, and a defensive one that
    # names no caller.
    _llm_finding(severity="low", message="the logic is reversed", suggestion=None),
    _llm_finding(severity="low", rule="missing-timeout", message="no timeout", suggestion=None),
)
_COUNTS = (("direction_claim_held", 1), ("fix_already_present", 2), ("no_reachable_caller", 1))


def test_each_drop_of_a_pass_is_counted_by_check(no_model) -> None:
    graded = _grade(*_DROPPED)
    assert graded.findings == ()
    assert graded.dropped_by_check == _COUNTS
    assert graded.dropped_blocking == ()


_FOREIGN = _llm_finding(
    rule="missing-timeout", severity="critical", suggestion=None,
    message="`other_client.fetch_all(everything)` has no timeout",
)
_NAMED = DroppedFinding("src/x.py", 2, "missing-timeout", "critical", "cited_code_not_in_file")


def test_a_dropped_high_or_critical_finding_is_named_by_place(no_model) -> None:
    graded = _grade(_FOREIGN)
    assert graded.dropped_by_check == (("cited_code_not_in_file", 1),)
    assert graded.dropped_blocking == (_NAMED,)
    _, summary = _summary_markdown(graded)
    assert (
        "dropped 1 finding(s): `cited_code_not_in_file` 1. High or critical among them, "
        "for a reader: `missing-timeout` (critical) at `src/x.py:2` by `cited_code_not_in_file`."
    ) in summary


def test_a_scope_filter_counts_what_it_takes_out() -> None:
    data = _finding(file="tests/fixtures/a/files/x.py", rule_name="dead-code")
    evaluation = CodeReviewEvaluation(findings=(data, _finding()), conclusion="success")
    left = filter_findings(evaluation, {}, {}).evaluation
    assert left.findings == (_finding(),)
    assert left.dropped_by_check == (("fixture_data", 1),)


def test_a_place_another_pass_published_is_not_named() -> None:
    published = _finding(rule_name="missing-timeout", severity="critical")
    evaluation = with_dropped(
        CodeReviewEvaluation(findings=(published,), conclusion="failure"),
        ((_NAMED.check, 1),), (_NAMED,),
    )
    assert "for a reader" not in _summary_markdown(evaluation)[1]


def test_many_named_places_stay_short() -> None:
    many = [DroppedFinding("src/x.py", n, "r", "high", "sync_context") for n in range(1, 31)]
    evaluation = with_dropped(
        CodeReviewEvaluation(findings=(), conclusion="success"), (("sync_context", 30),), many,
    )
    summary = _summary_markdown(evaluation)[1]
    assert summary.count("(high) at") == 20 and "and 10 more." in summary


def test_a_check_that_dropped_nothing_is_not_named(no_model) -> None:
    assert _grade(_llm_finding()).dropped_by_check == ()


def test_the_counts_of_the_security_pass_reach_the_review(monkeypatch, no_model) -> None:
    monkeypatch.setenv("GRUG_QUARANTINED_SECURITY_PASS", "1")
    monkeypatch.setattr(cr_dispatch, "sensitive_paths", lambda *a, **kw: ("src/x.py",))
    monkeypatch.setattr(cr_dispatch, "review_diff", lambda *a, **kw: _response(*_DROPPED, _FOREIGN))
    hunks = tuple(cr_dispatch.parse_diff(_DIFF))
    evidence = assemble_evidence(
        [lc.Hunk(path=h.file_path, body=h.body) for h in hunks],
        pr_context={"repo_private": False}, file_contents={"src/x.py": _SOURCE},
    )
    first = CodeReviewEvaluation(
        findings=(), conclusion="success", dropped_by_check=(("fix_already_present", 1),),
    )
    merged, _ = cr_dispatch._run_quarantined_pass(
        first, hunks, evidence, 11, repo_config=cr_dispatch.RepoConfig(),
        started=time.monotonic(), voice=MagicMock(), cancel_event=None, owner="o",
        repo_name="r", pull_number=7, head_sha="abc", skip=False,
    )
    assert dict(merged.dropped_by_check) == {
        **dict(_COUNTS), "fix_already_present": 3, "cited_code_not_in_file": 1,
    }
    assert merged.dropped_blocking == (_NAMED,)


def test_the_counts_of_the_second_lineage_reach_the_review(monkeypatch, no_model) -> None:
    monkeypatch.setattr(cr_dispatch, "second_lineage_enabled", lambda: True)
    monkeypatch.setattr(cr_dispatch, "high_risk_paths", lambda *a, **kw: ("src/x.py",))
    monkeypatch.setattr(cr_dispatch, "_is_second_lineage", lambda *a, **kw: True)
    monkeypatch.setattr(cr_dispatch, "put_second_lineage_rows", lambda rows: None)
    monkeypatch.setattr(
        cr_dispatch, "review_second_lineage", lambda *a, **kw: _response(*_DROPPED, _FOREIGN),
    )
    hunks = tuple(cr_dispatch.parse_diff(_DIFF))
    evidence = assemble_evidence(
        [lc.Hunk(path=h.file_path, body=h.body) for h in hunks],
        pr_context={"repo_private": False}, file_contents={"src/x.py": _SOURCE},
    )
    first = CodeReviewEvaluation(findings=(), conclusion="success")
    merged, _ = cr_dispatch._run_second_lineage_pass(
        first, hunks, evidence, 11, primary_models=("a",), repo_config=cr_dispatch.RepoConfig(),
        started=time.monotonic(), cancel_event=None, owner="o", repo_name="r",
        pull_number=7, head_sha="abc", skip=False,
    )
    assert dict(merged.dropped_by_check) == {**dict(_COUNTS), "cited_code_not_in_file": 1}
    assert merged.dropped_blocking == (_NAMED,)


def test_the_counts_survive_every_step_after_the_checks() -> None:
    counted = with_dropped(
        CodeReviewEvaluation(findings=(), conclusion="success"), (("refuted", 2), ("sync_context", 0)),
        (_NAMED,),
    )
    assert counted.dropped_by_check == (("refuted", 2),)
    partial = CodeReviewEvaluation(findings=(), conclusion="neutral", degraded_reason="partial_review")
    for after in (
        with_findings(counted, (_finding(),)), with_extra_findings(counted, (_finding(),)),
        with_degradation(counted, partial),
    ):
        assert after.dropped_by_check == counted.dropped_by_check
        assert after.dropped_blocking == (_NAMED,)


@pytest.mark.parametrize("findings", [(), (_finding(),)], ids=["clear", "with-findings"])
def test_the_review_states_the_count_by_check(findings) -> None:
    evaluation = CodeReviewEvaluation(
        findings=findings, conclusion="success", dropped_by_check=_COUNTS,
    )
    line = (
        "Checks before publication dropped 4 finding(s): `direction_claim_held` 1, "
        "`fix_already_present` 2, `no_reachable_caller` 1."
    )
    _, summary = _summary_markdown(evaluation)
    assert summary.count(line) == 1


def test_a_review_with_nothing_dropped_says_so() -> None:
    _, summary = _summary_markdown(CodeReviewEvaluation(findings=(), conclusion="success"))
    assert "Checks before publication dropped 0 findings." in summary


def test_a_review_that_never_ran_states_no_count() -> None:
    _, summary = _summary_markdown(CodeReviewEvaluation(
        findings=(), conclusion="neutral", degraded_reason="all_failed",
    ))
    assert "Checks before publication" not in summary


def test_the_folded_part_of_the_comment_states_a_drop() -> None:
    def body(dropped):
        return _review_stack_body(
            CodeReviewEvaluation(findings=(), conclusion="success", dropped_by_check=dropped),
            conclusion="success", head_sha="a" * 40, base_sha="b" * 40,
        )

    said = "- Checks before publication dropped 1 finding(s): `fix_already_present` 1."
    folded = body((("fix_already_present", 1),)).split("<details>", 1)[1].split("</details>", 1)[0]
    assert said in folded
    assert "Checks before publication" not in body(())
