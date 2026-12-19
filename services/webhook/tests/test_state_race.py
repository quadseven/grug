"""Elder's state and concurrency race check (grug#2150).

The scan is pure: hunks and head contents in, medium findings out. The
fixtures are the race eval's own cases (grug#2149), scored with the eval's
`outcome`, so a case the scan misses or flags wrongly fails here, in CI, with
no live model.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from elder_eval import races
from llm_client import FindingJudgement
from personas.code_reviewer import state_race
from personas.code_reviewer.diff_parser import DiffHunk, parse_diff
from personas.code_reviewer.judge import (
    keep_unguarded_race_refutation,
    partition_refuted,
)
from personas.code_reviewer.lane_work import lane_work_findings
from personas.code_reviewer.markings import _agent_prompt_block
from personas.code_reviewer.persona import Finding
from personas.code_reviewer.state_race import (
    RULE,
    refutation_names_guard,
    scan_state_races,
)

CASES = races.load_cases()


def _fixture_hunk(case: races.RaceCase) -> tuple[DiffHunk, str]:
    """The case's diff as one added-file hunk, and its head content."""
    head = races.head_content(case)
    body = (races.FIXTURE_DIR / case.diff).read_text()
    count = len(head.splitlines())
    return DiffHunk(
        file_path=case.path,
        new_start=1,
        new_lines=frozenset(range(1, count + 1)),
        body=body,
    ), head


def _scan_case(case: races.RaceCase) -> tuple[Finding, ...]:
    hunk, head = _fixture_hunk(case)
    return scan_state_races((hunk,), {case.path: head})


def _as_eval_finding(finding: Finding) -> SimpleNamespace:
    """The eval scores `path`, `line` and `message`; a persona finding has `file`."""
    return SimpleNamespace(path=finding.file, line=finding.line, message=finding.message)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_race_cases_are_flagged_and_controls_stay_silent(case: races.RaceCase):
    findings = [_as_eval_finding(f) for f in _scan_case(case)]
    assert races.outcome(case, findings) == case.expected


def test_the_scan_catches_every_race_case_and_flags_no_control():
    cases = races.load_cases()
    outcomes = {
        c.name: races.outcome(c, [_as_eval_finding(f) for f in _scan_case(c)])
        for c in cases
    }
    summary = races.summarize(cases, outcomes)
    assert summary["overall_catch"] == 1.0
    assert summary["clean_cases_flagged"] == 0
    assert summary["noise_rate"] == 0.0


def test_the_finding_is_medium_and_its_prompt_names_the_pass_one_loop():
    """A recorded review: one race diff through the lane seam, as dispatch runs it."""
    case = next(c for c in CASES if c.name == "ts_claim_job")
    head = races.head_content(case)
    diff = (
        f"diff --git a/{case.path} b/{case.path}\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        f"+++ b/{case.path}\n"
        + (races.FIXTURE_DIR / case.diff).read_text()
    )
    found = [
        f for f in lane_work_findings(
            diff_text=diff,
            hunks=parse_diff(diff),
            file_contents={case.path: head},
            base_line_counts={},
            boxes=(),
            pr_title="Claim the next queued job",
            pr_body="## Why\nClaims a queued job for a worker.\n",
        )
        if f.rule_name == RULE
    ]
    assert len(found) == 1
    finding = found[0]
    assert finding.severity == "medium"
    assert finding.category == "correctness"
    assert "Race on `jobs`" in finding.message
    assert "overlapping" in finding.message
    prompt = _agent_prompt_block(finding)
    assert "Prompt for AI agents" in prompt
    for step in (
        "One target", "Two to four actions", "invariants", "planted",
        "replay command", "Revert the planted bug",
    ):
        assert step in prompt, step


def test_context_lines_never_raise_a_race():
    """A race in unchanged code is not the diff's to flag."""
    case = next(c for c in CASES if c.name == "kotlin_streak_counter")
    head = races.head_content(case)
    count = len(head.splitlines())
    body = f"@@ -1,{count} +1,{count} @@\n" + "\n".join(
        " " + line for line in head.splitlines()
    )
    hunk = DiffHunk(
        file_path=case.path,
        new_start=1,
        new_lines=frozenset(range(1, len(head.splitlines()) + 1)),
        body=body,
    )
    assert scan_state_races((hunk,), {case.path: head}) == ()


def test_uncovered_languages_are_out_of_scope():
    case = next(c for c in CASES if c.name == "ctl_python_coupon")
    assert case.language not in state_race.COVERED_SUFFIXES and case.expected == "silent"
    assert _scan_case(case) == ()


