"""A re-run's low-confidence chunk must still be able to reach the Sparks.

Live 2026-12-12: private-repo reviews ended "Elder review degraded - re-run
scheduled" and every re-run degraded the same way. On a private repo the only
cloud model allowed to read the code is one paid model; the free models are
refused for private code, so no second cloud model can confirm its short empty
answer. A re-run's first attempt leaves the Sparks out (grug#2119) and a low
confidence answer is never retried, so each re-run asked the same cloud model
again and got the same answer.

On the Sparks-first walk a low-confidence Sparks answer no longer ends the
walk: the cloud is asked, and a real cloud review wins.
"""
from __future__ import annotations

import llm_client as lc
import pytest
import review_ladder
from llm_backend import Backend
from llm_client import LlmReviewResponse
from review_ladder import ChunkAttempt, ReviewWalk, _CloudPrimaryResult, walk_review

_CLOUD_MODEL = "paid-cloud-model"
_CAVE_MODEL = "self-hosted-model"
_FINDING_FREE_CLEAN = LlmReviewResponse(
    kind="reviewed", backend_used=Backend.CAVE, model_name=_CAVE_MODEL,
)


def _low_confidence(backend: Backend, model: str) -> LlmReviewResponse:
    return LlmReviewResponse(
        kind="reviewed",
        backend_used=backend,
        model_name=model,
        error=f"{lc._LOW_CONFIDENCE_PREFIX}{backend.value} {model} answered no findings",
    )


def _cloud_empty(_walk: ReviewWalk) -> _CloudPrimaryResult:
    return _CloudPrimaryResult(low_confidence=_low_confidence(Backend.OPENCODE_GO, _CLOUD_MODEL))


def _cloud_reviewed(_walk: ReviewWalk) -> _CloudPrimaryResult:
    return _CloudPrimaryResult(answer=LlmReviewResponse(
        kind="reviewed", backend_used=Backend.OPENCODE_GO, model_name=_CLOUD_MODEL,
    ))


class _Cave:
    """The Cave path: all_failed while the walk leaves the Sparks out, else `answer`."""

    def __init__(self, answer: LlmReviewResponse) -> None:
        self.answer = answer
        self.asked = 0

    def __call__(self, walk: ReviewWalk) -> LlmReviewResponse:
        if walk.chunk is not None and walk.chunk.skip_self_hosted:
            return LlmReviewResponse(kind="all_failed", error="cave: skipped")
        self.asked += 1
        return self.answer


def _walk(cave: _Cave, *, repo_private: bool, chunk: ChunkAttempt | None = None,
          cloud=_cloud_empty) -> LlmReviewResponse:
    return walk_review(
        author_family=None,
        diff_chars=40_000,
        chunk=chunk,
        cancel_event=None,
        priority="subscription",
        repo_public=False,
        cloud=cloud,
        cave=cave,
        pr_context={"repo": "o/r", "pr_number": 1},
        repo_private=repo_private,
    )


def test_a_rerun_asks_the_sparks_when_the_cloud_left_the_chunk_low_confidence() -> None:
    chunk = lc._RerunStart(skip_self_hosted=True).apply(ChunkAttempt())
    assert chunk.rerun_skipped_self_hosted
    cave = _Cave(_FINDING_FREE_CLEAN)
    out = _walk(cave, repo_private=False, chunk=chunk)
    assert cave.asked == 1
    assert out.kind == "reviewed" and out.error == ""


def test_a_rerun_on_the_sparks_first_walk_asks_them_again() -> None:
    chunk = lc._RerunStart(skip_self_hosted=True).apply(ChunkAttempt())
    cave = _Cave(_FINDING_FREE_CLEAN)
    out = _walk(cave, repo_private=True, chunk=chunk)
    assert cave.asked == 1
    assert out.error == ""


def test_a_chunk_the_sparks_are_too_slow_for_stays_off_them() -> None:
    """The pace skip (grug#2116) is not lifted: the budget for later chunks wins."""
    chunk = lc._RerunStart(skip_self_hosted=True).apply(ChunkAttempt(skip_self_hosted=True))
    assert not chunk.rerun_skipped_self_hosted
    cave = _Cave(_FINDING_FREE_CLEAN)
    out = _walk(cave, repo_private=False, chunk=chunk)
    assert cave.asked == 0
    assert out.error.startswith(lc._LOW_CONFIDENCE_PREFIX)


@pytest.mark.parametrize("repo_private", [False, True])
def test_two_short_empties_from_different_paths_stay_low_confidence(monkeypatch, repo_private) -> None:
    """No cross-path agreement: a Cave short empty never confirms the cloud's,
    even from a model on the trusted-empty list."""
    monkeypatch.setenv("GRUG_CAVE_TRUSTED_EMPTY_MODELS", _CAVE_MODEL)
    out = _walk(_Cave(_low_confidence(Backend.CAVE, _CAVE_MODEL)), repo_private=repo_private)
    assert out.error.startswith(lc._LOW_CONFIDENCE_PREFIX)


def test_sparks_first_low_confidence_lets_a_real_cloud_review_win() -> None:
    out = _walk(
        _Cave(_low_confidence(Backend.CAVE, _CAVE_MODEL)),
        repo_private=True, cloud=_cloud_reviewed,
    )
    assert out.model_name == _CLOUD_MODEL and out.error == ""


def test_the_prefix_has_one_definition() -> None:
    assert lc._LOW_CONFIDENCE_PREFIX is review_ladder._LOW_CONFIDENCE_PREFIX
