#!/usr/bin/env python3
"""grugthink's own state in Postgres: bot config, personality state, chat frequencies.

Long-term memory already lives in Postgres (pgvector_store). This module holds
the rest of the state that used to sit on a node-local volume, so any replica
on any host reads and writes the same rows:

    grugthink_state_config             one JSON document (the old grugthink_config.yaml)
                                 with a revision that every write bumps
    grugthink_state_personalities      per bot, per server PersonalityState as JSON
    grugthink_state_chat_frequencies   per bot, per server chat frequency

The schema is created idempotently on first use. A StateDB owns one small
connection pool; `default_state_db()` returns the process-wide one built from
GRUGTHINK_DATABASE_URL (or GRUG_DATABASE_URL), the same DSN the memory backend
reads. Without a DSN, callers keep their file and SQLite backends.
"""

from __future__ import annotations

import os
import threading
from typing import Any, Dict, Optional, Tuple

from .grug_structured_logger import get_logger

log = get_logger(__name__)

CONFIG_TABLE = "grugthink_state_config"
PERSONALITY_TABLE = "grugthink_state_personalities"
CHAT_FREQUENCY_TABLE = "grugthink_state_chat_frequencies"

# Serializes the one-time import of legacy files across replicas.
IMPORT_LOCK_KEY = 0x6772756731  # "grug1"


def database_url() -> str:
    """DSN for grugthink's state. Same variables as the pgvector memory backend."""
    return os.environ.get("GRUGTHINK_DATABASE_URL") or os.environ.get("GRUG_DATABASE_URL", "")


def state_db_enabled() -> bool:
    """True when a Postgres DSN is configured."""
    return bool(database_url())


