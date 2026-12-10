from __future__ import annotations

import pytest
from ledger import _split_table_row, parse_comment_table

def test_an_escaped_pipe_ending_the_last_cell_is_kept():
    assert _split_table_row("| a | b\\||") == ["a", "b|"]

def test_a_table_comment_keeps_an_evidence_cell_ending_in_a_pipe():
    header = "| reviewer | severity | class | finding | verdict | evidence |"
    sep = "|---|---|---|---|---|---|"
    row = "| codex | HIGH | silent-failure | swallowed | fixed | see a\\||"
    table = "\n".join([header, sep, row])
    rows = parse_comment_table(table, repo="quadseven/grug", pr=1)
    assert len(rows) == 1
    assert rows[0]["evidence"] == "see a|"

def test_plain_and_escaped_rows_keep_their_cells():
    assert _split_table_row("| a | b |") == ["a", "b"]
    assert _split_table_row("| a | b\\| |") == ["a", "b|"]
    assert _split_table_row("| a \\| c | b |") == ["a | c", "b"]
    assert _split_table_row("a | b") == ["a", "b"]
