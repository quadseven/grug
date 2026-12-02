"""Report-only change gate for Elder's replay scores (grug#1568).

A change to Elder's prompt, model or replay harness reports how the
recorded replay's precision, recall and false-positive rate moved before it
merges. The numbers come from the committed `baseline.json` at the PR's
base and at its head: a prompt change must already re-record the baseline
in the same PR (`gate.py`), so the two files hold the replay before and
after the change. Nothing here calls a model, and nothing here blocks a
merge: `report.elder-replay-deltas.yml` prints the report to the run's job
summary. Making a threshold blocking is a separate decision.

Rates per baseline entry:
- recall = `overall_catch`.
- precision = 1 - `noise_rate` (noise is the share of findings that were
  false positives; 1.0 when nothing was emitted, the SAST convention).
- FPR = `clean_cases_flagged` / `clean_cases_scored`: clean cases (nothing
  to catch) that drew a finding. Entries recorded before these counts
  existed report it as not recorded rather than as zero.

    python -m elder_eval.change_gate --base BASE.json --head HEAD.json
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from pathlib import Path

from .scoring import model_identity

METRICS = ("precision", "recall", "fpr")
_HEADERS = ("backend", "model", "precision", "recall", "FPR")


def _rate(entry: Mapping, key: str) -> float:
    value = entry.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{key} is {value!r}, not a number")
    if not 0.0 <= value <= 1.0:
        raise ValueError(f"{key} is {value}, outside 0..1")
    return float(value)


def _fpr(entry: Mapping) -> float | None:
    if "clean_cases_scored" not in entry and "clean_cases_flagged" not in entry:
        return None
    clean, flagged = entry.get("clean_cases_scored"), entry.get("clean_cases_flagged")
    for name, value in (("clean_cases_scored", clean), ("clean_cases_flagged", flagged)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} is {value!r}, not a count")
    if flagged > clean:
        raise ValueError(f"clean_cases_flagged {flagged} > clean_cases_scored {clean}")
    return flagged / clean if clean else None


def replay_rates(entry: Mapping) -> dict[str, float | None]:
    """Precision, recall and FPR of one baseline backend entry. FPR is None
    when the entry has no clean cases on record. Raises TypeError or
    ValueError on a malformed entry: a bad file must not report as a zero."""
    return {
        "precision": 1.0 - _rate(entry, "noise_rate"),
        "recall": _rate(entry, "overall_catch"),
        "fpr": _fpr(entry),
    }


def _model(entry: Mapping) -> str:
    return model_identity(entry) or str(entry.get("model") or "unknown")


def _cell(base: float | None, head: float | None) -> str:
    if base is None or head is None:
        known = base if head is None else head
        shown = "not recorded" if known is None else f"{known:.2f}"
        return f"{shown} -> not recorded" if head is None else f"not recorded -> {shown}"
    return f"{base:.2f} -> {head:.2f} ({head - base:+.2f})"


def _row(name: str, base: Mapping | None, head: Mapping | None) -> tuple[list[str], str | None]:
    """One table row for `name`, and a note when its models differ."""
    if head is None:
        return [name, _model(base), "removed", "removed", "removed"], None
    head_rates = replay_rates(head)
    if base is None:
        cells = [
            "new: " + ("not recorded" if v is None else f"{v:.2f}")
            for v in (head_rates[m] for m in METRICS)
        ]
        return [name, _model(head), *cells], None
    base_rates = replay_rates(base)
    cells = [_cell(base_rates[m], head_rates[m]) for m in METRICS]
    base_model, head_model = _model(base), _model(head)
    if base_model == head_model:
        return [name, head_model, *cells], None
    note = (
        f"`{name}` measured different models ({base_model} -> {head_model}): "
        "its deltas compare two models, not a regression of one."
    )
    return [name, f"{base_model} -> {head_model}", *cells], note


def _backends(baseline: Mapping | None) -> Mapping:
    if baseline is None:
        return {}
    backends = baseline.get("backends")
    if not isinstance(backends, Mapping):
        raise TypeError("baseline has no backends object")
    return backends


def render_report(base: Mapping | None, head: Mapping) -> str:
    """The markdown report of `head` against `base` (None = no baseline at
    the base, e.g. the first record)."""
    base_backends, head_backends = _backends(base), _backends(head)
    lines = ["## Elder replay deltas (report only, blocks nothing)", ""]
    if base is None:
        lines.append("There is no baseline at the base, so every entry is new.")
    elif base.get("prompt_sha") != head.get("prompt_sha"):
        lines.append("The prompt changed and the baseline was re-recorded in this PR.")
    elif base == head:
        lines.append(
            "The baseline was not re-recorded in this PR, so every delta is zero "
            "by construction. A model or harness change shows its effect only "
            "after `benchmark.elder-eval` records a new baseline and it is "
            "committed here."
        )
    else:
        lines.append("The prompt is unchanged and the baseline was re-recorded in this PR.")
    lines += ["", "| " + " | ".join(_HEADERS) + " |", "|" + "---|" * len(_HEADERS)]
    notes: list[str] = []
    for name in sorted(set(base_backends) | set(head_backends)):
        row, note = _row(name, base_backends.get(name), head_backends.get(name))
        lines.append("| " + " | ".join(row) + " |")
        if note:
            notes.append(note)
    if any(replay_rates(e)["fpr"] is None for e in head_backends.values()):
        notes.append(
            "FPR is not recorded for an entry recorded before clean-case counts "
            "existed; the next `--record` run adds it."
        )
    if notes:
        lines += ["", *(f"- {n}" for n in notes)]
    return "\n".join(lines) + "\n"


def _load(path: Path) -> dict:
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise TypeError("baseline is not a JSON object")
    return data


def main(argv: list[str] | None = None) -> int:
    """Print the report. Exit 0 whatever the deltas; exit 2 when the head
    baseline (or a base one that exists) cannot be read."""
    parser = argparse.ArgumentParser(prog="python -m elder_eval.change_gate")
    parser.add_argument("--base", type=Path, required=True, help="baseline.json at the PR base; may be absent")
    parser.add_argument("--head", type=Path, required=True, help="baseline.json at the PR head")
    args = parser.parse_args(argv)
    try:
        base = _load(args.base) if args.base.exists() else None
        head = _load(args.head)
        report = render_report(base, head)
    except (OSError, TypeError, ValueError) as exc:
        print(f"cannot read the replay baselines ({args.base}, {args.head}): {exc}", file=sys.stderr)
        return 2
    print(report, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
