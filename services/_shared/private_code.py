"""Private code stays on self-hosted models.

One question, asked in one place: `private_or_unknown`. Only a repository
known to be public, on a review nobody marked `engine:private`, is public
work. Unknown visibility counts as private.

One bar, at the one place where a model call leaves (`provider_wire`):
`refuse_outside`. Private work passes only to an address on the short list
`own_addresses`, compared as a whole string. A host name is not enough: the
gateway's host also serves the free cloud pool under another path, and an
address inside the cluster can be a forwarder to a cloud plan. Whatever a
caller forgot, private work to any other address fails before it is sent.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import Any

import httpx

import deep_shadow
from retry_after import parse_retry_after

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.private_code")

_CHAT = "/v1/chat/completions"
# The gateway's route that is served by the self-hosted models or not at all.
_PRIVATE_ROUTE = "/private"


# The gateway's words for "not now": no self-hosted model can take the call yet.
_BUSY_TYPES = frozenset({"spark_gateway_sparks_unavailable", "spark_gateway_queue_full"})
_BUSY_WAIT_SECONDS = 30.0
_BUSY_WAIT_BOUNDS = (5.0, 60.0)


class PrivateCodeRefused(httpx.RequestError):
    """Private work was about to go to an address that is not our own. A
    RequestError, so every caller treats it as a backend that did not answer."""


def private_or_unknown(pr_context: Mapping[str, Any] | None) -> bool:
    """Whether this work must stay on self-hosted models.

    True unless the repository is known to be public. The `engine:private`
    mark can only add to that: it makes public work private, never the
    other way round."""
    context = pr_context or {}
    return context.get("repo_private") is not False or bool(context.get("engine_private"))


def repo_private(payload: Mapping[str, Any]) -> bool | None:
    """The payload's repo visibility, or None when it does not say (#1269).
    Only a real bool is trusted."""
    private = (payload.get("repository") or {}).get("private")
    if isinstance(private, bool):
        return private
    base_repo = ((payload.get("pull_request") or {}).get("base") or {}).get("repo") or {}
    private = base_repo.get("private")
    return private if isinstance(private, bool) else None


def _gateway() -> str:
    return os.getenv("GRUG_CAVE_GATEWAY_URL", "").strip().rstrip("/")


def private_address(url: str) -> str:
    """The address private work takes instead of `url`: the gateway's
    self-hosted-only route for the gateway's plain chat route, else `url`."""
    base = _gateway()
    return f"{base}{_PRIVATE_ROUTE}{_CHAT}" if base and url == f"{base}{_CHAT}" else url


def own_addresses() -> frozenset[str]:
    """Every address private work may go to."""
    addresses = set()
    if base := _gateway():
        addresses.add(f"{base}{_PRIVATE_ROUTE}{_CHAT}")
    arm = deep_shadow.resolve_deep_arm()
    if arm is not None:
        addresses.add(f"{arm.base_url}{_CHAT}")
    return frozenset(addresses)


def refuse_outside(url: str, *, public: bool) -> None:
    """The last bar: raise unless `url` may receive this work. The log line
    carries neither the content nor the address."""
    if public or url in own_addresses():
        return
    log.error("private_code_refused_outside_address")
    raise PrivateCodeRefused("private code goes to self-hosted models only")


def busy_wait_seconds(resp: httpx.Response) -> float | None:
    """How long to wait before asking the same address again, when this answer
    says the self-hosted models are busy. None for every other answer.
    Private work has no other address to go on to."""
    if resp.status_code != 503:
        return None
    try:
        error = resp.json().get("error")
    except (ValueError, AttributeError):
        return None
    if not isinstance(error, dict) or error.get("type") not in _BUSY_TYPES:
        return None
    low, high = _BUSY_WAIT_BOUNDS
    asked = parse_retry_after(resp.headers.get("Retry-After")) or _BUSY_WAIT_SECONDS
    return min(max(asked, low), high)
