"""Shared process-scoped httpx.Client connection pools for GitHub and LLM calls.

Lazily initializes two thread-safe `httpx.Client` singletons with explicit
connection limits so sequential workflow steps, retries, and pagination loops
reuse warm TCP/TLS connections instead of opening a fresh socket per call.

Neither shared client carries a default `Authorization` header: callers pass
per-request auth headers (installation token, App JWT, or provider key) so
credentials never leak across installations or providers. Neither keeps cookies
either, for the same reason: one client serves every caller.

Test-seam compatibility: existing tests monkeypatch top-level `httpx.{get,post,
put,patch,delete,request}` or `httpx.Client`. The dispatch helpers here compare
against the original `httpx` callables captured at import time and delegate to
any active monkeypatch, while routing unpatched calls (including tests using
`set_client_for_tests()` or `httpx.Client.send` patches) through the shared
pooled client.
"""

from __future__ import annotations

import atexit
import logging
import threading
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any, Literal

import httpx

log = logging.getLogger("grug.http_pool")

PoolName = Literal["github", "llm"]

# A call sent at the moment the other side closes its idle connection fails, and
# most callers do not ask twice. So each pool lets go first. Measured live on
# 2026-12-28: GitHub closes after 30 seconds, our own model gateway after 5.
GITHUB_POOL_LIMITS = httpx.Limits(
    max_connections=100,
    max_keepalive_connections=20,
    keepalive_expiry=20.0,
)

LLM_POOL_LIMITS = httpx.Limits(
    max_connections=50,
    max_keepalive_connections=10,
    keepalive_expiry=3.0,
)

_ORIG_HTTPX_REQUEST = httpx.request
_ORIG_HTTPX_GET = httpx.get
_ORIG_HTTPX_POST = httpx.post
_ORIG_HTTPX_PUT = httpx.put
_ORIG_HTTPX_PATCH = httpx.patch
_ORIG_HTTPX_DELETE = httpx.delete
_ORIG_HTTPX_CLIENT = httpx.Client

_lock = threading.Lock()
_github_client: httpx.Client | None = None
_llm_client: httpx.Client | None = None


def _build_client(limits: httpx.Limits) -> httpx.Client:
    """Create one pooled httpx.Client with no default Authorization header and a
    cookie jar that keeps nothing."""
    keeps_nothing = CookieJar(DefaultCookiePolicy(allowed_domains=[]))
    return httpx.Client(limits=limits, cookies=keeps_nothing)


def get_github_client() -> httpx.Client:
    """Return the process-scoped pooled httpx.Client for GitHub API calls."""
    global _github_client
    with _lock:
        if _github_client is None or _github_client.is_closed:
            _github_client = _build_client(GITHUB_POOL_LIMITS)
        return _github_client


def get_llm_client() -> httpx.Client:
    """Return the process-scoped pooled httpx.Client for LLM provider calls."""
    global _llm_client
    with _lock:
        if _llm_client is None or _llm_client.is_closed:
            _llm_client = _build_client(LLM_POOL_LIMITS)
        return _llm_client


def _close_quietly(client: httpx.Client | None, pool_name: str) -> None:
    if client is None or client.is_closed:
        return
    try:
        client.close()
    except (httpx.HTTPError, RuntimeError, OSError) as exc:
        log.warning(
            "http_pool_close_failed",
            extra={"pool": pool_name, "error": type(exc).__name__},
        )


def close_all_clients() -> None:
    """Close and clear all pooled clients. Safe to call multiple times."""
    global _github_client, _llm_client
    with _lock:
        github_client = _github_client
        llm_client = _llm_client
        _github_client = None
        _llm_client = None
    _close_quietly(github_client, "github")
    _close_quietly(llm_client, "llm")


def reset_clients_for_tests() -> None:
    """Close and clear both singleton clients between test cases."""
    close_all_clients()


def set_client_for_tests(pool: PoolName, client: httpx.Client | None) -> None:
    """Inject a custom httpx.Client (e.g. MockTransport-backed) for tests."""
    global _github_client, _llm_client
    if pool not in ("github", "llm"):
        raise ValueError(f"unknown pool name: {pool!r} (expected 'github' or 'llm')")
    with _lock:
        if pool == "github":
            previous = _github_client
            _github_client = client
        else:
            previous = _llm_client
            _llm_client = client
    if previous is not client:
        _close_quietly(previous, pool)


def is_client_patched() -> bool:
    """True when a test has monkeypatched `httpx.Client`."""
    return httpx.Client is not _ORIG_HTTPX_CLIENT


def github_request(method: str, url: str, **kwargs: Any) -> httpx.Response:
    """Send a GitHub HTTP request via the shared pool (or patched httpx.request)."""
    if httpx.request is not _ORIG_HTTPX_REQUEST:
        return httpx.request(method, url, **kwargs)
    return get_github_client().request(method, url, **kwargs)


def github_get(url: str, **kwargs: Any) -> httpx.Response:
    """Send a GitHub GET request via the shared pool (or patched httpx.get)."""
    if httpx.get is not _ORIG_HTTPX_GET:
        return httpx.get(url, **kwargs)
    return get_github_client().get(url, **kwargs)


def github_post(url: str, **kwargs: Any) -> httpx.Response:
    """Send a GitHub POST request via the shared pool (or patched httpx.post)."""
    if httpx.post is not _ORIG_HTTPX_POST:
        return httpx.post(url, **kwargs)
    return get_github_client().post(url, **kwargs)


def github_put(url: str, **kwargs: Any) -> httpx.Response:
    """Send a GitHub PUT request via the shared pool (or patched httpx.put)."""
    if httpx.put is not _ORIG_HTTPX_PUT:
        return httpx.put(url, **kwargs)
    return get_github_client().put(url, **kwargs)


def github_patch(url: str, **kwargs: Any) -> httpx.Response:
    """Send a GitHub PATCH request via the shared pool (or patched httpx.patch)."""
    if httpx.patch is not _ORIG_HTTPX_PATCH:
        return httpx.patch(url, **kwargs)
    return get_github_client().patch(url, **kwargs)


def github_delete(url: str, **kwargs: Any) -> httpx.Response:
    """Send a GitHub DELETE request via the shared pool (or patched httpx.delete)."""
    if httpx.delete is not _ORIG_HTTPX_DELETE:
        return httpx.delete(url, **kwargs)
    return get_github_client().delete(url, **kwargs)


def llm_post(url: str, **kwargs: Any) -> httpx.Response:
    """Send an LLM POST request via the shared pool (or patched httpx.post)."""
    if httpx.post is not _ORIG_HTTPX_POST:
        return httpx.post(url, **kwargs)
    return get_llm_client().post(url, **kwargs)


atexit.register(close_all_clients)
