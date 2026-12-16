"""A finding about API compatibility is not a claim that code reads backwards (#2103).

The text half of a direction claim matches "backward" or "backwards", so the
ordinary phrase about compatibility matched it too. These cases pin the line:
compatibility wording is not a direction claim, while a loop or a condition
that really reads backwards still is, and a reverse proxy still is not.
"""

from __future__ import annotations

import pytest

from direction_claims import is_direction_claim


@pytest.mark.parametrize(
    "text",
    [
        "This change is not backwards compatible with v1 clients.",
        "Keeps backward compatibility with the old API.",
        "Breaks backwards-compatible callers",
        "Adds a backward-compatible shim",
    ],
)
def test_backwards_compatibility_is_not_a_direction_claim(text: str) -> None:
    assert is_direction_claim("style", text) is False


@pytest.mark.parametrize(
    "text",
    [
        "The loop runs backwards over the list.",
        "walks the list backward",
        "The condition is inverted.",
        "this is the opposite of intent",
    ],
)
def test_a_loop_or_condition_read_backwards_is_still_a_direction_claim(text: str) -> None:
    assert is_direction_claim("style", text) is True


def test_a_reverse_proxy_is_still_not_a_direction_claim() -> None:
    assert is_direction_claim("missing-timeout", "a reverse proxy times out") is False