_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS grugthink_state_config (
        id         smallint PRIMARY KEY CHECK (id = 1),
        data       jsonb NOT NULL,
        revision   bigint NOT NULL,
        source     text NOT NULL,
        updated_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS grugthink_state_personalities (
        bot_id     text NOT NULL,
        server_id  text NOT NULL,
        data       jsonb NOT NULL,
        updated_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (bot_id, server_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS grugthink_state_chat_frequencies (
        bot_id     text NOT NULL,
        server_id  text NOT NULL,
        frequency  jsonb NOT NULL,
        updated_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (bot_id, server_id)
    )
    """,
)


class StateDB:
    """A connection pool plus the schema for grugthink's state tables."""

    def __init__(self, dsn: str, max_size: Optional[int] = None):
        if not dsn:
            raise ValueError("StateDB needs a Postgres DSN")
        self._dsn = dsn
        self._max_size = max_size or int(os.getenv("GRUGTHINK_STATE_POOL_MAX", "4"))
        self._pool = None
        self._lock = threading.Lock()

    def _get_pool(self):
        if self._pool is not None:
            return self._pool
        with self._lock:
            if self._pool is None:
                import psycopg
                from psycopg_pool import ConnectionPool

                with psycopg.connect(self._dsn, connect_timeout=10) as conn:
                    from .leadership import LEADER_SCHEMA

                    for statement in (*_SCHEMA, LEADER_SCHEMA):
                        conn.execute(statement)
                    conn.commit()
                self._pool = ConnectionPool(
                    self._dsn,
                    min_size=1,
                    max_size=self._max_size,
                    kwargs={"connect_timeout": 10},
                    open=True,
                )
                log.info("grugthink state pool initialized", extra={"pool_max": self._max_size})
        return self._pool

    def connection(self):
        """A pooled connection as a context manager; commits on clean exit."""
        return self._get_pool().connection()

    def close(self) -> None:
        with self._lock:
            if self._pool is not None:
                self._pool.close()
                self._pool = None

    # ------------------------------------------------------------------ config

    def read_config(self) -> Optional[tuple[Dict[str, Any], int]]:
        """Return (document, revision), or None when no config row exists."""
        with self.connection() as conn:
            row = conn.execute("SELECT data, revision FROM grugthink_state_config WHERE id = 1").fetchone()
        if row is None:
            return None
        return row[0], int(row[1])

    def config_revision(self) -> Optional[int]:
        with self.connection() as conn:
            row = conn.execute("SELECT revision FROM grugthink_state_config WHERE id = 1").fetchone()
        return None if row is None else int(row[0])

    def write_config(self, data: Dict[str, Any], source: str = "app") -> int:
        """Replace the config document and return its new revision."""
        from psycopg.types.json import Jsonb

        with self.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO grugthink_state_config (id, data, revision, source)
                VALUES (1, %s, 1, %s)
                ON CONFLICT (id) DO UPDATE
                SET data = EXCLUDED.data, revision = grugthink_state_config.revision + 1,
                    source = EXCLUDED.source, updated_at = now()
                RETURNING revision
                """,
                (Jsonb(data), source),
            ).fetchone()
        return int(row[0])

    # ------------------------------------------------------------- personality

    def read_personalities(self, bot_id: str) -> Dict[str, Dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT server_id, data FROM grugthink_state_personalities WHERE bot_id = %s", (bot_id,)
            ).fetchall()
        return {server_id: data for server_id, data in rows}

    def write_personality(
        self, bot_id: str, server_id: str, data: Dict[str, Any], fence: Optional[Tuple[str, int]] = None
    ) -> None:
        """Upsert one personality row.

        With `fence` = (holder, generation), the write lands only while that
        holder still holds the Discord lease at that generation; otherwise it
        raises FencedWrite. The lease row is share-locked for the statement, so
        a takeover cannot slip in between the check and the write.
        """
        from psycopg.types.json import Jsonb

        from .leadership import DISCORD_LEASE, FencedWrite

        with self.connection() as conn:
            if fence is None:
                conn.execute(
                    """
                    INSERT INTO grugthink_state_personalities (bot_id, server_id, data)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (bot_id, server_id) DO UPDATE
                    SET data = EXCLUDED.data, updated_at = now()
                    """,
                    (bot_id, server_id, Jsonb(data)),
                )
                return
            holder, generation = fence
            cursor = conn.execute(
                """
                INSERT INTO grugthink_state_personalities (bot_id, server_id, data)
                SELECT %s, %s, %s
                WHERE EXISTS (
                    SELECT 1 FROM grugthink_state_leader
                    WHERE name = %s AND holder = %s AND generation = %s AND expires_at > now()
                    FOR SHARE
                )
                ON CONFLICT (bot_id, server_id) DO UPDATE
                SET data = EXCLUDED.data, updated_at = now()
                """,
                (bot_id, server_id, Jsonb(data), DISCORD_LEASE, holder, generation),
            )
            if cursor.rowcount == 0:
                raise FencedWrite(f"lease generation {generation} no longer holds the Discord lease")

    # ---------------------------------------------------------- chat frequency

    def read_chat_frequencies(self, bot_id: str) -> Dict[str, Any]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT server_id, frequency FROM grugthink_state_chat_frequencies WHERE bot_id = %s", (bot_id,)
            ).fetchall()
        return {server_id: frequency for server_id, frequency in rows}

    def write_chat_frequencies(self, bot_id: str, frequencies: Dict[str, Any]) -> None:
        """Replace one bot's chat frequencies with `frequencies`."""
        from psycopg.types.json import Jsonb

        with self.connection() as conn:
            with conn.transaction():
                conn.execute("DELETE FROM grugthink_state_chat_frequencies WHERE bot_id = %s", (bot_id,))
                for server_id, frequency in frequencies.items():
                    conn.execute(
                        "INSERT INTO grugthink_state_chat_frequencies (bot_id, server_id, frequency)"
                        " VALUES (%s, %s, %s)",
                        (bot_id, str(server_id), Jsonb(frequency)),
                    )


_default: Optional[StateDB] = None
_default_lock = threading.Lock()


def default_state_db() -> Optional[StateDB]:
    """The process-wide StateDB from the environment, or None without a DSN."""
    global _default
    if not state_db_enabled():
        return None
    with _default_lock:
        if _default is None:
            _default = StateDB(database_url())
        return _default
