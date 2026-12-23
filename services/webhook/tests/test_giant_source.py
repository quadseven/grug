"""Giant Python files do not fill the consumer (#2232).

The limit, its table and the rule "too large is unknown, never clean" come
from the ticket. Most tests lower the limit, so that a fixture stays short.
"""

from __future__ import annotations

import ast
import gc
import threading
import weakref
from types import SimpleNamespace

import pytest
import review_evidence
import source_parse
from personas.code_reviewer import dispatch
from personas.code_reviewer.complexity import recorded_score_is_current, scan_complexity_full
from personas.code_reviewer.criteria_coverage import scan_criteria_coverage
from personas.code_reviewer.diff_parser import DiffHunk
from personas.code_reviewer.docstrings import find_docstring_targets
from personas.code_reviewer.elder_review import ReviewJobCancelled
from personas.code_reviewer.linked_issue import build_linked_issue_context
from personas.code_reviewer.persona import CodeReviewEvaluation
from personas.code_reviewer.test_generation import find_test_targets
from review_evidence import Hunk, assemble_evidence

_LIMIT = 4_000
_TANGLED = "def tangled(x):\n" + "".join(
    f"    if x == {i}:\n        x += {i}\n" for i in range(25)
) + "    return x\n"


def _padded(source: str, chars: int) -> str:
    """`source` with a trailing comment that makes it exactly `chars` long."""
    return source + "#" * (chars - len(source))


@pytest.fixture
def small_limit(monkeypatch):
    monkeypatch.setattr(source_parse, "GIANT_SOURCE_CHARS", _LIMIT)


@pytest.fixture
def parsed(monkeypatch):
    """Weak references to every tree `source_parse` makes, with its thread."""
    trees: list[tuple[weakref.ref, str]] = []
    real = ast.parse

    def parse(source, *args, **kwargs):
        tree = real(source, *args, **kwargs)
        trees.append((weakref.ref(tree), threading.current_thread().name))
        return tree

    monkeypatch.setattr(source_parse.ast, "parse", parse)
    return trees


def _hunk(path: str) -> DiffHunk:
    return DiffHunk(
        file_path=path, new_start=2, new_lines=frozenset({2}),
        body="@@ -2,0 +2,1 @@\n+    if x == 0:\n",
    )


# --- the limit --------------------------------------------------------------


def test_the_limit_is_512_kib_and_a_file_at_it_is_still_ordinary():
    """#2232's table: a parse peaks near 29 MiB at 512 KiB, 174 at 2.6 MiB."""
    assert source_parse.GIANT_SOURCE_CHARS == 512 * 1024
    assert not source_parse.is_giant("x" * (512 * 1024))
    assert source_parse.is_giant("x" * (512 * 1024 + 1))


def test_only_the_giant_file_goes_unmeasured(small_limit):
    """One character over the limit is skipped, one at the limit is not, and
    the skipped file does not take the other one with it."""
    scan = scan_complexity_full(
        (_hunk("giant.py"), _hunk("ordinary.py")),
        {"giant.py": _padded(_TANGLED, _LIMIT + 1), "ordinary.py": _padded(_TANGLED, _LIMIT)},
    )
    assert [f.file for f in scan.findings] == ["ordinary.py"]
    assert [(u.file, u.chars) for u in scan.unmeasured] == [("giant.py", _LIMIT + 1)]


def test_a_giant_base_skips_the_head_too(small_limit):
    """Without its base an old tangled function would look new and open a
    medium thread, so head and base are skipped together."""
    scan = scan_complexity_full(
        (_hunk("a.py"),), {"a.py": _TANGLED},
        base_contents={"a.py": _padded(_TANGLED, _LIMIT + 1)},
    )
    assert scan.findings == () and scan.suppressed == ()
    assert [u.file for u in scan.unmeasured] == ["a.py"]


def test_a_base_file_that_is_not_python_is_never_parsed(parsed):
    scan_complexity_full(
        (_hunk("a.cpp"),), {"a.cpp": "int x;"}, base_contents={"a.cpp": "int x;"},
    )
    assert parsed == []


# --- unknown is said, never read as clean -----------------------------------


