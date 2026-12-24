"""The file split must remember how slow the Sparks were.

Live 2026-12-12, a 54-file private-repo diff: the cohort pass measured the
Sparks at about 113s a chunk and sent its last chunks to the next tier. One
multi-file cohort failed and was split into six file chunks with 232s left.
The split started a fresh pace with no measurement, so its first file chunk
asked the same slow Sparks, ran to the review deadline, and the other five
file chunks were never attempted. The review ended partial (8 of 14) and the
merge gate stayed shut.

The split pass now keeps the measurement the cohort pass made, so once the
Sparks cannot cover the file chunks in the time left, those chunks ask the
next tier first.
"""
from __future__ import annotations

import json
import time

import httpx
import llm_client as lc
import model_availability as availability
import provider_wire
import pytest
from llm_client import Hunk, review_diff
from review_evidence import assemble_evidence

_BASE = "https://cave.test"
_LANE = f"{_BASE}/subscription/v1/chat/completions"
_SPLIT_PATHS = tuple(f"src/split{i}.py" for i in range(4))


@pytest.fixture(autouse=True)
def _sparks_then_lane(monkeypatch):
    monkeypatch.setattr(availability, "_bench_state", {}, raising=False)
    monkeypatch.setattr(availability, "_slow_bench_state", {}, raising=False)
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda _s: None)
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", _BASE)
    monkeypatch.setenv("GRUG_SUBSCRIPTION_URL", _LANE)
    monkeypatch.setenv("GRUG_SUBSCRIPTION_DAILY_CAP", "100")
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "fast")
    monkeypatch.setenv("GRUG_STAGED_REVIEW_BUDGET_S", "700")
    monkeypatch.setenv("GRUG_REVIEW_LLM_TIMEOUT_S", "330")
    monkeypatch.setenv("GRUG_REVIEW_COHORT_CHARS", "16000")
    monkeypatch.setenv("GRUG_REVIEW_COHORT_FILES", "4")
    monkeypatch.setenv(
        "GRUG_DISABLED_BACKENDS", "opencode-go,poolside,openrouter,free-pool,cave-reasoner",
    )
    monkeypatch.delenv("GRUG_REVIEW_BACKEND_PRIORITY", raising=False)


class _Clock:
    def __init__(self) -> None:
        self.now = time.monotonic()

    def __call__(self) -> float:
        return self.now


def _hunk(path: str) -> Hunk:
    body = "@@ -1 +1 @@\n" + "\n".join(f"+{path} line {i}" for i in range(150))
    return Hunk(path=path, body=body)


def _answer(path: str) -> str:
    return json.dumps({"findings": [{
        "path": path, "line": 1, "rule": "unhandled-error",
        "severity": "high", "message": "Check the return value.",
    }]})


def _review(monkeypatch):
    """Two cohorts: one single file, then four files no tier can answer whole.

    The Sparks take 240s a call; the next tier takes 5s. The four-file cohort
    fails everywhere, so it is split into four file chunks, each of which any
    tier answers."""
    clock = _Clock()
    monkeypatch.setattr(lc.time, "monotonic", clock)
    calls: list[tuple[str, tuple[str, ...]]] = []

    def fake_post(url, *, json: dict, headers, timeout):
        route = "sparks" if url == f"{_BASE}/v1/chat/completions" else "lane"
        prompt = "\n".join(str(m.get("content", "")) for m in json["messages"])
        split_files = tuple(p for p in _SPLIT_PATHS if f"+{p} line 0" in prompt)
        calls.append((route, split_files))
        clock.now += 240.0 if route == "sparks" else 5.0
        if len(split_files) > 1:
            content = "not a review"
        else:
            content = _answer(split_files[0] if split_files else "src/first.py")
        return httpx.Response(200, json={
            "model": "served-model",
            "choices": [{"message": {"content": content}}],
        })

    monkeypatch.setattr(provider_wire, "post", fake_post)
    hunks = [_hunk("src/first.py"), *(_hunk(p) for p in _SPLIT_PATHS)]
    assert lc.review_is_staged(hunks)
    evidence = assemble_evidence(
        hunks, pr_context={"repo": "o/r", "pr_number": 1, "repo_private": False},
    )
    return review_diff(evidence, installation_id=2), calls


def test_file_chunks_skip_sparks_the_cohort_pass_measured_too_slow(monkeypatch) -> None:
    out, calls = _review(monkeypatch)

    split_cohort = {path for _, files in calls if len(files) > 1 for path in files}
    assert len(split_cohort) > 1, calls
    file_calls = [
        (route, files) for route, files in calls
        if len(files) == 1 and files[0] in split_cohort
    ]
    assert {files[0] for _, files in file_calls} == split_cohort, calls
    first_tries: dict[str, str] = {}
    for route, (path,) in file_calls:
        first_tries.setdefault(path, route)
    assert set(first_tries.values()) == {"lane"}, calls
    assert out.coverage is not None
    assert out.coverage.unattempted_cohorts == (), calls
    assert out.kind == "reviewed", out.error
