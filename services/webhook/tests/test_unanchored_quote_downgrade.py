"""Elder never blocks on a finding whose quoted code is not at its anchor in
the reviewed head.

Regression from a degraded review of a private repo pull request (head
9f0498b, 2026-12-08): three high findings anchored at line 1 of a renamed
test file quoted a bare `except:` that exists nowhere, an unbound
`stop.exception`, and a `start.index('home.mkdir')` check the pull request
had removed from another file. The messages below are the posted ones,
verbatim but for the repo path.
"""

from __future__ import annotations

from personas.code_reviewer.persona import CodeReviewEvaluation, Finding, with_findings
from personas.code_reviewer.verify import downgrade_unanchored_quotes

PATH = "rex/tests/test_worker.py"

# The head file's first lines, as reviewed, plus the real test the findings
# misread (it lives in another file at head; one copy here keeps the fixture
# small and proves the anchor, not the file, decides).
HEAD = '''"""Lead workers: fleet/bin/worker runs each one in its own Rex tab and
keeps its state (working, done, blocked) for opencode, Claude Code, Codex and
agy workers. The Rex CLI is a fake here, as in the rex-fleet tests."""

from __future__ import annotations

import os
import tempfile
import unittest


class WorkerTest(unittest.TestCase):
    def test_worker_checks_the_guard_before_making_a_home(self):
        worker = load()
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit) as stop:
                worker.main(["start", "opencode", "mc-1"])
            self.assertIn("the state volume is full", str(stop.exception))
'''

BARE_EXCEPT = (
    "Grug see a bare `except:` in `test_herd_worker_guards_start_on_full_volume`. "
    "It swallows `SystemExit` raised by `worker.main` when the state volume is "
    "full, then asserts on `str(stop.exception)` where `stop` may never have "
    "been assigned. A full-volume start that fails without `SystemExit` leaves "
    "the test silent and green. Name the fault: `except SystemExit as stop:`. "
    "So speaks Grug."
)
UNBOUND_STOP = (
    "Grug see `stop.exception` used in assertions after a bare `except:` that "
    "may bind nothing. If `worker.main` does not raise `SystemExit` (e.g. it "
    "returns normally or raises a different exception), `stop` is unbound and "
    "the assertions blow up with `NameError`, masquerading as a test failure. "
    "Bind the exception in a narrow `except SystemExit as stop:` and assert "
    "only inside. So speaks Grug."
)
INDEX_BOUND = (
    "Grug see `start.index('home.mkdir')` used as the end bound for a slice "
    "that should span from `def cmd_start` to the first `home.mkdir`. If "
    "`home.mkdir` appears before `disk_full()` in the module, the slice is "
    "empty or inverted and the assertion `start.index('disk_full()') < "
    "start.index('home.mkdir')` compares positions that do not reflect the "
    "guard-before-home ordering. Use `code.index('home.mkdir')` as an absolute "
    "position, or slice `code[start:]` and compare `disk_full_pos < home_pos` "
    "directly. So speaks Grug."
)


def _finding(message: str, *, line: int = 1, severity: str = "high",
             file: str = PATH, rule: str = "silent-exception-swallow") -> Finding:
    return Finding(file=file, line=line, severity=severity, rule_name=rule,
                   message=message, suggestion=None)


def _line_of(text: str) -> int:
    return next(i for i, row in enumerate(HEAD.splitlines(), 1) if text in row)


def test_the_three_posted_findings_no_longer_block():
    findings = tuple(
        _finding(m, rule=r) for m, r in (
            (BARE_EXCEPT, "silent-exception-swallow"),
            (UNBOUND_STOP, "null-deref"),
            (INDEX_BOUND, "off-by-one-or-bounds"),
        )
    )
    out, downgraded = downgrade_unanchored_quotes(findings, {PATH: HEAD})
    # The third quotes `start.index('home.mkdir')`, which names `index`, a
    # word this file never uses, so it is held back rather than posted (#2068).
    assert [d.action for d in downgraded] == ["downgraded", "downgraded", "held"]
    assert len(out) == 2
    assert all(f.severity == "low" for f in out)
    assert all("Unverified" in f.message for f in out)
    failing = CodeReviewEvaluation(findings=findings, conclusion="failure")
    assert with_findings(failing, out).conclusion != "failure"


def test_an_anchor_past_the_end_of_the_head_file_is_unverified():
    out, downgraded = downgrade_unanchored_quotes(
        (_finding("`stop.exception` is read unbound.", line=999),), {PATH: HEAD},
    )
    assert out[0].severity == "low" and len(downgraded) == 1


def test_a_finding_whose_quote_is_at_its_anchor_still_blocks():
    line = _line_of("str(stop.exception)")
    f = _finding("Grug see `str(stop.exception)` read after the with block.", line=line)
    out, downgraded = downgrade_unanchored_quotes((f,), {PATH: HEAD})
    assert out == (f,) and downgraded == ()


def test_one_grounded_span_among_paraphrases_keeps_the_finding():
    line = _line_of("worker.main")
    f = _finding("`worker.main` can raise `KeyError(argv[9])` here.", line=line)
    out, _ = downgrade_unanchored_quotes((f,), {PATH: HEAD})
    assert out == (f,)


def test_inconclusive_shapes_keep_the_finding():
    cases = [
        _finding(BARE_EXCEPT, severity="medium"),  # not blocking
        _finding("Grug see a swallowed failure here."),  # quotes no code
        _finding(BARE_EXCEPT, file="docs/guide.md"),  # prose file
        _finding(BARE_EXCEPT, file="other.py"),  # head file not fetched
    ]
    out, downgraded = downgrade_unanchored_quotes(tuple(cases), {PATH: HEAD})
    assert out == tuple(cases) and downgraded == ()


def test_dispatch_wiring_turns_the_failing_review_into_a_pass():
    from personas.code_reviewer import dispatch

    evaluation = CodeReviewEvaluation(
        findings=(_finding(BARE_EXCEPT),), conclusion="failure",
    )
    out = dispatch._apply_bound_name_downgrade(
        evaluation, {PATH: HEAD}, installation_id=1,
        owner="o", repo_name="r", pull_number=1, arm="tier1",
    )
    assert out.conclusion != "failure"
    assert out.findings[0].severity == "low"
