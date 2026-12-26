"""Finished cohorts of private Elder reviews (#2342), one grug_kv row each.

pk is `COHORT_RESULT` and sk the hash `cohort_resume.cohort_key` makes. A row
holds the model's findings for that cohort and which model gave them, the same
kind of text the table already keeps for published findings. It holds no prompt
and no diff. Rows expire after a day.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from adapters import pg_base
from adapters.pg_base import TTL_LIVE, DatabaseUrlMissingError, get_pool

COHORT_PK = "COHORT_RESULT"
_TTL_SECONDS = 86_400
# The review is on a deadline: a pool that cannot hand out a connection must
# not hold it for the pool's default 30 seconds.
_CONNECT_TIMEOUT_SECONDS = 5.0


class CohortStoreUnavailable(Exception):
    """The store could not be read or written."""


def load_cohorts(keys: Sequence[str]) -> dict[str, dict[str, Any]]:
    """The live rows among `keys`."""
    try:
        with get_pool().connection(timeout=_CONNECT_TIMEOUT_SECONDS) as conn:
            rows = conn.execute(
                f"SELECT sk, data FROM grug_kv WHERE pk = %s AND sk = ANY(%s) AND {TTL_LIVE}",  # noqa: S608 - TTL_LIVE is a fixed pg_base clause, not input
                (COHORT_PK, list(keys)),
            ).fetchall()
    except (psycopg.Error, DatabaseUrlMissingError) as error:
        raise CohortStoreUnavailable("read") from error
    return {key: data for key, data in rows}


def save_cohort(key: str, data: dict[str, Any]) -> None:
    """Store one row for a day. A second write of a key replaces the first."""
    expires = int(time.time()) + _TTL_SECONDS
    try:
        pg_base.maybe_purge_expired()
        with get_pool().connection(timeout=_CONNECT_TIMEOUT_SECONDS) as conn:
            conn.execute(
                """
                INSERT INTO grug_kv (pk, sk, data, ttl) VALUES (%s, %s, %s, %s)
                ON CONFLICT (pk, sk) DO UPDATE SET data = EXCLUDED.data, ttl = EXCLUDED.ttl
                """,
                (COHORT_PK, key, Jsonb(data), expires),
            )
    except (psycopg.Error, DatabaseUrlMissingError) as error:
        raise CohortStoreUnavailable("write") from error
