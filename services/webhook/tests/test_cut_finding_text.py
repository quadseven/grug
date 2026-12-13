"""A finding whose text the model's answer cut off is never published as if
it were whole.

Live shape: the Cave arms decode under a JSON schema, so an unescaped `"`
inside a code quote ends the string. A high finding published as "Grug see
`node=~" and nothing else, and two fixes ended at `settings.get(` and
`{job=`. These fixtures are the trimmed answers, with invented names.
"""
from __future__ import annotations

import json

import llm_client as lc


def _answer(*findings: dict) -> str:
    return json.dumps({"findings": list(findings)})


def _finding(**overrides: object) -> dict:
    base: dict = {
        "path": "render.py", "line": 12, "rule": "inverted-logic",
        "severity": "high", "message": "Grug see the guard read backwards.",
    }
    base.update(overrides)
    return base


def test_a_message_cut_inside_its_first_code_quote_is_not_published() -> None:
    parsed = lc._parse_findings_content(
        _answer(_finding(rule="unvalidated-external-input", message="Grug see `node=~")),
        "cave-model",
    )
    assert parsed.error == ""
    assert parsed.findings == ()


def test_a_message_cut_after_whole_sentences_keeps_them_and_says_so() -> None:
    message = (
        "Grug see the selector built from the node list. The list comes from "
        "the config file unchecked. A name like `a|b"
    )
    parsed = lc._parse_findings_content(_answer(_finding(message=message)), "cave-model")
    (finding,) = parsed.findings
    assert finding.message.startswith(
        "Grug see the selector built from the node list. The list comes from "
        "the config file unchecked."
    )
    assert "`a|b" not in finding.message
    assert "Cut off" in finding.message
    assert finding.severity == "high"


def test_a_fix_that_stops_at_an_open_bracket_is_dropped() -> None:
    for cut in (
        "timeout = settings.get(",
        "max by (node) (rate(disk_free_bytes{job=",
    ):
        parsed = lc._parse_findings_content(
            _answer(_finding(suggestion=cut)), "cave-model",
        )
        (finding,) = parsed.findings
        assert finding.suggestion is None, cut
        assert finding.message == "Grug see the guard read backwards."


def test_whole_text_is_untouched() -> None:
    whole = _finding(
        message="Grug see `if not ok:` guard the write, and ``a`b`` stays.",
        suggestion="items = dict(a=1, b=[2, 3])",
    )
    (finding,) = lc._parse_findings_content(_answer(whole), "cave-model").findings
    assert finding.message == whole["message"]
    assert finding.suggestion == whole["suggestion"]
    # A fix may end on an opener when its brackets still balance.
    (finding,) = lc._parse_findings_content(
        _answer(_finding(suggestion="if (a) and (b) {")), "cave-model",
    ).findings
    assert finding.suggestion == "if (a) and (b) {"


def test_a_message_that_ran_into_the_cap_is_marked() -> None:
    message = "Grug see " + "x" * (lc.MAX_FINDING_MESSAGE_CHARS - len("Grug see "))
    assert len(message) == lc.MAX_FINDING_MESSAGE_CHARS
    (finding,) = lc._parse_findings_content(
        _answer(_finding(message=message)), "cave-model",
    ).findings
    assert finding.message.endswith("[truncated]")
