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
    raw = "Issue #42 at 2026-12-01T11:34:00 by @someone, hash a1b2c3d4e5f6, count 16780240"
    norm = normalize_text(raw)
    assert "42" not in norm
    assert "2026-12-01" not in norm
    assert "11:34" not in norm
    assert "someone" not in norm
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
        {
            "number": 1,
            "title": "Build failed",
            "body": "exit code 1",
            "html_url": "https://github.com/o/r/issues/1",
        },
        {
            "number": 2,
            "title": "Unrelated",
            "body": "something else",
            "html_url": "https://github.com/o/r/issues/2",
        },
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
        {
            "number": 1,
            "title": "Build failed",
            "body": "exit code 1",
            "html_url": "https://github.com/o/r/issues/1",
        },
        {
            "number": 2,
            "title": "Deploy failed",
            "body": "exit code 2",
            "html_url": "https://github.com/o/r/issues/2",
        },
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
        {
            "number": 1,
            "title": "Build failed",
            "body": "exit 1",
            "html_url": "https://github.com/o/r/issues/1",
            "pull_request": {},
        },
        {
            "number": 2,
            "title": "Build failed",
            "body": "exit 1",
            "html_url": "https://github.com/o/r/issues/2",
        },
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


def _letters(i):
    """A word unique to i with no digits, so normalize_text keeps it apart."""
    word = ""
    while True:
        word = chr(ord("a") + i % 26) + word
        i //= 26
        if i == 0:
            return word


def test_find_similar_issues_caps_scan():
    # Filler issues share no word with the candidate. Issue 1 and issue 150
    # both repeat the candidate exactly; only the first 100 are scanned.
    many_issues = [
        {
            "number": i,
            "title": f"Filler {_letters(i)}",
            "body": "unrelated",
            "html_url": f"https://github.com/o/r/issues/{i}",
        }
        for i in range(600)
    ]
    for i in (1, 150):
        many_issues[i] = dict(
            many_issues[i], title="Crash in parser", body="stack overflow"
        )

    with patch("similar_issues.paginate_all", return_value=many_issues):
        hits = find_similar_issues(
            token="tok",
            owner="o",
            repo="r",
            candidate_title="Crash in parser",
            candidate_body="stack overflow",
            max_issues=100,
        )

    assert [h.number for h in hits] == [1]
    assert hits[0].tier == "exact"


def test_find_similar_issues_gray_band_disabled_by_default():
    issues = [
        {
            "number": 1,
            "title": "Completely different",
            "body": "unrelated text",
            "html_url": "https://github.com/o/r/issues/1",
        },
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


class _FakeEmbedder:
    """The candidate (text starting "Build failed") gets one vector, every
    existing issue another."""

    def __init__(self, candidate, existing):
        self.candidate = candidate
        self.existing = existing

    def encode(self, texts):
        return [
            self.candidate if t.startswith("Build failed") else self.existing
            for t in texts
        ]


def _gray_band(issue_vector):
    issues = [
        {
            "number": 7,
            "title": "Completely different",
            "body": "unrelated text",
            "html_url": "https://github.com/o/r/issues/7",
        },
    ]
    embedder = _FakeEmbedder([1.0, 0.0, 0.0], issue_vector)
    with patch("similar_issues.paginate_all", return_value=issues):
        return find_similar_issues(
            token="tok",
            owner="o",
            repo="r",
            candidate_title="Build failed",
            candidate_body="exit 1",
            enable_gray_band=True,
            embedder=embedder,
        )


def test_gray_band_scores_an_aligned_embedding_without_numpy():
    hits = _gray_band([2.0, 0.0, 0.0])
    assert [h.number for h in hits] == [7]
    assert hits[0].tier == "gray"
    assert abs(hits[0].score - 1.0) < 1e-6


def test_gray_band_skips_an_opposed_embedding():
    assert _gray_band([-1.0, 0.0, 0.0]) == []


def test_gray_band_skips_an_embedding_of_another_length():
    assert _gray_band([1.0, 0.0]) == []


__all__ = [
    "test_find_similar_issues_caps_scan",
    "test_find_similar_issues_empty",
    "test_find_similar_issues_exact_match",
    "test_find_similar_issues_gray_band_disabled_by_default",
    "test_find_similar_issues_lexical_match",
    "test_find_similar_issues_skips_pull_requests",
    "test_gray_band_scores_an_aligned_embedding_without_numpy",
    "test_gray_band_skips_an_embedding_of_another_length",
    "test_gray_band_skips_an_opposed_embedding",
    "test_lexical_similarity_disjoint",
    "test_lexical_similarity_empty",
    "test_lexical_similarity_identical",
    "test_lexical_similarity_partial",
    "test_normalize_text_lowercase_and_collapse",
    "test_normalize_text_numbers_hashes_timestamps_names",
    "test_signature_key_different_for_different_text",
    "test_signature_key_stable",
]
