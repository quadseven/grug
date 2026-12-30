"""Keep each finished cohort of a private review, so the next pass on the pull
request reviews only what is left or changed (#2342, #2344). A public review
does so when it has more cohorts than one pass runs (#1143).

A private review runs on one self-hosted model and a large pull request does
not fit one pass. Every pass used to start from zero, so it never finished.

`llm_client` asks a `CohortResume` for finished cohorts before it schedules any
and hands it each cohort as it completes. The key is a hash of everything that
can decide the answer: the pull request, the requested model and the messages
`_Tier1Review._keys` builds, which hold the diff, the context and the rules but
no sha and no CI state. Any difference is a miss.

The passes one queue job makes over one head are one review, and a review that
ends in one pass reads the linked ticket and the neighbour files once. So a
cohort has a second key for its job and head, without those two: a box added to
the ticket between two passes, or a neighbour read that failed once, does not
start the review over. Such a cohort counts only when it was shown at least the
tickets and files this pass has. A push, an edit of the title or description
and every command change this key too, so a new review reads a new ticket.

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
from typing import Any, NamedTuple

from adapters.pg_cohort_store import CohortStoreUnavailable
from llm_backend import Backend
from llm_client import Finding, FindingOrigin, LlmReviewResponse
from review_types import EvidenceReference

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.cohort_resume")

# Raise it when the stored shape changes: rows of the old shape then miss.
_FORMAT = 1


class CohortKey(NamedTuple):
    """One cohort's two identities. `job` is empty when no queue job is known."""

    prompt: str
    job: str = ""
    # The linked tickets and neighbour files this pass shows the cohort.
    shown: frozenset[str] = frozenset()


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
    own re-runs. `job` is the queue message whose redeliveries are the passes.
    `only_past_one_pass`: unused while one pass reaches every cohort."""

    def __init__(
        self,
        *,
        load: Callable[[Sequence[str]], Mapping[str, Mapping[str, Any]]],
        save: Callable[[str, dict[str, Any]], None],
        scope: str = "",
        job: str = "",
        only_past_one_pass: bool = False,
    ) -> None:
        self._load, self._save, self._scope = load, save, scope
        self.only_past_one_pass = only_past_one_pass
        self.job = job
        # How many cohorts the last `load` found by the job's key alone.
        self.found_by_job = 0
        self._available = True
        self._consulted = False
        self._completed = 0

    def key(
        self, pr_context: Mapping[str, Any], model: str,
        messages: Sequence[Mapping[str, str]], *, head_sha: str = "",
    ) -> str:
        """The identity of one cohort's review, for this job on `head_sha`
        when that is given."""
        where = [
            pr_context.get(name)
            for name in ("installation_id", "repo", "pr_number")
        ]
        if head_sha:
            where += [head_sha, self.job]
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

    def load(self, keys: Sequence[CohortKey]) -> dict[CohortKey, LlmReviewResponse]:
        self.found_by_job = 0
        if not (keys and self._available):
            return {}
        self._consulted = True
        try:
            rows = self._load([name for key in keys for name in (key.prompt, key.job) if name])
        except CohortStoreUnavailable as error:
            self._turn_off("read", error)
            return {}
        found: dict[CohortKey, LlmReviewResponse] = {}
        for key in keys:
            row = rows.get(key.prompt)
            by_job = row is None
            if row is None:
                row = rows.get(key.job)
                if row is None or not key.shown <= set(row.get("shown") or ()):
                    continue
            try:
                found[key] = _restore(row)
            except (KeyError, TypeError, ValueError) as error:
                # An unreadable row is a miss: the cohort is reviewed again.
                log.warning("elder_cohort_row_unreadable", extra={"kind": type(error).__name__})
                continue
            self.found_by_job += by_job
        return found

    def save(self, key: CohortKey, response: LlmReviewResponse, *, new_work: bool = True) -> None:
        """Store one completed cohort. `new_work=False` is an answer put
        together from chunks that were stored on their own."""
        if not self._available:
            return
        try:
            row = {**_dump(response), "shown": sorted(key.shown)}
            self._save(key.prompt, row)
            if key.job:
                self._save(key.job, row)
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
