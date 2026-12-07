"""The dashboard API refuses a request body over a fixed cap.

The Cloudflare Worker in front of grug-api streams any request body through
to the pod, and FastAPI reads and parses a route's JSON body before it runs
the route's auth dependency. Before the cap, a caller with no session could
send a large body to an admin route and the pod would buffer it, parse it
into Python objects and validate it, and only then answer 401. A body of
empty JSON objects grows about 25 times in memory when parsed, so one such
request near the edge's own limit is enough to push a 512Mi pod past its
memory limit. These tests prove the API answers 413 before any of that
happens, whether the caller declares the size or streams a chunked body, and
that a legitimate body below the cap still reaches its route.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

_IMPORT = "/api/v1/admin/learnings/import"


def _cap() -> int:
    import body_limit

    return body_limit.MAX_API_BODY_BYTES


def _admin():
    from adapters.user_store import UserIdentity

    return UserIdentity(
        github_user_id="100", login="op", role="admin", tier="lifetime",
        allowlisted=True, created_at="", allowlisted_at=None, allowlisted_by=None,
    )


def _oversize_import_body(cap: int) -> bytes:
    """A JSON import document of empty objects just over `cap` bytes: the
    shape that grows the most when parsed."""
    head, tail = b'{"document":{"learnings":[', b"]}}"
    n = (cap - len(head) - len(tail)) // 3 + 2
    body = head + b",".join([b"{}"] * n) + tail
    assert len(body) > cap
    return body


def test_cap_fits_the_largest_legitimate_import():
    """A full import (2000 learnings at the 1000-character text cap, with a
    scope and the other portable fields) must still fit under the cap."""
    import json

    import cave_drawings as cd

    item = {
        "text": "x" * cd.MAX_TEXT_CHARS,
        "repo": "owner/name",
        "scope_path": "p" * cd.MAX_SCOPE_CHARS,
        "source_pr": 123456,
        "source_comment_id": 1234567890123,
        "author": "a" * 39,
        "created_at": "2026-01-01T00:00:00+00:00",
        "reason": "r" * 200,
        "origin": "reply",
        "status": "active",
    }
    body = json.dumps(
        {"document": {"learnings": [item] * cd.MAX_IMPORT_LEARNINGS}, "dry_run": True}
    ).encode()
    assert len(body) < _cap()


def test_cap_is_four_mebibytes():
    assert _cap() == 4 * 1024 * 1024


def test_unauthenticated_oversize_body_is_413_not_401():
    """No session cookie: before the cap the API read and parsed the whole
    body and only then answered 401 from the route's auth dependency."""
    from main import app

    body = _oversize_import_body(4 * 1024 * 1024)
    r = TestClient(app).post(
        _IMPORT, content=body, headers={"Content-Type": "application/json"}
    )
    assert r.status_code == 413
    assert r.json() == {"detail": "body_too_large"}


def test_oversize_body_never_reaches_the_route(monkeypatch):
    """Even for an admin, an oversize body is refused before the route runs."""
    import learnings
    from auth.dependencies import require_admin
    from main import app

    calls: list[object] = []

    def _plan(*a, **kw):
        calls.append(a)
        raise HTTPException(status_code=418, detail="route ran")

    monkeypatch.setattr(learnings, "plan_import", _plan)
    app.dependency_overrides[require_admin] = _admin
    try:
        r = TestClient(app).post(
            _IMPORT,
            content=_oversize_import_body(4 * 1024 * 1024),
            headers={"Content-Type": "application/json"},
        )
    finally:
        app.dependency_overrides.pop(require_admin, None)
    assert r.status_code == 413
    assert calls == []


def test_oversize_body_keeps_cors_headers():
    """The 413 comes from inside CORSMiddleware, so the dashboard can read it."""
    from main import app

    r = TestClient(app).post(
        _IMPORT,
        content=_oversize_import_body(4 * 1024 * 1024),
        headers={"Content-Type": "application/json", "Origin": "https://grug.lol"},
    )
    assert r.status_code == 413
    assert r.headers.get("access-control-allow-origin") == "https://grug.lol"


def test_small_body_still_reaches_the_route():
    """A normal body below the cap is untouched: no cookie, so 401 from the
    route's own auth, not 413."""
    from main import app

    r = TestClient(app).post(
        _IMPORT,
        json={"document": {"learnings": []}, "dry_run": True},
    )
    assert r.status_code == 401


# The behavior below uses a tiny app with a small cap so it stays cheap.

_SMALL = 1024


@pytest.fixture
def small_app():
    from body_limit import BodySizeLimitMiddleware

    seen: dict[str, object] = {"route": 0}
    app = FastAPI()

    @app.post("/echo")
    async def echo(request: Request) -> dict[str, int]:
        seen["route"] = int(seen["route"]) + 1
        return {"len": len(await request.body())}

    app.add_middleware(BodySizeLimitMiddleware, max_bytes=_SMALL)
    return TestClient(app), seen


def test_declared_oversize_is_refused_without_calling_the_app(small_app):
    client, seen = small_app
    r = client.post("/echo", content=b"a" * (_SMALL + 1))
    assert r.status_code == 413
    assert r.json() == {"detail": "body_too_large"}
    assert seen["route"] == 0


def test_body_at_the_cap_passes(small_app):
    client, _ = small_app
    r = client.post("/echo", content=b"a" * _SMALL)
    assert r.status_code == 200
    assert r.json() == {"len": _SMALL}


def test_streamed_oversize_is_cut_off_at_the_cap():
    """A chunked body declares no length; reading stops at the first chunk
    past the cap instead of buffering the rest. Driven at the ASGI level so
    the test sees exactly how many chunks the server was asked for (the test
    client reads a streamed body eagerly)."""
    import asyncio

    from body_limit import BodySizeLimitMiddleware

    inner = FastAPI()

    @inner.post("/echo")
    async def echo(request: Request) -> dict[str, int]:
        return {"len": len(await request.body())}

    app = BodySizeLimitMiddleware(inner, max_bytes=_SMALL)
    pulled = {"chunks": 0}
    sent: list[dict] = []

    async def receive():
        pulled["chunks"] += 1
        return {"type": "http.request", "body": b"a" * 512, "more_body": True}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": "/echo", "raw_path": b"/echo",
        "root_path": "", "query_string": b"", "server": ("testserver", 80),
        "client": ("testclient", 1), "headers": [(b"transfer-encoding", b"chunked")],
    }
    asyncio.run(app(scope, receive, send))

    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 413
    # 1024-byte cap, 512-byte chunks: the third chunk crosses it.
    assert pulled["chunks"] == 3


def test_streamed_body_under_the_cap_passes(small_app):
    client, _ = small_app

    def gen():
        yield b"a" * 400
        yield b"b" * 400

    r = client.post("/echo", content=gen())
    assert r.status_code == 200
    assert r.json() == {"len": 800}


def test_get_is_untouched(small_app):
    client, _ = small_app
    r = client.get("/echo")
    assert r.status_code == 405
