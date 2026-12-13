"""Create the two opt-in PR labels that trigger Grug commands."""

from __future__ import annotations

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


def ensure_command_labels(token: str, owner: str, repo: str) -> bool:
    """Ensure both trigger labels exist; safe to call on install and PR events."""
    key = (owner.lower(), repo.lower())
    if key in _READY:
        return True
    base = f"{_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github+json",
    }
    for name, color, description in _LABELS:
        path = f"{base}/labels/{quote(name, safe='')}"
        found = httpx.get(path, headers=headers, timeout=_TIMEOUT)
        if found.status_code == 200:
            continue
        if found.status_code != 404:
            return False
        created = httpx.post(
            f"{base}/labels",
            json={"name": name, "color": color, "description": description},
            headers=headers,
            timeout=_TIMEOUT,
        )
        # 422 is the harmless race where another worker created it first.
        if created.status_code not in (201, 422):
            return False
    if len(_READY) >= _READY_MAX:
        _READY.clear()
    _READY.add(key)
    return True
