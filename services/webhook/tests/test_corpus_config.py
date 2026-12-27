"""Regression tests for grug#2263: a labeled defect corpus declared in
`.grug.yaml` (`corpus:` globs) counts as reviewed, findings anchored on it
are dropped, and the check summary names the corpus paths. A changed path
that is excluded but NOT declared as corpus still withholds approval
(#1781 preserved)."""
from __future__ import annotations

from collections import namedtuple

from personas.code_reviewer import repo_config as rc
from personas.code_reviewer.finding_funnel import filter_findings
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

CORPUS_YAML = "corpus:\n  - 'plants/**'\n  - '*.plants.jsonl'\n"
CORPUS_PATH = "plants/sql_injection.py"
DATA_PATH = "data/rows.jsonl"

_Hunk = namedtuple("_Hunk", ["file_path"])


def _finding(file, rule, severity="high"):
    return Finding(
        file=file, line=10, severity=severity, rule_name=rule,
        message="m", suggestion=None,
    )


# --- parsing -----------------------------------------------------------------


def test_corpus_key_parses_and_bad_shape_is_a_problem():
    cfg = rc.parse_repo_config(CORPUS_YAML)
    assert cfg.corpus == ("plants/**", "*.plants.jsonl")
    assert cfg.problems == ()
    bad = rc.parse_repo_config("corpus: 'plants/**'\n")
    assert bad.corpus == ()
    assert len(bad.problems) == 1


def test_is_corpus_path_uses_the_shared_glob_rules():
    cfg = rc.parse_repo_config(CORPUS_YAML)
    assert rc.is_corpus_path(CORPUS_PATH, cfg)
    assert rc.is_corpus_path("deep/nested/x.plants.jsonl", cfg)
    assert not rc.is_corpus_path("src/plants.py", cfg)
    assert not rc.is_corpus_path(CORPUS_PATH, rc.RepoConfig())


# --- case 1: a declared corpus path counts as reviewed -----------------------


def test_declared_corpus_path_is_not_unreviewed():
    import personas.code_reviewer.dispatch as dispatch

    # #2263 AC1: a declared .jsonl file is excluded as data before config applies;
    # declaring it as corpus must still take it out of the #1781 list.
    assert dispatch._unreviewed_paths(
        excluded=(DATA_PATH,), oversized=(), ignored=(),
        corpus=(DATA_PATH,),
    ) == ()
    # A corpus source file dropped from the model's hunks is reviewed too.
    kept, corpus_paths = rc.split_corpus_hunks(
        (_Hunk(CORPUS_PATH), _Hunk("src/app.py")),
        rc.parse_repo_config(CORPUS_YAML),
    )
    assert [h.file_path for h in kept] == ["src/app.py"]
    assert corpus_paths == (CORPUS_PATH,)


def test_apply_repo_config_drops_corpus_hunks_and_names_them():
    import personas.code_reviewer.dispatch as dispatch

    cfg = rc.parse_repo_config(CORPUS_YAML)
    kept, _cfg, note, ignored = dispatch._apply_repo_config(
        (_Hunk(CORPUS_PATH), _Hunk("src/app.py")), {}, 0, "o", "r", config=cfg,
    )
    assert [h.file_path for h in kept] == ["src/app.py"]
    assert ignored == ()
    assert CORPUS_PATH in note and "corpus" in note


# --- case 2: findings on a declared corpus path are dropped ------------------


def test_findings_on_declared_corpus_path_are_dropped():
    # Hand-worked oracle from #2263, not from the code under test: the
    # ticket's case is a corpus file carrying a planted critical
    # sql-injection and a planted null-deref, beside a real null-deref on
    # live code. The expected result below is written from that case:
    # both planted findings drop, the live one stays.
    evaluation = CodeReviewEvaluation(
        findings=(
            _finding(CORPUS_PATH, "sql-injection", "critical"),
            _finding(CORPUS_PATH, "null-deref"),
            _finding("src/app.py", "null-deref"),
        ),
        conclusion="failure",
    )
    filtered = filter_findings(
        evaluation, {}, {"corpus_globs": ("plants/**",)},
    ).evaluation
    assert [(f.rule_name, f.file) for f in filtered.findings] == [
        ("null-deref", "src/app.py"),
    ]


def test_config_note_names_corpus_paths():
    cfg = rc.parse_repo_config(CORPUS_YAML)
    note = rc.config_note(cfg, corpus_paths=(CORPUS_PATH, DATA_PATH))
    assert "corpus" in note
    assert CORPUS_PATH in note and DATA_PATH in note
    assert rc.config_note(cfg) == ""


# --- case 3: an excluded, undeclared path still withholds approval -----------


def test_undeclared_excluded_path_still_unreviewed():
    import personas.code_reviewer.dispatch as dispatch

    assert dispatch._unreviewed_paths(
        excluded=(DATA_PATH,), oversized=(), ignored=(),
        corpus=(CORPUS_PATH,),
    ) == (DATA_PATH,)
    # No corpus declared at all: unchanged #1781 behavior.
    assert dispatch._unreviewed_paths(
        excluded=(DATA_PATH,), oversized=(), ignored=(),
    ) == (DATA_PATH,)


def test_findings_kept_when_no_corpus_declared():
    evaluation = CodeReviewEvaluation(
        findings=(_finding(CORPUS_PATH, "sql-injection", "critical"),),
        conclusion="failure",
    )
    filtered = filter_findings(evaluation, {}, {}).evaluation
    assert len(filtered.findings) == 1


# --- follow-up on #2273 review: post-funnel drops, corpus-only approval,
# --- glob validation, one config note, ignore/corpus precedence -------------


