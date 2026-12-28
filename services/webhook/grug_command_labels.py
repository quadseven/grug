"""Create the two opt-in PR labels that trigger Grug commands."""

from __future__ import annotations

import threading
from urllib.parse import quote

import httpx

_API = "https://api.github.com"
_TIMEOUT = 10.0
_LABELS = (
    ("grug:improve", "8250df", "Queue an Elder re-review."),
    ("grug:recheck", "1f6feb", "Run the Chief plan check."),
)
# Repos whose labels are known to exist. Bounded: past _READY_MAX the set is
# emptied and repos are checked again, which also catches a label someone deleted.
_READY_MAX = 4096
_READY: set[tuple[str, str]] = set()
_READY_LOCK = threading.Lock()


def ensure_command_labels(token: str, owner: str, repo: str) -> bool:
    """Ensure both trigger labels exist; safe to call on install and PR events."""
    key = (owner.lower(), repo.lower())
    with _READY_LOCK:
        if key in _READY:
            return True
    base = f"{_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github+json",
    }
    for name, color, description in _LABELS:
        created = httpx.post(
            f"{base}/labels",
            json={"name": name, "color": color, "description": description},
            headers=headers,
            timeout=_TIMEOUT,
        )
        # 422 means the label already exists (or another worker created it first).
        if created.status_code not in (201, 422):
            return False
    with _READY_LOCK:
        if len(_READY) >= _READY_MAX:
            _READY.clear()
        _READY.add(key)
    return True
