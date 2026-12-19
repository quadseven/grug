"""The committed escaped-origin replay set and its clean controls (#1568)."""

from pathlib import Path

from elder_eval.corpus import build_cases, parse_control_refs
from ledger import parse_jsonl

_EVAL = Path(__file__).resolve().parents[1] / "elder_eval"


def _cases():
    rows = parse_jsonl((_EVAL / "escape_replay.ndjson").read_text())
    controls = parse_control_refs((_EVAL / "escape_controls.ndjson").read_text())
    return rows, controls, build_cases(rows, clean_controls=controls)


def test_every_escaped_origin_is_a_scorable_pre_fix_case():
    rows, _, cases = _cases()
    escaped = [case for case in cases if not case.clean_control]
    assert {case.pr for case in escaped} == {row.pr for row in rows}
    assert all(case.scorable and case.expected_classes for case in escaped)
    assert all(case.anchor_head_sha for case in escaped)


def test_each_escaped_origin_has_its_own_clean_control():
    rows, controls, cases = _cases()
    clean = [case for case in cases if case.clean]
    assert len(clean) == len(controls) == len({row.pr for row in rows})
    assert not {pr for _, pr in controls} & {row.pr for row in rows}