def test_the_review_says_which_file_was_not_judged_and_why(small_limit, caplog):
    body = "Closes #5\n\nAdds the rule."
    criteria = build_linked_issue_context(
        body, fetch_issue=lambda _n: "## Acceptance criteria\n\n- [ ] The rule cites #4242.\n",
    )

    def judge(source: str) -> tuple[str, frozenset[str]]:
        skipped: list[tuple[str, str]] = []
        context = {
            "title": "t", "body": body, "repo": "o/r", "pr_number": 7,
            "linked_issue_context": criteria,
        }
        dispatch._merge_lane_work(
            CodeReviewEvaluation(findings=(), conclusion="success"),
            (_hunk("a.py"),), "", {"a.py": source}, {}, context,
            correctness_only=False, skipped=skipped, inputs_complete=True,
        )
        return dispatch._analyzer_skip_note(skipped), context["lane_work_measured"]

    note, measured = judge(_padded(_TANGLED, _LIMIT))
    assert note == "" and "criteria-coverage" in measured

    with caplog.at_level("INFO"):
        note, measured = judge(_padded(_TANGLED, _LIMIT + 1))
    assert "criteria-coverage (`a.py` was not parsed: 3 KiB, over the 3 KiB limit)" in note
    # Not measured, so an earlier thread of that rule stands (grug#2156).
    assert "criteria-coverage" not in measured
    logged = [r for r in caplog.records if r.msg == "code_review_criteria_not_judged"]
    assert [(r.path, r.chars) for r in logged] == [("a.py", _LIMIT + 1)]


def test_the_review_says_that_complexity_was_not_measured(small_limit, monkeypatch, caplog):
    monkeypatch.setattr(dispatch, "_repo_complexity_caps", lambda *_: (15, 25))
    skipped: list[tuple[str, str]] = []
    evaluation = CodeReviewEvaluation(findings=(), conclusion="success")
    with caplog.at_level("INFO"):
        dispatch._review_complexity(
            SimpleNamespace(installation_id=1, repo={"id": 2}, pr_name="o/r#7"),
            SimpleNamespace(hunks=(_hunk("a.py"),)),
            SimpleNamespace(
                file_contents={"a.py": _padded(_TANGLED, _LIMIT + 1)}, base_file_contents={},
            ),
            evaluation, correctness_only=False, skipped=skipped,
        )
    assert "complexity (`a.py` was not parsed:" in dispatch._analyzer_skip_note(skipped)
    logged = [r for r in caplog.records if r.msg == "code_review_complexity_not_measured"]
    assert [(r.path, r.chars) for r in logged] == [("a.py", _LIMIT + 1)]


def test_the_offers_name_a_giant_file_as_skipped(small_limit):
    diff = (
        "diff --git a/giant.py b/giant.py\n--- a/giant.py\n+++ b/giant.py\n"
        "@@ -1,0 +2,1 @@\n+    if x == 0:\n"
    )
    contents = {"giant.py": _padded(_TANGLED, _LIMIT + 1)}
    expected = ([], [("giant.py", "Python file is too large to parse")])
    assert find_docstring_targets(diff, contents) == expected
    assert find_test_targets(diff, contents) == expected


def test_criteria_coverage_reads_a_giant_file_as_not_parsed(small_limit, parsed):
    scan_criteria_coverage(
        (_hunk("giant.py"),), {"giant.py": _padded(_TANGLED, _LIMIT + 1)},
        criteria=(), pr_title="t", pr_body="b",
    )
    assert parsed == []


def test_a_recorded_score_stands_when_the_giant_file_was_not_parsed(small_limit, monkeypatch):
    """The turn did not come: the old finding is neither confirmed nor gone."""
    monkeypatch.setattr(source_parse, "GIANT_PARSE_WAIT_S", 0.01)
    message = "Function `gone` too tangled -- cyclomatic 26 (cap 15)."
    giant = _padded(_TANGLED, _LIMIT + 1)
    assert recorded_score_is_current(message, giant) is False  # parsed: it is gone
    with source_parse._GIANT_PARSE:
        assert recorded_score_is_current(message, giant) is True


# --- one parse per review, and the tree is let go ---------------------------


def _evidence(source: str):
    hunks = [
        Hunk("big.py", f"@@ -{n},1 +{n},2 @@\n         x = 1\n+        x = {n}\n")
        for n in (900, 905, 910)
    ]
    return assemble_evidence(hunks, file_contents={"big.py": source})


def _big_source() -> str:
    return "def outer(\n    now,\n):\n" + "    x = 1\n" * 1_000


