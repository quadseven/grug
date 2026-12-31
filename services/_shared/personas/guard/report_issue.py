"""Find the open issue that holds one of Guard's weekly reports."""
from __future__ import annotations

from urllib.parse import quote

import httpx

_FETCH_TIMEOUT = 10
_PAGE_SIZE = 100
_MAX_PAGES = 20


def find_open_report(token: str, owner: str, repo: str, marker: str) -> int | None:
    """Number of the open issue whose body holds `marker`, or None when no open issue does.

    The body marker is the identity, never the title: a title match could overwrite a
    user's issue, and a retitled report would be filed twice (#492). GitHub lists the
    newest first and counts pull requests, so a report a week old can stand behind many
    pages. A list that does not end within `_MAX_PAGES` raises ValueError, because None
    would file a second report.
    """
    for page in range(1, _MAX_PAGES + 1):
        resp = httpx.get(
            f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/issues",
            params={"state": "open", "per_page": _PAGE_SIZE, "page": page},
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=_FETCH_TIMEOUT,
        )
        resp.raise_for_status()
        issues = resp.json() or []
        for issue in issues:
            if not issue.get("pull_request") and marker in (issue.get("body") or ""):
                return int(issue["number"])
        if len(issues) < _PAGE_SIZE:
            return None
    raise ValueError(f"{owner}/{repo} has more than {_MAX_PAGES * _PAGE_SIZE} open issues")
