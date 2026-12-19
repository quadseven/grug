"""Report escaped PRs per 100 merged PRs by origin merge week and author kind."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from escape_rate import AGENT, HUMAN, MergedPull, escape_rates
from ledger import ESCAPE_REVIEWER


def report(snapshot: dict, ledger_rows: list[dict]) -> list[dict]:
    """Compute retrospective weekly rates from one captured repository."""
    repo = snapshot["repo"]
    escaped = {
        row["pr"] for row in ledger_rows
        if row.get("repo") == repo and row.get("reviewer") == ESCAPE_REVIEWER
        and row.get("class") == "escape" and row.get("verdict") == "accepted"
        and type(row.get("pr")) is int
    }
    by_week: dict[str, list[dict]] = defaultdict(list)
    for row in snapshot["merged_prs"]:
        stamp = datetime.fromisoformat(row["merged_at"].replace("Z", "+00:00"))
        if stamp.utcoffset() is None:
            raise ValueError("merged PR timestamps require a UTC offset")
        utc_day = stamp.astimezone(UTC).date()
        monday = utc_day - timedelta(days=utc_day.weekday())
        by_week[monday.isoformat()].append(row)
    out = []
    for week, rows in sorted(by_week.items()):
        known = [
            MergedPull(row["number"], row["author_kind"])
            for row in rows if row["author_kind"] in (AGENT, HUMAN)
        ]
        rates = escape_rates(known, escaped)
        out.append({
            "week_start_utc": week,
            "agent": vars(rates[AGENT]),
            "human": vars(rates[HUMAN]),
            "unknown_author_prs": sum(
                row["author_kind"] not in (AGENT, HUMAN) for row in rows
            ),
        })
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("ledger", type=Path, nargs="+", help="existing and new ledger JSONL files")
    args = parser.parse_args(argv)
    try:
        snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
        ledger_rows = [
            json.loads(line)
            for path in args.ledger
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        rows = report(snapshot, ledger_rows)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        parser.error(f"invalid weekly input: {exc}")
    print(json.dumps(rows, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
