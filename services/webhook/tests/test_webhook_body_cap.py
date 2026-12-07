"""The webhook receiver refuses a body larger than GitHub ever sends.

GitHub caps webhook payloads at 25 MB and does not deliver a larger one, so
any bigger body on the public webhook route is not a GitHub delivery. Before
the cap, the receiver buffered the whole body in memory and only then checked
the HMAC signature, so an unsigned caller could push the pod toward its memory
limit with a few large requests. These tests prove the receiver answers 413
without reading the body past the cap, without loading the webhook secret and
without computing the HMAC, whether the caller declares the size or streams a
chunked body.
"""

from __future__ import annotations

import hashlib
import hmac

import pytest
from fastapi.testclient import TestClient

_WEBHOOK_SECRET = "test-webhook-secret-v1"
_SMALL_CAP = 1024


def _sign(secret: str, body: bytes) -> str:
    sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={sig}"


@pytest.fixture
def _env(monkeypatch):
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET_SSM", "/grug/test-webhook-secret")
    monkeypatch.setenv("GRUG_DDB_TABLE", "grug-main-test")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    import dispatcher
    import main as webhook_main

    calls = {"secret": 0, "dispatch": 0}

    def _secret() -> str:
        calls["secret"] += 1
        return _WEBHOOK_SECRET

    def _dispatch(event, payload, *, delivery_id=""):
        calls["dispatch"] += 1
        return {"status": "no_op", "reason": "stubbed"}

    monkeypatch.setattr(webhook_main, "get_webhook_secret", _secret)
    monkeypatch.setattr(dispatcher, "dispatch", _dispatch)
    # A small cap keeps the tests cheap; the real cap is checked separately.
    # raising=False lets the behavior tests run (and fail) against a receiver
    # that has no cap at all.
    monkeypatch.setattr(
        webhook_main, "MAX_WEBHOOK_BODY_BYTES", _SMALL_CAP, raising=False
    )
    return TestClient(webhook_main.app), calls


def test_cap_matches_github_payload_limit():
    import main as webhook_main

    assert webhook_main.MAX_WEBHOOK_BODY_BYTES == 25 * 1024 * 1024


def test_declared_oversize_body_returns_413_before_secret_load(_env):
    client, calls = _env
    body = b'{"pad":"' + b"a" * (_SMALL_CAP + 1) + b'"}'
    r = client.post(
        "/webhook/github",
        content=body,
        headers={
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign(_WEBHOOK_SECRET, body),
        },
    )
    assert r.status_code == 413
    assert r.json()["detail"] == "body_too_large"
    # Refused before the secret load and the HMAC, and never dispatched, even
    # though the body carries a valid signature.
    assert calls == {"secret": 0, "dispatch": 0}


def test_chunked_oversize_body_returns_413_without_content_length(_env):
    """A chunked body carries no Content-Length, so the cap must also hold
    while the body streams in, not only on the declared size."""
    client, calls = _env
    chunk = b"a" * 256

    def _chunks():
        for _ in range(_SMALL_CAP // len(chunk) + 2):
            yield chunk

    r = client.post(
        "/webhook/github",
        content=_chunks(),
        headers={"X-GitHub-Event": "pull_request", "X-Hub-Signature-256": "sha256=00"},
    )
    assert r.status_code == 413
    assert calls == {"secret": 0, "dispatch": 0}


def test_chunked_body_stops_reading_at_the_cap():
    """The streaming read stops at the first chunk past the cap and never asks
    the transport for the rest of the body."""
    import asyncio

    import main as webhook_main

    pulled = {"chunks": 0}

    class _FakeRequest:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        async def stream(self):
            for _ in range(1000):
                pulled["chunks"] += 1
                yield b"a" * 100

    body = asyncio.run(webhook_main._read_capped_body(_FakeRequest(), cap=250))
    assert body is None
    assert pulled["chunks"] == 3


def test_body_at_the_cap_is_accepted_and_dispatched(_env):
    client, calls = _env
    prefix, suffix = b'{"pad":"', b'"}'
    body = prefix + b"a" * (_SMALL_CAP - len(prefix) - len(suffix)) + suffix
    assert len(body) == _SMALL_CAP
    r = client.post(
        "/webhook/github",
        content=body,
        headers={
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "cap-boundary",
            "X-Hub-Signature-256": _sign(_WEBHOOK_SECRET, body),
        },
    )
    assert r.status_code == 200
    assert r.json()["delivery_id"] == "cap-boundary"
    assert calls == {"secret": 1, "dispatch": 1}


def test_oversize_body_logs_distinct_event(_env, caplog):
    import logging

    client, _calls = _env
    caplog.set_level(logging.INFO)
    client.post(
        "/webhook/github",
        content=b"a" * (_SMALL_CAP + 1),
        headers={"X-GitHub-Event": "pull_request"},
    )
    msgs = [r.getMessage() for r in caplog.records]
    assert "webhook_body_too_large" in msgs
    assert "webhook_signature_invalid" not in msgs
    assert "webhook_unsigned_probe" not in msgs
