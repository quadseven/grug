"""Tests for precedent-cited findings + measured confidence (#555)."""

from __future__ import annotations

from ledger import LedgerRow
from personas.code_reviewer.precedent import (
    ClassPrecision,
    class_precision,
    match_precedent,
    render_precedent_note,
)


def _row(pr, cls, verdict, *, path="services/webhook/consumer.py", finding="x", ts=""):
    return LedgerRow(
        repo="quadseven/grug", pr=pr, reviewer="claude/x", severity="HIGH",
        finding_class=cls, finding=finding, verdict=verdict,
        evidence=f"re-targeted {path}", ts=ts,
    )


class TestClassPrecision:
    def test_accept_reject_tally(self):
        rows = [
            _row(1, "sync-io-in-async", "fixed"),
            _row(2, "sync-io-in-async", "fixed"),
            _row(3, "sync-io-in-async", "false-positive"),
            _row(4, "flaky", "fixed"),
        ]
        p = class_precision(rows)
        assert p["sync-io-in-async"].accepted == 2
        assert p["sync-io-in-async"].rejected == 1
        assert round(p["sync-io-in-async"].precision, 3) == 0.667
        assert p["flaky"].precision == 1.0

    def test_declined_counts_as_accepted_and_is_cited(self):
        """Ledger fact: `declined` = Grug was right, human chose not to change
        it -> ACCEPTED (citable + counted in precision), NOT a rejection."""
        rows = [
            _row(10, "c", "declined", path="services/webhook/consumer.py",
                 ts="2026-06-01T00:00:00Z"),
            _row(11, "c", "false-positive", path="services/webhook/consumer.py"),
        ]
        p = class_precision(rows)
        assert p["c"].accepted == 1     # declined counts as accepted
        assert p["c"].rejected == 1
        m = match_precedent(finding_class="c",
                            finding_path="services/webhook/consumer.py", ledger_rows=rows)
        assert [pr for pr, _ in m.citations] == [10]
        assert m.citations[0][1] == "declined"
        assert "kept" in render_precedent_note(m)  # verdict word, not "fixed"

    def test_unlabeled_class_is_half_not_one(self):
        cp = ClassPrecision("x", 0, 0)
        assert cp.labeled == 0
        assert cp.precision == 0.5


class TestMatchPrecedent:
    def _corpus(self):
        return [
            _row(366, "sync-io-in-async", "fixed",
                 path="services/webhook/dispatcher.py", ts="2026-06-01T00:00:00Z"),
            _row(400, "sync-io-in-async", "fixed",
                 path="services/webhook/dispatcher.py", ts="2026-06-10T00:00:00Z"),
            _row(401, "sync-io-in-async", "false-positive",   # FP: never cited
                 path="services/webhook/dispatcher.py", ts="2026-06-11T00:00:00Z"),
            _row(500, "n-plus-one", "fixed",
                 path="services/api/store.py", ts="2026-06-12T00:00:00Z"),
        ]

    def test_cites_prior_accepted_same_class_same_region_recent_first(self):
        m = match_precedent(
            finding_class="sync-io-in-async",
            finding_path="services/webhook/dispatcher.py",
            ledger_rows=self._corpus(),
        )
        assert m.has_precedent
        assert [pr for pr, _ in m.citations] == [400, 366]   # recency desc, FP excluded
        assert m.labeled_history == 3
        assert round(m.class_precision, 3) == 0.667
        assert m.rejected == 1

    def test_no_cross_class_or_cross_file_citation(self):
        m = match_precedent(
            finding_class="sync-io-in-async",
            finding_path="services/api/store.py",   # only the n-plus-one row is here
            ledger_rows=self._corpus(),
        )
        assert not m.has_precedent           # class matches nothing in this file
        # but the class DID have labeled history elsewhere -> confidence still known
        assert m.labeled_history == 3

    def test_unknown_class_defaults_unproven(self):
        m = match_precedent(
            finding_class="brand-new-rule",
            finding_path="services/x.py",
            ledger_rows=self._corpus(),
        )
        assert not m.has_precedent
        assert m.labeled_history == 0
        assert m.class_precision == 0.5
        assert m.rejected == 0

    def test_one_pr_cited_once_even_with_multiple_rows(self):
        rows = [
            _row(366, "c", "fixed", ts="2026-06-01T00:00:00Z"),
            _row(366, "c", "fixed", ts="2026-06-02T00:00:00Z"),  # same PR, 2nd row
        ]
        m = match_precedent(finding_class="c", finding_path="services/webhook/consumer.py",
                            ledger_rows=rows)
        assert [pr for pr, _ in m.citations] == [366]

    def test_null_pr_row_counts_for_precision_but_is_not_cited(self):
        """#764: a consensus row written outside a PR context has pr=None.
        It carries a real verdict, so it MUST move class precision - but it
        cannot be rendered as "Grug saw this in PR #N", and letting None into
        the citation dict would also raise on the (ts, pr) sort below."""
        rows = [
            _row(None, "c", "fixed", ts="2026-07-21T00:00:00Z"),
            _row(366, "c", "fixed", ts="2026-06-01T00:00:00Z"),
        ]
        m = match_precedent(finding_class="c", finding_path="services/webhook/consumer.py",
                            ledger_rows=rows)
        # cited: only the row that actually has a PR number
        assert [pr for pr, _ in m.citations] == [366]
        # counted: both rows, so the evidence is not thrown away
        assert m.labeled_history == 2
        assert class_precision(rows)["c"].accepted == 2

    def test_all_null_pr_rows_yield_precision_without_citations(self):
        """The sort-crash guard: a corpus where EVERY matching row lacks a PR
        must return cleanly with no citations, not raise comparing None to int."""
        rows = [
            _row(None, "c", "fixed", ts="2026-07-21T00:00:00Z"),
            _row(None, "c", "false-positive", ts="2026-07-22T00:00:00Z"),
        ]
        m = match_precedent(finding_class="c", finding_path="services/webhook/consumer.py",
                            ledger_rows=rows)
        assert m.citations == ()
        assert m.has_precedent is False
        assert m.class_precision == 0.5  # 1 accepted / 2 labeled


