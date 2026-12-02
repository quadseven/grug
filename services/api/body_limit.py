"""Refuse a dashboard API request body over a fixed cap (#1921).

The edge worker streams any request body through to the pod, and FastAPI
reads and parses a route's JSON body before it runs the route's auth
dependency. Without a cap, a caller with no session could make the pod buffer,
parse and validate a body of any size the edge accepts before it answered 401.
A body of empty JSON objects grows about 25 times in memory when parsed, so
one request near the edge's limit could push a pod past its memory limit.

This is a pure ASGI middleware (not BaseHTTPMiddleware) so it sees the raw
`receive` channel. A declared Content-Length over the cap is answered with 413
before the app runs. A chunked body, or one whose declared length understates
it, is counted as it is read and refused at the first chunk past the cap.
"""

from __future__ import annotations

import logging

from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger("grug.api.body_limit")

# The largest body the API takes. A full learnings import (2000 learnings at
# the 1000-character text cap) is about 3 MiB, and every other route's body is
# a few hundred bytes. At 4 MiB, the worst-shaped JSON body peaks near 100 MiB
# of Python objects while it is parsed, well inside a pod's memory limit.
MAX_API_BODY_BYTES = 4 * 1024 * 1024

_DETAIL = "body_too_large"


def _declared_length(scope: Scope) -> int | None:
    for name, value in scope.get("headers", ()):
        if name == b"content-length":
            text = value.decode("latin-1").strip()
            return int(text) if text.isdigit() else None
    return None


def _log_refused(scope: Scope, cap: int, *, declared: int | None) -> None:
    log.warning(
        "api_body_too_large",
        extra={
            "path": scope.get("path", ""),
            "method": scope.get("method", ""),
            "declared_len": declared if declared is not None else "",
            "cap": cap,
        },
    )


class BodySizeLimitMiddleware:
    """Answer 413 for any HTTP request body larger than `max_bytes`."""

    def __init__(self, app: ASGIApp, max_bytes: int = MAX_API_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        cap = self.max_bytes
        declared = _declared_length(scope)
        if declared is not None and declared > cap:
            _log_refused(scope, cap, declared=declared)
            await JSONResponse({"detail": _DETAIL}, status_code=413)(scope, receive, send)
            return

        received = 0
        response_started = False

        async def capped_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > cap:
                    _log_refused(scope, cap, declared=declared)
                    # FastAPI re-raises an HTTPException raised while it reads
                    # the body, so the route answers 413 instead of turning it
                    # into its generic 400 for an unreadable body.
                    raise HTTPException(status_code=413, detail=_DETAIL)
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, capped_receive, tracking_send)
        except HTTPException as exc:
            # A body read outside a route's exception handling (for example in
            # another middleware) still ends as a 413, not a 500.
            if exc.status_code != 413 or response_started:
                raise
            await JSONResponse({"detail": _DETAIL}, status_code=413)(scope, receive, send)