def test_guard_terms_must_name_a_guard_the_code_shows():
    assert refutation_names_guard("The write is a compare-and-set on the lease key.")
    assert refutation_names_guard("The balance update runs inside a transaction.")
    assert not refutation_names_guard("No test shows the race, so the finding is unproven.")
    assert not refutation_names_guard("The factor is computed once; nothing overlaps.")


@pytest.mark.parametrize(
    ("rule", "is_real_bug", "reasoning", "kept_confidence"),
    [
        # no test shows the race: the verifier keeps the finding
        (RULE, False, "No test shows the race, so the finding is unproven.", 0.0),
        # the code shows a guard: the refutation stands
        (RULE, False, "The write is a compare-and-set on the lease key.", 0.95),
        # a confirmed race is never discounted
        (RULE, True, "The read and write interleave across the await.", 0.95),
        # other rules keep the gate's own refutation unchanged
        ("null-deref", False, "No test shows the null path.", 0.95),
    ],
)
def test_falsifier_keeps_a_race_unless_the_code_shows_its_guard(
    rule: str, is_real_bug: bool, reasoning: str, kept_confidence: float,
):
    verdict = FindingJudgement(
        finding_index=0, is_real_bug=is_real_bug, reasoning=reasoning, confidence=0.95,
    )
    adjusted = keep_unguarded_race_refutation(rule, verdict)
    assert adjusted.confidence == kept_confidence


def test_a_race_finding_survives_a_no_test_refutation_at_the_refute_floor():
    finding = Finding(
        file="services/x.ts",
        line=8,
        severity="medium",
        rule_name=RULE,
        message="Race on `jobs`.",
        suggestion=None,
    )
    verdict = FindingJudgement(
        finding_index=0,
        is_real_bug=False,
        reasoning="No test shows the race.",
        confidence=0.95,
    )
    kept, refuted = partition_refuted(
        (finding,), (keep_unguarded_race_refutation(RULE, verdict),),
    )
    assert kept == (finding,)
    assert refuted == ()


def _scan_source(path: str, source: str) -> tuple[Finding, ...]:
    count = len(source.splitlines())
    hunk = DiffHunk(
        file_path=path,
        new_start=1,
        new_lines=frozenset(range(1, count + 1)),
        body=f"@@ -0,0 +1,{count} @@\n" + "\n".join("+" + ln for ln in source.splitlines()),
    )
    return scan_state_races((hunk,), {path: source})


_RUST_DEBIT = """\
pub async fn debit(wallet: Arc<Mutex<Wallet>>, fees: &FeeClient, amount: i64) -> Result<i64, String> {
    let mut w = wallet.lock().unwrap();
    let balance = w.balance;
    __RELEASE__
    let fee = fees.quote(amount).await.map_err(|e| e.to_string())?;
    w.balance = balance - amount - fee;
    Ok(balance)
}
"""


def test_a_guard_bound_from_lock_holds_the_lock_to_the_write():
    """The guard lives to the end of its block, so no other caller interleaves."""
    source = _RUST_DEBIT.replace("__RELEASE__\n    ", "")
    assert _scan_source("src/wallet.rs", source) == ()


def test_a_guard_dropped_before_the_yield_no_longer_protects_the_write():
    """The read ran under a guard, but the guard is gone by the write: a race."""
    source = _RUST_DEBIT.replace(
        "__RELEASE__",
        "drop(w);",
    ).replace(
        "    w.balance = balance - amount - fee;",
        "    let mut w = wallet.lock().unwrap();\n    w.balance = balance - amount - fee;",
    )
    findings = _scan_source("src/wallet.rs", source)
    assert [f.line for f in findings] == [7]


def test_a_guard_scope_ends_with_its_block_or_its_drop():
    lines = [
        "fn f() {",
        "    {",
        "        let g = m.lock().unwrap();",
        "        use_it(g);",
        "    }",
        "    let h = m.lock().unwrap();",
        "    drop(h);",
        "    later();",
        "}",
    ]
    assert state_race._guard_scopes(lines, 1, 9) == [range(3, 6), range(6, 7)]


def test_the_message_names_the_shared_store_the_write_names_first():
    """Two shared tables: the finding names the one the write line names first,
    never the alphabetically smallest, and the choice does not vary per run."""
    source = """\
export async function settle(db: Db, id: string, api: Api) {
  const row = await db.one("SELECT n FROM accounts WHERE id = ? AND n > (SELECT max(n) FROM jobs)", id);
  const fee = await api.quote(row.n);
  await db.exec("UPDATE jobs SET n = ? WHERE id = ?; DELETE FROM accounts WHERE id = ?", row.n - fee, id, id);
}
"""
    findings = _scan_source("src/settle.ts", source)
    assert len(findings) == 1
    assert "Race on `jobs`" in findings[0].message
