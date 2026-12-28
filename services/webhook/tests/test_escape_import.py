import json

import escape_import
import pytest
from adapters import pg_install_store as store
from ledger import ESCAPE_REVIEWER


@pytest.fixture
def ledger(monkeypatch):
    kept: list[dict] = []
    monkeypatch.setattr(store, "put_ledger_row", kept.append)
    monkeypatch.setattr(store, "list_ledger_rows", lambda repo: [r for r in kept if r["repo"] == repo])

    def _never(*_a, **_k):
        raise AssertionError("escape rows must not refresh a learned cache")

    monkeypatch.setattr(store, "put_repo_practices", _never)
    monkeypatch.setattr(store, "put_repo_exemplars", _never)
    return kept


def test_every_row_is_written_and_read_back(ledger, capsys):
    rows = [json.loads(line) for line in escape_import.ROWS.read_text(encoding="utf-8").splitlines()]
    assert escape_import.main() == 0
    assert ledger == rows
    assert f"{len(rows)} written, {len(rows)} of {len(rows)} read back" in capsys.readouterr().out


def test_a_row_the_store_lost_fails_the_job(ledger, monkeypatch, capsys):
    monkeypatch.setattr(store, "list_ledger_rows", lambda repo: ledger[1:])
    assert escape_import.main() == 1
    assert f"{len(ledger) - 1} of {len(ledger)} read back" in capsys.readouterr().out


def test_the_file_holds_only_distinct_escape_rows_of_this_repository():
    rows = [json.loads(line) for line in escape_import.ROWS.read_text(encoding="utf-8").splitlines()]
    assert {(r["repo"], r["reviewer"], r["class"]) for r in rows} == {
        ("quadseven/grug", ESCAPE_REVIEWER, "escape"),
    }
    corrections = [r["evidence"].split()[0] for r in rows]
    assert len(set(corrections)) == len(rows)
