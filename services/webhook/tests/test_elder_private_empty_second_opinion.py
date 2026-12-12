"""A private chunk's short empty answer must be able to reach a second opinion.

Live 2026-12-12: private-repo reviews ended "Elder review degraded - re-run
scheduled" and every re-run degraded the same way. On a private repo the only
cloud model allowed to read the code is one paid Go model; the free Go models
are refused for private code, so no second cloud model can confirm its short
empty answer. Two gaps left the chunk at `low_confidence_review` for good:

1. The Cave's short empty answer from a listed model was never compared with
   the cloud's, though two different models agreeing is what the cloud chain
   already trusts.
2. A re-run's first attempt leaves the Sparks out (grug#2119) and a low
   confidence answer is never retried, so a re-run could only ask the same
   cloud model again.
"""
from __future__ import annotations

import llm_client as lc
import pytest
import review_ladder
from llm_backend import Backend
from llm_client import LlmReviewResponse
from review_ladder import ChunkAttempt, ReviewWalk, _CloudPrimaryResult, walk_review

_CLOUD_MODEL = "paid-go-model"
_CAVE_MODEL = "listed-cave-model"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("GRUG_CAVE_TRUSTED_EMPTY_MODELS", _CAVE_MODEL)


def _low_confidence(backend: Backend, model: str) -> LlmReviewResponse:
    return LlmReviewResponse(
        kind="reviewed",
        backend_used=backend,
        model_name=model,
        backends_used=(backend,),
        models_used=(model,),
        error=f"{lc._LOW_CONFIDENCE_PREFIX}{backend.value} {model} answered no findings",
    )


def _cloud_empty(_walk: ReviewWalk) -> _CloudPrimaryResult:
    return _CloudPrimaryResult(low_confidence=_low_confidence(Backend.OPENCODE_GO, _CLOUD_MODEL))


class _Cave:
    """The Cave path: all_failed while the walk leaves the Sparks out, else a
    short empty answer from `model`."""

    def __init__(self, model: str = _CAVE_MODEL) -> None:
        self.model = model
        self.asked = 0

    def __call__(self, walk: ReviewWalk) -> LlmReviewResponse:
        if walk.chunk is not None and walk.chunk.skip_self_hosted:
            return LlmReviewResponse(kind="all_failed", error="cave: too slow for the chunks left")
        self.asked += 1
        return _low_confidence(Backend.CAVE, self.model)


def _walk(cave: _Cave, *, repo_private: bool, chunk: ChunkAttempt | None = None) -> LlmReviewResponse:
    return walk_review(
        author_family=None,
        diff_chars=40_000,
        chunk=chunk,
        cancel_event=None,
        priority="subscription",
        repo_public=False,
        cloud=_cloud_empty,
        cave=cave,
        pr_context={"repo": "o/r", "pr_number": 1},
        repo_private=repo_private,
    )


@pytest.mark.parametrize("repo_private", [False, True])
def test_cloud_and_cave_short_empties_from_two_models_are_a_clean_review(repo_private) -> None:
    out = _walk(_Cave(), repo_private=repo_private)
    assert out.kind == "reviewed"
    assert out.error == ""
    assert set(out.models_used) == {_CLOUD_MODEL, _CAVE_MODEL}


def test_an_unlisted_cave_model_confirms_nothing() -> None:
    out = _walk(_Cave(model="spill-model"), repo_private=False)
    assert out.error.startswith(lc._LOW_CONFIDENCE_PREFIX)


def test_the_same_model_on_both_paths_confirms_nothing(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_CAVE_TRUSTED_EMPTY_MODELS", _CLOUD_MODEL)
    out = _walk(_Cave(model=_CLOUD_MODEL), repo_private=False)
    assert out.error.startswith(lc._LOW_CONFIDENCE_PREFIX)


def test_a_rerun_asks_the_sparks_for_the_second_opinion() -> None:
    """The re-run skip is lifted for a chunk the cloud left low confidence."""
    chunk = lc._RerunStart(skip_self_hosted=True).apply(ChunkAttempt())
    assert chunk.rerun_skipped_self_hosted
    cave = _Cave()
    out = _walk(cave, repo_private=False, chunk=chunk)
    assert cave.asked == 1
    assert out.error == ""


def test_a_chunk_the_sparks_are_too_slow_for_stays_off_them() -> None:
    """The pace skip (grug#2116) is not lifted: the budget for later chunks wins."""
    paced = ChunkAttempt(skip_self_hosted=True)
    chunk = lc._RerunStart(skip_self_hosted=True).apply(paced)
    assert not chunk.rerun_skipped_self_hosted
    cave = _Cave()
    out = _walk(cave, repo_private=False, chunk=chunk)
    assert cave.asked == 0
    assert out.error.startswith(lc._LOW_CONFIDENCE_PREFIX)


def test_the_prefix_has_one_definition() -> None:
    assert lc._LOW_CONFIDENCE_PREFIX is review_ladder._LOW_CONFIDENCE_PREFIX
