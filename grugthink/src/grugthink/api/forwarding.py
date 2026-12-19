"""Standby replicas forward API calls to the Discord lease holder.

Every replica serves the dashboard, but the bots run only on the lease holder,
so bot status, start/stop and chat settings are only true there. A standby
forwards each `/api/` request (health and version excepted) to the holder's
address from the lease row and returns its answer. When no live holder is
known, or the holder does not answer, the standby handles the request itself
from the shared database, so the dashboard keeps answering through a handover.
"""

from __future__ import annotations

import asyncio
import time
from typing import Optional

import httpx
from fastapi import Request
from fastapi.responses import Response

from ..logging_config import get_logger

log = get_logger(__name__)

FORWARDED_HEADER = "x-grugthink-forwarded-by"
LOCAL_PATHS = frozenset({"/api/health", "/api/version"})
# Hop-by-hop headers, plus the ones httpx recomputes for the decoded body.
_DROP_REQUEST = frozenset({"host", "content-length", "connection", "keep-alive", "transfer-encoding", "upgrade"})
_DROP_RESPONSE = frozenset({"content-length", "content-encoding", "connection", "keep-alive", "transfer-encoding"})


class LeaderForwarder:
    """Decides per request whether to forward, and forwards."""

    def __init__(
        self,
        elector,
        lease_store,
        timeout_seconds: float = 10.0,
        cache_seconds: float = 1.0,
        client: Optional[httpx.AsyncClient] = None,
    ):
        self.elector = elector
        self.lease_store = lease_store
        self.timeout_seconds = timeout_seconds
        self.cache_seconds = cache_seconds
        self._cached: Optional[str] = None
        self._cached_at = float("-inf")
        self._client = client

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout_seconds)
        return self._client

    async def leader_address(self) -> Optional[str]:
        """The live holder's address when it is another replica, cached briefly."""
        now = time.monotonic()
        if now - self._cached_at < self.cache_seconds:
            return self._cached
        try:
            lease = await asyncio.to_thread(self.lease_store.current)
        except Exception as e:
            log.warning("Could not read the Discord lease", extra={"error": str(e)})
            lease = None
        address = None
        if lease is not None and lease.live and lease.holder != self.elector.holder and lease.address:
            address = lease.address
        self._cached, self._cached_at = address, now
        return address

    def should_consider(self, request: Request) -> bool:
        path = request.url.path
        return (
            path.startswith("/api/")
            and path not in LOCAL_PATHS
            and FORWARDED_HEADER not in request.headers
            and not self.elector.is_leader
        )

    async def forward(self, request: Request) -> Optional[Response]:
        """The holder's response, or None to handle the request here."""
        if not self.should_consider(request):
            return None
        address = await self.leader_address()
        if not address:
            return None
        headers = {k: v for k, v in request.headers.items() if k.lower() not in _DROP_REQUEST}
        headers[FORWARDED_HEADER] = self.elector.holder
        try:
            url = address.rstrip("/") + request.url.path
            if request.url.query:
                url += "?" + request.url.query
            upstream = await self._http().request(request.method, url, content=await request.body(), headers=headers)
        except httpx.HTTPError as e:
            log.warning(
                "Lease holder did not answer; handling the request here",
                extra={"path": request.url.path, "error": str(e)},
            )
            self._cached_at = float("-inf")
            return None
        response = Response(content=upstream.content, status_code=upstream.status_code)
        # multi_items keeps repeated headers such as set-cookie.
        response.raw_headers.extend(
            (k.lower().encode("latin-1"), v.encode("latin-1"))
            for k, v in upstream.headers.multi_items()
            if k.lower() not in _DROP_RESPONSE
        )
        return response

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


def install(app, forwarder: LeaderForwarder) -> None:
    """Add the forwarding middleware to `app`."""

    @app.middleware("http")
    async def _forward_to_leader(request: Request, call_next):
        forwarded = await forwarder.forward(request)
        if forwarded is not None:
            return forwarded
        return await call_next(request)
