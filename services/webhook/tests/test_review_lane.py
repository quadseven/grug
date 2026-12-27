"""Elder's review lane is decided from the diff alone (grug#2222, ADR-0029)."""

from __future__ import annotations

import pytest
from personas.code_reviewer.diff_parser import FileChange, file_changes
from personas.code_reviewer.repo_config import RepoConfig, parse_repo_config
from personas.code_reviewer.review_lane import (
    SMALL_DIFF_MAX_FILES,
    SMALL_DIFF_MAX_LINES,
    decide_lane,
    lane_line,
)

_DEFAULT = RepoConfig()


def _c(path: str, added: int = 1, removed: int = 0, previous: str | None = None) -> FileChange:
    status = "renamed" if previous else "modified"
    return FileChange(path, status, previous, None, added, removed)


def _lane(*changes: FileChange, config: RepoConfig = _DEFAULT, labels=()) -> str:
    return decide_lane(changes, config, labels).lane


def _reason(*changes: FileChange, config: RepoConfig = _DEFAULT, labels=()) -> str:
    return decide_lane(changes, config, labels).reason


# --- small diff: both sides of the line and file limits ------------------

def test_the_small_diff_limits_are_fifty_lines_and_five_files():
    assert (SMALL_DIFF_MAX_LINES, SMALL_DIFF_MAX_FILES) == (50, 5)


def test_fifty_changed_lines_is_fast_and_fifty_one_is_full():
    assert _lane(_c("src/app.py", added=30, removed=20)) == "fast"
    assert _reason(_c("src/app.py", added=30, removed=21)) == "large_diff"


def test_lines_count_across_every_file():
    changes = [_c(f"src/m{i}.py", added=10) for i in range(5)]
    assert _lane(*changes) == "fast"
    changes[0] = _c("src/m0.py", added=11)
    assert _lane(*changes) == "full"


def test_five_files_is_fast_and_six_is_full():
    assert _lane(*(_c(f"src/m{i}.py") for i in range(5))) == "fast"
    assert _reason(*(_c(f"src/m{i}.py") for i in range(6))) == "large_diff"


# --- docs only and tests only -----------------------------------------

def test_docs_only_is_fast_at_any_size():
    decision = decide_lane(
        [_c("README.md", added=900), _c("docs/guide.rst", added=400), _c("notes.txt", 80)],
        _DEFAULT, (),
    )
    assert (decision.lane, decision.reason) == ("fast", "docs_only")


def test_docs_plus_one_code_file_is_judged_as_code():
    big_docs = [_c("README.md", added=200), _c("src/app.py", added=1)]
    assert _reason(*big_docs) == "large_diff"
    small = [_c("README.md", added=10), _c("src/app.py", added=1)]
    assert _reason(*small) == "small_diff"


def test_agent_guideline_files_are_not_plain_docs():
    assert _reason(_c("AGENTS.md", added=200)) == "large_diff"
    assert _reason(_c("CLAUDE.md", added=200)) == "large_diff"


@pytest.mark.parametrize("path", [
    "src/notice.py",
    "src/license.js",
    "scripts/readme.sh",
    "app/changelog.ts",
    "src/licence.rs",
])
def test_executable_files_sharing_a_doc_stem_are_not_docs_only(path):
    decision = decide_lane([_c(path, added=200)], _DEFAULT, ())
    assert (decision.lane, decision.reason) == ("full", "large_diff")


@pytest.mark.parametrize("path", [
    "LICENSE", "LICENCE", "NOTICE", "CHANGELOG", "README",
    "LICENSE.md", "NOTICE.txt",
])
def test_plain_doc_and_extensionless_meta_files_remain_docs_only(path):
    decision = decide_lane([_c(path, added=200)], _DEFAULT, ())
    assert (decision.lane, decision.reason) == ("fast", "docs_only")


@pytest.mark.parametrize("path", [
    "tests/test_app.py", "src/app_test.go", "web/src/x.test.tsx", "web/src/x.spec.js",
    "pkg/__tests__/util.js", "services/webhook/tests/fixtures/big.json", "conftest.py",
])
def test_tests_only_is_fast_at_any_size(path):
    assert _reason(_c(path, added=900)) == "tests_only"


def test_tests_plus_one_code_file_is_judged_as_code():
    assert _reason(_c("tests/test_app.py", added=200), _c("src/app.py")) == "large_diff"


def test_an_empty_diff_is_full():
    assert _reason() == "empty_diff"


# --- sensitive paths force the full lane on a one-line change ------------

