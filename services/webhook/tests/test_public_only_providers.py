"""Three providers answer only for a repository known to be public.

The rule sits in the one guard every model call passes and does not lean on
`GRUG_DISABLED_BACKENDS`.
"""

from __future__ import annotations

import json
from urllib.parse import urlsplit

import httpx
import pytest

import llm_client as lc
import model_availability as availability
from llm_client import Backend
from review_evidence import assemble_evidence

# Read by conftest.py: these tests run with the rule as shipped.
REAL_PUBLIC_ONLY_RULE = True

_FREE = "vendor/review-model:free"
_CONTEXTS = {
    "not_public": {"repo": "o/r", "pr_number": 1, "repo_private": True},
    "not_stated": {"repo": "o/r", "pr_number": 1},
    "no_context": None,
}
_PUBLIC = {"repo": "o/r", "pr_number": 1, "repo_private": False}
_PUBLIC_ONLY = (Backend.OPENROUTER, Backend.POOLSIDE, Backend.FREE_POOL)


@pytest.fixture
def hosts(monkeypatch) -> list[str]:
    """The hosts called. Only the free provider answers; every other is down."""
    called: list[str] = []

    def post(url, **kwargs):
        host = urlsplit(str(url)).hostname or ""
        called.append(host)
        if host != "openrouter.ai":
            raise httpx.ConnectError("down")
        found = {"findings": [{"path": "src/x.py", "line": 1, "rule": "null-deref",
                               "severity": "high", "message": "crashes on an empty list"}]}
        return httpx.Response(200, json={
            "model": _FREE, "choices": [{"message": {"content": json.dumps(found)}}],
        })

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    monkeypatch.setattr(lc, "_FLAP_SLEEP", lambda s: None)
    monkeypatch.setattr(lc, "_load_openrouter_key", lambda: "k")
    monkeypatch.setattr(lc, "_load_poolside_key", lambda: "k")
    monkeypatch.setattr(lc, "_OPENROUTER_REVIEW_MODEL", _FREE)
    monkeypatch.setattr(
        availability, "acquire_free_tier_slot",
        lambda *a, **k: type("Admit", (), {"admitted": True})(),
    )
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://cave.test")
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "subscription")
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "tiered")
    # Only the paid pool is switched off here. The rule holds by itself.
    monkeypatch.setenv("GRUG_DISABLED_BACKENDS", "openrouter:paid,opencode-go")
    return called


def _review(ctx):
    hunk = lc.Hunk(path="src/x.py", body="@@ -1 +1 @@\n-a\n+b")
    return lc.review_diff(assemble_evidence([hunk], pr_context=ctx), installation_id=1)


@pytest.mark.parametrize("name", _CONTEXTS)
def test_a_review_calls_them_for_a_public_repository_only(hosts, name) -> None:
    out = _review(_CONTEXTS[name])
    assert "openrouter.ai" not in hosts and "inference.poolside.ai" not in hosts
    assert "cave.test" in hosts, "the walk did not run"
    # No other provider answered, so this is no review, and never a clean one.
    assert out.kind != "reviewed"


def test_a_public_review_may_still_use_the_free_tier(hosts) -> None:
    out = _review(_PUBLIC)
    assert "openrouter.ai" in hosts
    assert out.kind == "reviewed" and out.backend_used == Backend.OPENROUTER


@pytest.mark.parametrize("name", _CONTEXTS)
def test_the_scans_judge_calls_them_for_a_public_repository_only(hosts, name) -> None:
    from personas.code_reviewer.diff_parser import DiffHunk
    from personas.code_reviewer.sast import Candidate, judge_candidates

    candidate = Candidate(file="src/x.py", line=1, vuln_class="sql-injection", snippet="q + uid")
    hunk = DiffHunk(file_path="src/x.py", new_start=1, new_lines=frozenset({1}),
                    body="@@ -1 +1 @@\n+execute(q + uid)")
    judge_candidates((candidate,), (hunk,), 1, pr_context=_CONTEXTS[name])
    assert set(hosts) == {"cave.test"}


@pytest.mark.parametrize("backend", _PUBLIC_ONLY)
def test_the_guard_refuses_them_unless_public(monkeypatch, backend) -> None:
    monkeypatch.setenv("GRUG_DISABLED_BACKENDS", "openrouter:paid")
    config = lc._BACKEND_CONFIGS.get(backend) or lc.BackendConfig(
        backend=backend, url="http://cave.test/free", model="free-pool", key_loader=lambda: "k",
    )
    if backend == Backend.OPENROUTER:
        config = lc.replace(config, model=_FREE)
    with pytest.raises(lc.BackendDisabledError, match="public repositories only"):
        availability._refuse_unusable_backend(config, public=False)
    availability._refuse_unusable_backend(config, public=True)


def test_the_shipped_rule_names_all_three() -> None:
    assert availability._PUBLIC_ONLY_BACKENDS == frozenset(_PUBLIC_ONLY)
