#!/usr/bin/env python3
"""One-time import of grugthink's file state into Postgres.

Before grugthink kept its state in Postgres it wrote three kinds of file under
the data directory:

    <config_path>                          the config document (YAML)
    <data_dir>/<bot_id>/personalities.db   per-server PersonalityState (SQLite)
    <data_dir>/<bot_id>/chat_frequencies.json

`import_legacy_state` copies each into the database once: the config only while
the database holds no config, and a bot's rows only while the database holds
none for that bot. Every copy is read back and compared; a mismatch raises
StateImportError so the process stops instead of running on partial state.
Replicas serialize on an advisory lock. Logs carry counts, never values: the
config document holds Discord tokens.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Dict, List

from .config import loader
from .grug_structured_logger import get_logger
from .state_db import IMPORT_LOCK_KEY

log = get_logger(__name__)


class StateImportError(RuntimeError):
    """An imported copy did not read back equal to its source."""


@dataclass
class ImportReport:
    config_imported: bool = False
    config_keys: int = 0
    personality_bots: List[str] = field(default_factory=list)
    personality_rows: int = 0
    chat_frequency_bots: List[str] = field(default_factory=list)
    chat_frequency_rows: int = 0


def _json_normal(value: Any) -> Any:
    """The value as JSON would carry it (what jsonb stores and returns)."""
    return json.loads(json.dumps(value, default=str))


def _read_sqlite_personalities(path: str) -> Dict[str, Dict[str, Any]]:
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
        rows = conn.execute("SELECT server_id, personality_data FROM personalities").fetchall()
    return {str(server_id): json.loads(data) for server_id, data in rows}


def _bot_dirs(data_dir: str) -> List[str]:
    if not os.path.isdir(data_dir):
        return []
    return sorted(name for name in os.listdir(data_dir) if os.path.isdir(os.path.join(data_dir, name)))


def _import_config(state_db, config_path: str, report: ImportReport) -> None:
    if state_db.read_config() is not None or not os.path.isfile(config_path):
        return
    data = loader.load_config(config_path)  # raises on an unreadable file
    if not data:
        return
    expected = _json_normal(data)
    state_db.write_config(expected, source="import:file")
    stored = state_db.read_config()
    if stored is None or stored[0] != expected:
        raise StateImportError("config document did not read back equal after import")
    report.config_imported = True
    report.config_keys = len(expected)


def _import_personalities(state_db, bot_id: str, path: str, report: ImportReport) -> None:
    if not os.path.isfile(path) or state_db.read_personalities(bot_id):
        return
    rows = _read_sqlite_personalities(path)
    if not rows:
        return
    for server_id, data in rows.items():
        state_db.write_personality(bot_id, server_id, _json_normal(data))
    if state_db.read_personalities(bot_id) != _json_normal(rows):
        raise StateImportError(f"personality rows for bot {bot_id} did not read back equal after import")
    report.personality_bots.append(bot_id)
    report.personality_rows += len(rows)


def _import_chat_frequencies(state_db, bot_id: str, path: str, report: ImportReport) -> None:
    if not os.path.isfile(path) or state_db.read_chat_frequencies(bot_id):
        return
    with open(path) as f:
        frequencies = {str(k): v for k, v in json.load(f).items()}
    if not frequencies:
        return
    state_db.write_chat_frequencies(bot_id, frequencies)
    if state_db.read_chat_frequencies(bot_id) != _json_normal(frequencies):
        raise StateImportError(f"chat frequencies for bot {bot_id} did not read back equal after import")
    report.chat_frequency_bots.append(bot_id)
    report.chat_frequency_rows += len(frequencies)


def import_legacy_state(state_db, data_dir: str, config_path: str) -> ImportReport:
    """Copy file state under `data_dir` and `config_path` into `state_db` once."""
    report = ImportReport()
    with state_db.connection() as lock_conn:
        lock_conn.execute("SELECT pg_advisory_lock(%s)", (IMPORT_LOCK_KEY,))
        try:
            _import_config(state_db, config_path, report)
            for bot_id in _bot_dirs(data_dir):
                bot_dir = os.path.join(data_dir, bot_id)
                _import_personalities(state_db, bot_id, os.path.join(bot_dir, "personalities.db"), report)
                _import_chat_frequencies(state_db, bot_id, os.path.join(bot_dir, "chat_frequencies.json"), report)
        finally:
            lock_conn.execute("SELECT pg_advisory_unlock(%s)", (IMPORT_LOCK_KEY,))

    log.info(
        "Legacy state import finished",
        extra={
            "config_imported": report.config_imported,
            "config_keys": report.config_keys,
            "personality_bots": len(report.personality_bots),
            "personality_rows": report.personality_rows,
            "chat_frequency_bots": len(report.chat_frequency_bots),
            "chat_frequency_rows": report.chat_frequency_rows,
        },
    )
    return report
