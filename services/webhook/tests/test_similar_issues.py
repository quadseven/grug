"""Tests for services/_shared/similar_issues.py."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

# services/_shared is not on the default path; add it like the webhook
# conftest adds services/webhook.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "_shared"))

from similar_issues import (
    find_similar_issues,
    lexical_similarity,
    normalize_text,
    signature_key,
)


def test_normalize_text_numbers_hashes_timestamps_names():
    raw = "Issue #42 at 2026-12-01T11:34:00 by @evan, hash a1b2c3d4e5f6, count 16780240"
    norm = normalize_text(raw)
    assert "42" not in norm
    assert "2026-12-01" not in norm
    assert "11:34" not in norm
    assert "evan" not in norm
    assert "a1b2c3d4e5f6" not in norm
    assert "16780240" not in norm
    assert "<num>" in norm
    assert "<ts>" in norm
    assert "<user>" in norm
    assert "<hash>" in norm


def test_normalize_text_lowercase_and_collapse():
    assert normalize_text("Hello   WORLD!!!") == "hello world"


def test_lexical_similarity_identical():
    assert lexical_similarity("hello world", "hello world") == 1.0


def test_lexical_similarity_disjoint():
    assert lexical_similarity("hello world", "foo bar") == 0.0


def test_lexical_similarity_partial():
    s = lexical_similarity("the quick brown fox", "the quick brown dog")
    assert 0.0 < s < 1.0


def test_lexical_similarity_empty():
    assert lexical_similarity("", "hello") == 0.0
    assert lexical_similarity("hello", "") == 0.0
    assert lexical_similarity("", "") == 0.0


def test_signature_key_stable():
    issue = {"title": "Build failed", "body": "exit code 1"}
    k1 = signature_key(issue)
    k2 = signature_key(issue)
    assert k1 == k2
    assert len(k1) == 16


def test_signature_key_different_for_different_text():
    k1 = signature_key({"title": "Build failed", "body": "exit 1"})
    k2 = signature_key({"title": "Build succeeded", "body": "exit 0"})
    assert k1 != k2


def test_find_similar_issues_exact_match():
    issues = [
        {"number": 1, "title": "Build failed", "body": "exit code 1", "html_url": "https://github.com/o/r/issues/1"},
        {"number": 2, "title": "Unrelated", "body": "something else", "html_url": "https://github.com/o/r/issues/2"},
    ]

    with patch("similar_issues.paginate_all", return_value=issues):
        hits = find_similar_issues(
            token="tok",
            owner="o",
            repo="r",
            candidate_title="Build failed",
            candidate_body="exit code 1",
        )

    assert len(hits) == 1
    assert hits[0].number == 1
    assert hits[0].tier == "exact"
    assert hits[0].score == 1.0


def test_find_similar_issues_lexical_match():
    issues = [
        {"number": 1, "title": "Build failed", "body": "exit code 1", "html_url": "https://github.com/o/r/issues/1"},
        {"number": 2, "title": "Deploy failed", "body": "exit code 2", "html_url": "https://github.com/o/r/issues/2"},
    ]

    with patch("similar_issues.paginate_all", return_value=issues):
        hits = find_similar_issues(
            token="tok",
            owner="o",
            repo="r",
            candidate_title="Build failed",
            candidate_body="exit code 1",
        )

    # Issue 1 is exact, issue 2 is lexical (shared "failed", "exit", "code")
    assert len(hits) == 2
    assert hits[0].number == 1  # exact first
    assert hits[0].tier == "exact"
    assert hits[1].number == 2
    assert hits[1].tier == "lexical"
    assert 0.0 < hits[1].score < 1.0


def test_find_similar_issues_skips_pull_requests():
    issues = [
        {"number": 1, "title": "Build failed", "body": "exit 1", "html_url": "https://github.com/o/r/issues/1", "pull_request": {}},
        {"number": 2, "title": "Build failed", "body": "exit 1", "html_url": "https://github.com/o/r/issues/2"},
    ]

    with patch("similar_issues.paginate_all", return_value=issues):
        hits = find_similar_issues(
            token="tok",
            owner="o",
            repo="r",
            candidate_title="Build failed",
            candidate_body="exit 1",
        )

    assert len(hits) == 1
    assert hits[0].number == 2


def test_find_similar_issues_empty():
    with patch("similar_issues.paginate_all", return_value=[]):
        hits = find_similar_issues(
            token="tok",
            owner="o",
            repo="r",
            candidate_title="Anything",
        )

    assert hits == []


def test_find_similar_issues_caps_scan():
    many_issues = [
        {"number": i, "title": f"Issue {i}", "body": "body", "html_url": f"https://github.com/o/r/issues/{i}"}
        for i in range(600)
    ]

    with patch("similar_issues.paginate_all", return_value=many_issues):
        hits = find_similar_issues(
            token="tok",
            owner="o",
            repo="r",
            candidate_title="Issue 1",
            candidate_body="body",
            max_issues=100,
        )

    # Only first 100 scanned; issue 1 is in there (exact match)
    assert len(hits) == 1
    assert hits[0].number == 1


def test_find_similar_issues_gray_band_disabled_by_default():
    issues = [
        {"number": 1, "title": "Completely different", "body": "unrelated text", "html_url": "https://github.com/o/r/issues/1"},
    ]

    with patch("similar_issues.paginate_all", return_value=issues):
        hits = find_similar_issues(
            token="tok",
            owner="o",
            repo="r",
            candidate_title="Build failed",
            candidate_body="exit 1",
            enable_gray_band=False,
        )

    # No lexical overlap, gray band disabled → no hits
    assert hits == []


__all__ = [
    "test_normalize_text_numbers_hashes_timestamps_names",
    "test_normalize_text_lowercase_and_collapse",
    "test_lexical_similarity_identical",
    "test_lexical_similarity_disjoint",
    "test_lexical_similarity_partial",
    "test_lexical_similarity_empty",
    "test_signature_key_stable",
    "test_signature_key_different_for_different_text",
    "test_find_similar_issues_exact_match",
    "test_find_similar_issues_lexical_match",
    "test_find_similar_issues_skips_pull_requests",
    "test_find_similar_issues_empty",
    "test_find_similar_issues_caps_scan",
    "test_find_similar_issues_gray_band_disabled_by_default",
]
