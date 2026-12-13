"""Acronym classes stay protected: CSRFToken splits to csrf token."""

from __future__ import annotations

import cave_drawings as cd


def test_an_acronym_before_a_capitalised_word_is_protected():
    for name in ("CSRFToken", "XSSRisk", "SSRFCheck", "MD5Hash", "CVEFix"):
        assert cd.is_protected_finding(name, "") is True, name


def test_an_acronym_class_reads_as_plain_words():
    assert cd._plain_pattern("CSRFToken") == "csrf token"
    assert cd._plain_pattern("MD5Hash") == "md5 hash"
    assert cd._plain_pattern("SQLInjection") == "sql injection"


def test_camel_case_and_ordinary_classes_keep_their_reading():
    for name in ("storedXss", "storedXSS", "unsafeCSRF", "missingAuthCheck", "apiKey"):
        assert cd.is_protected_finding(name, "") is True, name
    for name in ("authorName", "HTTPClient", "tokenBudget", "null-deref"):
        assert cd.is_protected_finding(name, "") is False, name
    assert cd._plain_pattern("storedXss") == "stored xss"
    assert cd._plain_pattern("missing_auth_check") == "missing auth check"
