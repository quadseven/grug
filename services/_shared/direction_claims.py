"""Direction claims: a finding that says code reads backwards (#2077).

A direction claim says a condition is inverted, reversed, flipped or in the
wrong order, so the code does the opposite of its intent. It is the finding
class models most often get backwards themselves: they read a failure branch
as an assertion, miss an early return, or credit a branch with a case it never
reaches. Four were posted on one day (#2077), and each would have been caught
by tracing the quoted condition to what it does.

This module only names the class and the verifier guidance, so the
deterministic check (`verify.check_direction_claims`), the refute gate and the
judge prompt agree on which findings it covers. Pure, no IO.
"""

from __future__ import annotations

import re

# Rule names that are direction claims by definition.
_DIRECTION_RULE_RE = re.compile(
    r"invert|backward|revers|opposite|flipped|swapped|wrong-(?:order|direction|way)"
    r"|stale-test-assertion",
    re.IGNORECASE,
)

# Phrases that make any finding a direction claim. Narrow on purpose: "a
# reverse proxy" or "reverse order of the list" are not claims about logic.
_DIRECTION_TEXT_RE = re.compile(
    r"\bbackwards?\b(?![- ]compat)|\binverted\b|\bthe opposite\b"
    r"|\bopposite (?:order|direction|sense|way|of)\b"
    r"|\bwrong (?:order|direction|way)\b|\breversed\b|\bflipped\b",
    re.IGNORECASE,
)

DIRECTION_GUIDANCE = (
    "A finding that says logic is inverted, backwards, reversed or in the wrong "
    "order is confirmed only after tracing the condition it cites to its "
    "consequence in the provided code. An `if` whose body returns, raises, "
    "fails, skips or counts a failure means the code after it runs only when "
    "the condition is false; a test line that fails when a condition holds "
    "asserts the opposite of that condition. Check which branch each claimed "
    "case actually takes, and whether a guard earlier in the function already "
    "handles it. When the trace shows the code already does what the finding "
    "asks, or the finding cites no condition from the code, it is not a real bug."
)


def is_direction_rule(rule_name: str) -> bool:
    """The rule name itself claims reversed logic."""
    return bool(_DIRECTION_RULE_RE.search(rule_name or ""))


def is_direction_claim(rule_name: str, message: str) -> bool:
    """The rule name or the finding's text claims reversed logic."""
    return is_direction_rule(rule_name) or bool(_DIRECTION_TEXT_RE.search(message or ""))
