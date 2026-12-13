"""redact_secrets masks every GitHub token prefix, not only ghp_ and ghs_."""

from __future__ import annotations

from redact import redact_secrets


def test_oauth_user_and_refresh_tokens_are_redacted():
    for prefix in ("gho_", "ghu_", "ghr_"):
        assert redact_secrets("x " + prefix + "A" * 36 + " y") == "x [REDACTED:github-token] y"


def test_app_tokens_are_still_redacted():
    assert redact_secrets("x ghs_" + "A" * 36 + " y") == "x [REDACTED:github-token] y"
    assert redact_secrets("x ghp_" + "A" * 36 + " y") == "x [REDACTED:github-pat] y"


def test_a_short_token_is_left_alone():
    text = "x gho_" + "A" * 35 + " y"
    assert redact_secrets(text) == text