def test_post_funnel_corpus_findings_are_dropped():
    # Independent review on #2273, blocking 2: deterministic analyzers merge findings
    # AFTER filter_findings, on the unfiltered parsed hunks. The final
    # pass in _assess_review drops anything anchored on a corpus path.
    import personas.code_reviewer.dispatch as dispatch

    cfg = rc.parse_repo_config(CORPUS_YAML)
    evaluation = CodeReviewEvaluation(
        findings=(
            _finding(CORPUS_PATH, "dead-code"),
            _finding("src/app.py", "dead-code"),
        ),
        conclusion="failure",
    )
    filtered = dispatch._drop_corpus_findings(evaluation, cfg)
    assert [(f.rule_name, f.file) for f in filtered.findings] == [
        ("dead-code", "src/app.py"),
    ]
    # No corpus declared: the evaluation passes through untouched.
    assert dispatch._drop_corpus_findings(evaluation, rc.RepoConfig()) is evaluation


def test_corpus_only_no_diff_evaluation_can_approve():
    # Independent review on #2273, blocking 1: a corpus-only PR's hunks are stripped, so
    # the model pass reports no_diff and verdict_event would COMMENT.
    # With every changed path declared corpus and nothing unreviewed or
    # found, the no_diff degradation clears and the verdict is APPROVE.
    import personas.code_reviewer.dispatch as dispatch
    from personas.review_publish import verdict_event

    evaluation = CodeReviewEvaluation(
        findings=(), conclusion="neutral", degraded_reason="no_diff",
    )
    cleared = dispatch._corpus_only_evaluation(
        evaluation, corpus_paths=(CORPUS_PATH,), unreviewed_paths=(),
    )
    assert cleared.degraded_reason is None
    assert cleared.conclusion == "success"
    assert verdict_event(cleared, conclusion="success", vouched=True) == "APPROVE"
    # #1569: an unfinished security pass leaves the review unvouched.
    assert verdict_event(cleared, conclusion="success", vouched=False) == "COMMENT"
    # An unreviewed path still withholds: unchanged evaluation.
    assert dispatch._corpus_only_evaluation(
        evaluation, corpus_paths=(CORPUS_PATH,), unreviewed_paths=(DATA_PATH,),
    ) is evaluation
    # No corpus declared: unchanged.
    assert dispatch._corpus_only_evaluation(
        evaluation, corpus_paths=(), unreviewed_paths=(),
    ) is evaluation
    # A standing finding still withholds: unchanged.
    with_finding = CodeReviewEvaluation(
        findings=(_finding("src/app.py", "null-deref"),),
        conclusion="neutral", degraded_reason="no_diff",
    )
    assert dispatch._corpus_only_evaluation(
        with_finding, corpus_paths=(CORPUS_PATH,), unreviewed_paths=(),
    ) is with_finding


def test_funnel_ignores_non_string_corpus_globs():
    # Elder high on #2273: corpus_globs reaching the funnel are validated
    # before path_matches sees them; a non-string entry is dropped, never
    # matched and never raises, while real string globs still drop.
    evaluation = CodeReviewEvaluation(
        findings=(
            _finding(CORPUS_PATH, "sql-injection", "critical"),
            _finding("src/app.py", "null-deref"),
        ),
        conclusion="failure",
    )
    filtered = filter_findings(
        evaluation, {}, {"corpus_globs": ("plants/**", 123, None)},
    ).evaluation
    assert [(f.rule_name, f.file) for f in filtered.findings] == [
        ("null-deref", "src/app.py"),
    ]


def test_apply_repo_config_names_all_corpus_paths_in_one_note():
    # Independent review on #2273, should-fix: the note is built once, so config problems
    # are not duplicated and corpus paths are named in a single sentence.
    import personas.code_reviewer.dispatch as dispatch

    cfg = rc.RepoConfig(
        corpus=("plants/**",), problems=("bad key `x` is not known",),
    )
    _kept, _cfg, note, _ignored = dispatch._apply_repo_config(
        (_Hunk(CORPUS_PATH), _Hunk("src/app.py")), {}, 0, "o", "r",
        config=cfg, corpus_paths=(CORPUS_PATH, "plants/other.py"),
    )
    assert note.count("bad key") == 1
    assert note.count("treated as labeled defect corpus") == 1
    assert CORPUS_PATH in note and "plants/other.py" in note


def test_corpus_wins_over_ignore_for_an_overlapping_path():
    # Independent review on #2273, should-fix: one precedence rule. A path matching both
    # `ignore` and `corpus` is corpus: named as corpus data, not ignored,
    # consistent with _unreviewed_paths treating corpus as reviewed.
    import personas.code_reviewer.dispatch as dispatch

    cfg = rc.RepoConfig(ignore=("plants/**",), corpus=("plants/**",))
    kept, _cfg, note, ignored = dispatch._apply_repo_config(
        (_Hunk(CORPUS_PATH), _Hunk("src/app.py")), {}, 0, "o", "r", config=cfg,
    )
    assert [h.file_path for h in kept] == ["src/app.py"]
    assert ignored == ()
    assert "corpus" in note


def test_malformed_scalar_is_never_read_as_individual_globs():
    # The contract is a list of globs. Iterating a scalar would turn its
    # double wildcard into two separate patterns and suppress unrelated paths.
    finding = _finding("src/app.py", "null-deref")
    evaluation = CodeReviewEvaluation(findings=(finding,), conclusion="failure")
    for invalid in ("plants/**", 42, {"**": "invalid"}):
        result = filter_findings(evaluation, {}, {"corpus_globs": invalid})
        assert result.evaluation.findings == (finding,)
