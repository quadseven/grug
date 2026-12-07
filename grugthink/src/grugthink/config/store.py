#!/usr/bin/env python3
"""
Configuration Stores

Where the config document lives. FileConfigStore is the YAML or JSON file the
manager always used; PostgresConfigStore keeps the same document as one row in
grugthink's database, so every replica on every host shares it. A Postgres
store carries a revision that each write bumps, which the manager polls to pick
up another replica's writes.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from . import loader


class FileConfigStore:
    """The config document as a YAML or JSON file on local disk."""

    persists_personality_files = True

    def __init__(self, path: str):
        self.path = path

    def describe(self) -> str:
        return self.path

    def load(self) -> Dict[str, Any]:
        """The document, or {} when the file is missing or empty."""
        return loader.load_config(self.path)

    def save(self, data: Dict[str, Any]) -> None:
        loader.save_config(self.path, data)

    def revision(self) -> Optional[int]:
        """Files carry no revision; the file watcher reports changes instead."""
        return None


class PostgresConfigStore:
    """The config document as one row in grugthink's Postgres database."""

    # The document already holds every personality inline; per-replica YAML
    # files beside it would drift between hosts.
    persists_personality_files = False

    def __init__(self, state_db):
        self._db = state_db
        self.last_revision: Optional[int] = None

    def describe(self) -> str:
        return "postgres"

    def load(self) -> Dict[str, Any]:
        """The document, or {} when the database holds none yet."""
        row = self._db.read_config()
        if row is None:
            return {}
        data, self.last_revision = row
        return data

    def save(self, data: Dict[str, Any]) -> None:
        self.last_revision = self._db.write_config(data)

    def revision(self) -> Optional[int]:
        return self._db.config_revision()