def test_a_review_parses_a_large_file_once_for_all_hunks_and_prompts(small_limit, parsed):
    evidence = _evidence(_big_source())
    first = evidence.reviewer_view().text
    assert first.count("ENCLOSING SCOPE") == 3 and "2:     now," in first
    assert evidence.reviewer_view().text == first
    evidence.reviewer_composition()
    evidence.judge_view()
    evidence.scoped_to(["big.py"]).reviewer_view()
    assert len(parsed) == 1
    gc.disable()
    try:
        assert parsed[0][0]() is None, "the tree outlived the parse"
    finally:
        gc.enable()


@pytest.mark.parametrize("ending", [None, RuntimeError, ReviewJobCancelled])
def test_the_signature_text_goes_with_the_review(small_limit, ending):
    class Review:
        """Stands in for the review that holds the evidence."""

    alive: list[weakref.ref] = []

    def run():
        review = Review()
        review.evidence = _evidence(_big_source())
        review.evidence.reviewer_view()
        alive.append(weakref.ref(review))
        signatures = review.evidence.signatures["big.py"]
        assert all(isinstance(text, str) for text in signatures.values())
        if ending is not None:
            raise ending("over")

    try:
        run()
    except (RuntimeError, ReviewJobCancelled):
        pass
    gc.collect()
    assert alive[0]() is None
    # Nothing in the module kept the text either.
    assert not [
        name for name, value in vars(review_evidence).items()
        if isinstance(value, dict) and "big.py" in value
    ]


@pytest.mark.parametrize("ending", [None, RuntimeError, ReviewJobCancelled])
def test_tree_and_turn_are_given_back_on_every_way_out(small_limit, parsed, ending):
    held: list[BaseException] = []

    def read(tree: ast.Module) -> int:
        if ending is not None:
            raise ending("over")
        return len(tree.body)

    giant = _padded("x = 1\n", _LIMIT + 1)
    if ending is None:
        assert source_parse.with_parsed(giant, read) == 1
    else:
        with pytest.raises(ending) as caught:
            source_parse.with_parsed(giant, read)
        held.append(caught.value)  # someone keeps the error, and its traceback
    assert parsed[0][0]() is None
    assert source_parse._GIANT_PARSE.acquire(blocking=False)
    source_parse._GIANT_PARSE.release()


def test_a_giant_file_that_is_not_python_gives_its_turn_back(small_limit):
    with pytest.raises(SyntaxError):
        source_parse.with_parsed(_padded("def (\n", _LIMIT + 1), len)
    assert not source_parse._GIANT_PARSE.locked()


# --- one giant parse at a time ----------------------------------------------


def test_four_reviews_parse_one_giant_file_at_a_time_on_one_thread(small_limit, parsed):
    running, most, guard = [0], [0], threading.Lock()

    def read(_tree) -> bool:
        with guard:
            running[0] += 1
            most[0] = max(most[0], running[0])
        threading.Event().wait(0.02)
        with guard:
            running[0] -= 1
        return True

    giant = _padded("x = 1\n", _LIMIT + 1)
    results: list[bool] = []
    threads = [
        threading.Thread(target=lambda: results.append(source_parse.with_parsed(giant, read)))
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert results == [True] * 4
    assert most == [1]
    assert len({name for _tree, name in parsed}) == 1


def test_a_wait_ends_and_the_prompt_says_unknown(small_limit, monkeypatch, caplog):
    monkeypatch.setattr(source_parse, "GIANT_PARSE_WAIT_S", 0.01)
    evidence = _evidence(_big_source())
    with source_parse._GIANT_PARSE:
        text = evidence.reviewer_view().text
    assert text.count("ENCLOSING SCOPE UNKNOWN") == 3
    assert "do not report it as undefined" in text
    # Said once in the log, with path and size, and not waited for again.
    logged = [r for r in caplog.records if r.msg == "giant_source_parse_not_run"]
    assert [(r.path, r.chars) for r in logged] == [("big.py", len(_big_source()))]
    assert evidence.judge_view().text.count("ENCLOSING SCOPE UNKNOWN") == 3
    assert len([r for r in caplog.records if r.msg == "giant_source_parse_not_run"]) == 1


def test_an_ordinary_file_waits_for_nobody(small_limit):
    with source_parse._GIANT_PARSE:
        assert source_parse.with_parsed("x = 1\n", lambda tree: len(tree.body)) == 1


def test_the_wait_is_a_small_part_of_a_review():
    """#2232: at most three parses are ahead, a few seconds each; a review has
    800s, and its file waits once."""
    assert source_parse.GIANT_PARSE_WAIT_S == 30.0
