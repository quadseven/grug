"""Keep each finished cohort of a private review, so the next pass on the pull
request reviews only what is left or changed (#2342, #2344).

A private review runs on one self-hosted model and a large pull request does
not fit one pass. Every pass used to start from zero, so it never finished.

`llm_client` asks a `CohortResume` for finished cohorts before it schedules any
and hands it each cohort as it completes. The key is a hash of everything that
can decide the answer: the pull request, the requested model and the messages
`_Tier1Review._keys` builds, which hold the diff, the context and the rules but
no sha and no CI state. Any difference is a miss.

It only ever saves model calls. A cohort is stored when it ended a full review,
the verdict still needs every cohort, and a store that fails turns itself off
for the rest of the pass, which then reviews every cohort as before.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from typing import Any

from adapters.pg_cohort_store import CohortStoreUnavailable
from llm_backend import Backend
from llm_client import Finding, FindingOrigin, LlmReviewResponse
from review_types import EvidenceReference

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.cohort_resume")

# Raise it when the stored shape changes: rows of the old shape then miss.
_FORMAT = 1


def _dump(response: LlmReviewResponse) -> dict[str, Any]:
    """The answer only: findings and who gave them, never the prompt or diff."""
    return {
        "findings": [asdict(finding) for finding in response.findings],
        "backend_used": response.backend_used,
        "model_name": response.model_name,
        "review_span_context": response.review_span_context,
        "backends_used": list(response.backends_used),
        "models_used": list(response.models_used),
        "tier_served": response.tier_served,
        "second_look": response.second_look,
    }


def _finding(row: Mapping[str, Any]) -> Finding:
    origins = tuple(
        FindingOrigin(**{
            **origin,
            "backend": Backend(origin["backend"]),
            "evidence_paths": tuple(origin["evidence_paths"]),
        })
        for origin in row["origins"]
    )
    ref = row["evidence_ref"]
    return Finding(**{
        **row, "origins": origins, "evidence_ref": EvidenceReference(**ref) if ref else None,
    })


def _restore(row: Mapping[str, Any]) -> LlmReviewResponse:
    return LlmReviewResponse(
        kind="reviewed",
        findings=tuple(_finding(finding) for finding in row["findings"]),
        backend_used=Backend(row["backend_used"]),
        model_name=str(row["model_name"]),
        review_span_context=row["review_span_context"],
        backends_used=tuple(Backend(name) for name in row["backends_used"]),
        models_used=tuple(row["models_used"]),
        tier_served=row["tier_served"],
        # A row stored before this field existed says nothing about it.
        second_look=bool(row.get("second_look")),
        reused=True,
    )


class CohortResume:
    """The finished cohorts of one review pass and of the passes before it.

    `scope` keeps one review's cohorts apart from every other's: a forced
    review (#2268) is asked to look again, so it shares cohorts only with its
    own re-runs."""

    def __init__(
        self,
        *,
        load: Callable[[Sequence[str]], Mapping[str, Mapping[str, Any]]],
        save: Callable[[str, dict[str, Any]], None],
        scope: str = "",
    ) -> None:
        self._load, self._save, self._scope = load, save, scope
        self._available = True
        self._consulted = False
        self._completed = 0

    def key(
        self, pr_context: Mapping[str, Any], model: str,
        messages: Sequence[Mapping[str, str]],
    ) -> str:
        """The identity of one cohort's review."""
        where = [
            pr_context.get(name)
            for name in ("installation_id", "repo", "pr_number")
        ]
        material = json.dumps([_FORMAT, self._scope, where, model, list(messages)], sort_keys=True)
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    @property
    def progressed(self) -> bool:
        """This pass stored a cohort no earlier pass had, so the next pass
        has less left to do."""
        return self._available and self._completed > 0

    @property
    def stalled(self) -> bool:
        """The store works, this pass looked in it and added nothing, so the
        next pass would do no better."""
        return self._available and self._consulted and self._completed == 0

    def load(self, keys: Sequence[str]) -> dict[str, LlmReviewResponse]:
        if not (keys and self._available):
            return {}
        self._consulted = True
        try:
            rows = self._load(keys)
        except CohortStoreUnavailable as error:
            self._turn_off("read", error)
            return {}
        found: dict[str, LlmReviewResponse] = {}
        for key, row in rows.items():
            try:
                found[key] = _restore(row)
            except (KeyError, TypeError, ValueError) as error:
                # An unreadable row is a miss: the cohort is reviewed again.
                log.warning("elder_cohort_row_unreadable", extra={"kind": type(error).__name__})
        return found

    def save(self, key: str, response: LlmReviewResponse, *, new_work: bool = True) -> None:
        """Store one completed cohort. `new_work=False` is an answer put
        together from chunks that were stored on their own."""
        if not self._available:
            return
        try:
            self._save(key, _dump(response))
        except CohortStoreUnavailable as error:
            self._turn_off("write", error)
            return
        self._completed += new_work

    def _turn_off(self, action: str, error: Exception) -> None:
        self._available = False
        log.warning(
            "elder_cohort_store_unavailable",
            extra={"action": action, "kind": type(error.__cause__ or error).__name__},
        )
