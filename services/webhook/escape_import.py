"""Store the judged escape rows of #1568 and read each one back.

The deploy runs this once as the `escape-import-1568` job, with the image it
has just rolled out. `escape_rows.ndjson` holds the output of `escape_sweep`.
A row's key comes from its content, so a second run changes nothing, and escape
rows never touch the learned practices or exemplars (`ingest_ledger`).
"""

from __future__ import annotations

import json
from pathlib import Path

from ingest_ledger import ingest_text
from ledger import ESCAPE_REVIEWER

ROWS = Path(__file__).with_name("escape_rows.ndjson")


def _key(row: dict) -> tuple:
    return tuple(row.get(name) for name in ("pr", "class", "finding", "evidence", "ts"))


def main() -> int:
    from adapters.pg_install_store import list_ledger_rows  # type: ignore

    text = ROWS.read_text(encoding="utf-8")
    rows = [json.loads(line) for line in text.splitlines()]
    result = ingest_text(text)
    stored = {
        _key(row)
        for repo in {row["repo"] for row in rows}
        for row in list_ledger_rows(repo)
        if row.get("reviewer") == ESCAPE_REVIEWER
    }
    missing = [row for row in rows if _key(row) not in stored]
    print(
        f"escape import: {result['ingested']} written, {len(rows) - len(missing)} of "
        f"{len(rows)} read back, {len(stored)} escape rows in the store"
    )
    return 1 if missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