class TestRenderNote:
    def test_precedent_and_confidence_rendered(self):
        m = match_precedent(
            finding_class="sync-io-in-async",
            finding_path="services/webhook/dispatcher.py",
            ledger_rows=[
                _row(400, "sync-io-in-async", "fixed",
                     path="services/webhook/dispatcher.py", ts="2026-06-10T00:00:00Z"),
            ],
        )
        note = render_precedent_note(m)
        assert "#400" in note
        assert "1 fixed or agreed, 0 marked wrong" in note

    def test_the_note_gives_counts_and_never_a_rate(self):
        # #707: a posted finding read "100% of 41 past calls stuck". Nothing in
        # the ledger counts a finding declined in words, so no rate is known.
        rows = [
            _row(n, "null-deref", "fixed", path="services/api/store.py")
            for n in range(1, 42)
        ] + [_row(50, "null-deref", "false-positive", path="services/api/store.py")]
        note = render_precedent_note(match_precedent(
            finding_class="null-deref", finding_path="services/webhook/other.py",
            ledger_rows=rows,
        ))
        assert "41 fixed or agreed, 1 marked wrong" in note
        assert "answered in words alone are not counted" in note
        assert "%" not in note
        assert "confidence" not in note

    def test_silent_when_no_precedent_and_no_history(self):
        m = match_precedent(
            finding_class="brand-new", finding_path="x.py", ledger_rows=[],
        )
        assert render_precedent_note(m) == ""


def test_a_class_with_a_security_category_row_is_never_muted():
    """#1571: the category travels per finding, so a class name outside the
    security vocabulary must not hide it."""
    from ledger import parse_row
    from personas.code_reviewer.precedent import class_precision, muted_classes

    rows = [
        parse_row({"repo": "o/r", "pr": i, "reviewer": "r", "severity": "HIGH",
                   "class": "odd-class", "finding": "f", "verdict": "false-positive",
                   "category": "security" if i == 0 else "general"})
        for i in range(30)
    ]
    muted = muted_classes(
        class_precision(rows), min_labeled=20, below_precision=0.2, locked=frozenset(),
    )
    assert muted == {}


def test_a_security_or_sast_class_is_never_muted():
    """#1571: reactions feed this precision, so a mute is a learned suppression
    the protected classes must stay out of, even at zero precision."""
    from personas.code_reviewer.precedent import ClassPrecision, muted_classes

    precisions = {
        name: ClassPrecision(finding_class=name, accepted=0, rejected=30)
        for name in ("sql-injection", "missing-authz", "style-nit")
    }
    muted = muted_classes(
        precisions, min_labeled=20, below_precision=0.2, locked=frozenset(),
    )
    assert set(muted) == {"style-nit"}