@pytest.mark.parametrize(("path", "family"), [
    ("src/auth/session.py", "sensitive path"),
    ("lib/crypto_box.py", "sensitive path"),
    ("config/secrets.py", "sensitive path"),
    ("app/credentials.ts", "sensitive path"),
    (".github/workflows/ci.yml", "sensitive path"),
    (".gitlab-ci.yml", "sensitive path"),
    (".circleci/config.yml", "workflow or CI config"),
    ("Makefile", "workflow or CI config"),
    ("infra/pulumi/__main__.py", "deploy or infrastructure"),
    ("deploy/main.tf", "deploy or infrastructure"),
    ("k8s/consumer-deployment.yaml", "deploy or infrastructure"),
    ("services/Dockerfile", "deploy or infrastructure"),
    ("package.json", "dependency manifest"),
    ("uv.lock", "dependency manifest"),
    ("services/api/requirements.txt", "dependency manifest"),
    ("go.sum", "dependency manifest"),
    ("db/migrations/0042_add_col.py", "sensitive path"),
    ("schema/0042_add_col.sql", "migration"),
    (".grug.yaml", "sensitive path"),
])
def test_each_sensitive_family_forces_the_full_lane(path, family):
    decision = decide_lane([_c(path)], _DEFAULT, ())
    assert (decision.lane, decision.reason) == ("full", "sensitive_path")
    assert family in decision.summary


def test_a_repo_security_review_paths_glob_forces_the_full_lane():
    config = parse_repo_config("security_review_paths: ['src/ratesish/**']\n")
    assert _reason(_c("src/ratesish/rates.py"), config=config) == "sensitive_path"
    assert _lane(_c("src/ratesish/rates.py")) == "fast"


def test_one_sensitive_path_in_an_otherwise_tiny_docs_diff_forces_full():
    decision = decide_lane(
        [_c("README.md"), _c("docs/a.md"), _c(".github/workflows/release.yml")], _DEFAULT, (),
    )
    assert (decision.lane, decision.reason) == ("full", "sensitive_path")
    assert "`.github/workflows/release.yml`" in decision.summary


def test_a_doc_about_a_sensitive_topic_is_full():
    assert _reason(_c("docs/auth.md")) == "sensitive_path"


def test_a_rename_out_of_a_sensitive_path_is_full():
    assert _reason(_c("src/plain.py", previous="src/auth/plain.py")) == "sensitive_path"


# --- only the diff decides -------------------------------------------

def test_labels_never_make_a_pr_fast_and_sensitive_makes_it_full():
    big = _c("src/app.py", added=500)
    for labels in (("low-risk",), ("fast-lane",), ("docs",), ("class:trivial",)):
        assert _lane(big, labels=labels) == "full"
    assert _reason(_c("README.md"), labels=("Class:Sensitive",)) == "label_sensitive"


def test_the_classifier_has_no_title_or_body_input():
    # The decision takes changes, config and labels only; an author's words
    # cannot reach it.
    import inspect
    assert list(inspect.signature(decide_lane).parameters) == ["changes", "config", "labels"]


# --- .grug.yaml switch --------------------------------------------------

def test_the_fast_lane_is_on_by_default_and_can_be_turned_off():
    assert parse_repo_config("").elder_fast_lane is True
    off = parse_repo_config("elder_fast_lane: false\n")
    assert off.elder_fast_lane is False and off.problems == ()
    assert _reason(_c("README.md"), config=off) == "config_off"


def test_a_malformed_switch_keeps_the_default_and_is_named():
    config = parse_repo_config("elder_fast_lane: 'nope'\n")
    assert config.elder_fast_lane is True
    assert config.problems == ("`elder_fast_lane` must be true or false",)


# --- parsed from a real diff -------------------------------------------

def test_counts_come_from_the_parsed_diff():
    diff = (
        "diff --git a/src/x.py b/src/x.py\n--- a/src/x.py\n+++ b/src/x.py\n"
        "@@ -1,3 +1,4 @@\n context\n-old\n+new1\n+new2\n"
    )
    decision = decide_lane(file_changes(diff), _DEFAULT, ())
    assert (decision.lane, decision.changed_lines, decision.files) == ("fast", 3, 1)


def test_lane_line_names_the_lane_and_the_rule():
    fast = decide_lane([_c("src/app.py", added=3)], _DEFAULT, ())
    assert lane_line(fast) == (
        "Review lane: fast (small diff, 3 changed line(s) across 1 file(s), within "
        "50 lines across 5 files; no sensitive path). Elder is advisory on this "
        "lane: one shallow pass, and its findings post as comments to answer but "
        "do not fail this check. See ADR-0029."
    )
    full = decide_lane([_c("package.json")], _DEFAULT, ())
    assert lane_line(full) == (
        "Review lane: full (`package.json` is a dependency manifest change). See ADR-0029."
    )
