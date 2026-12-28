"""Chief's linked-issue fetcher - the ONE impure builder behind
`check_linked_issue_completeness` (#782).

`evaluate_pull_request` stays pure (spec 0002): the fetcher is a parameter
it receives, never a call it makes. Every caller that evaluates a PR for
real must pass a fetcher built HERE - the `pull_request` webhook dispatch
and the `/grug recheck` comment path both do. Pre-#782 only the webhook
path built one (inline, in `webhook_dispatch.py`); the recheck path called
`evaluate_pull_request(pr_body)` bare, so its `linked-issue-completeness`
check structurally hit the no-fetcher fail-open branch and a stale red
row could be turned green by a comment without the check ever running.
One builder, imported by both, is what keeps the two paths from
diverging again.

Imports stay inside the builder: the ACK path pays import cost only when
a persona actually dispatches, and the `github_app_auth` patch target
the tests intercept keeps working.
"""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from personas.tpm.dor_checks import IssueFacts, IssueFactsFetcher, IssueFetcher
from personas.tpm.sibling_evidence import SiblingFetcher, SiblingPr

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.persona.tpm.issue_fetcher")

# The timeline carries label churn too; three pages reach the references of
# any ticket seen so far, and the ones past them only cost evidence.
_MAX_TIMELINE_PAGES = 3
_MAX_SIBLINGS = 20
_MAX_FILES = 300


def _github_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github+json",
    }


def _issue_url(owner: str, repo: str, number: int) -> str:
    from urllib.parse import quote
    return (
        f"https://api.github.com/repos/{quote(owner, safe='')}/"
        f"{quote(repo, safe='')}/issues/{int(number)}"
    )


def _fetch_issue_payload(token: str, owner: str, repo: str, number: int) -> dict[str, Any]:
    import httpx  # type: ignore

    r = httpx.get(
        _issue_url(owner, repo, number),
        headers=_github_headers(token),
        timeout=10,
    )
    r.raise_for_status()
    return r.json() or {}


def _fetch_parent_info(token: str, owner: str, repo: str, number: int) -> tuple[int | None, str]:
    import httpx  # type: ignore

    p = httpx.get(
        f"{_issue_url(owner, repo, number)}/parent",
        headers=_github_headers(token),
        timeout=10,
    )
    if p.status_code == 404:
        return None, ""
    p.raise_for_status()
    epic = p.json() or {}
    return epic.get("number"), _repo_of(epic)


def _fetch_changed_files_paginated(
    token: str, owner: str, repo: str, pr_number: int,
) -> list[str]:
    from urllib.parse import quote
    import httpx  # type: ignore

    url = (
        f"https://api.github.com/repos/{quote(owner, safe='')}/"
        f"{quote(repo, safe='')}/pulls/{int(pr_number)}/files"
    )
    files: list[str] = []
    page = 1
    while len(files) < _MAX_FILES:
        r = httpx.get(
            url,
            params={"per_page": 100, "page": page},
            headers=_github_headers(token),
            timeout=10,
        )
        r.raise_for_status()
        batch = r.json() or []
        if not batch:
            break
        files.extend(f["filename"] for f in batch)
        if len(batch) < 100:
            break
        page += 1
    return files[:_MAX_FILES]


def _build_issue_facts(
    number: int, issue: dict[str, Any], parent: int | None, parent_repo: str,
) -> IssueFacts:
    return IssueFacts(
        number=int(number),
        title=issue.get("title") or "",
        body=issue.get("body") or "",
        labels=tuple(
            (label.get("name") or "") if isinstance(label, dict) else str(label)
            for label in issue.get("labels") or []
        ),
        sub_issue_count=int((issue.get("sub_issues_summary") or {}).get("total") or 0),
        parent_number=parent,
        is_pull_request=bool(issue.get("pull_request")),
        parent_repo=parent_repo,
    )


class ChiefFetchContext:
    """Request-scoped in-memory cache for GitHub reads during one Chief evaluation.

    Lifetime is strictly one webhook dispatch or `/grug recheck` invocation:
    nothing is stored at module scope, so stale GitHub state never leaks
    across deliveries. Transient errors are not cached, preserving each
    check's fail-open `skipped` semantics.
    """

    def __init__(
        self, *, installation_id: int, owner: str, repo: str, pr_number: int = 0,
    ) -> None:
        self.installation_id = installation_id
        self.owner = owner
        self.repo = repo
        self.pr_number = pr_number
        self._issues: dict[int, dict[str, Any]] = {}
        self._parents: dict[int, tuple[int | None, str]] = {}
        self._changed_files: list[str] | None = None
        self._siblings: dict[int, tuple[SiblingPr, ...]] = {}

    def _ensure_issue(self, token: str, number: int) -> dict[str, Any]:
        key = int(number)
        if key not in self._issues:
            self._issues[key] = _fetch_issue_payload(token, self.owner, self.repo, key)
        return self._issues[key]

    def _ensure_parent(self, token: str, number: int) -> tuple[int | None, str]:
        key = int(number)
        if key not in self._parents:
            self._parents[key] = _fetch_parent_info(token, self.owner, self.repo, key)
        return self._parents[key]

    def fetch_issue(self, number: int) -> str:
        key = int(number)
        if key in self._issues:
            return self._issues[key].get("body") or ""
        from github_app_auth import with_install_token_retry  # type: ignore

        issue = with_install_token_retry(
            self.installation_id, lambda token: self._ensure_issue(token, key),
        )
        return issue.get("body") or ""

    def fetch_issue_facts(self, number: int) -> IssueFacts:
        key = int(number)
        if key in self._issues and key in self._parents:
            parent, parent_repo = self._parents[key]
            return _build_issue_facts(key, self._issues[key], parent, parent_repo)
        from github_app_auth import with_install_token_retry  # type: ignore

        def _load(token: str) -> IssueFacts:
            issue = self._ensure_issue(token, key)
            parent, parent_repo = self._ensure_parent(token, key)
            return _build_issue_facts(key, issue, parent, parent_repo)

        return with_install_token_retry(self.installation_id, _load)

    def fetch_changed_files(self) -> list[str]:
        if self._changed_files is not None:
            return list(self._changed_files)
        from github_app_auth import with_install_token_retry  # type: ignore

        files = with_install_token_retry(
            self.installation_id,
            lambda token: _fetch_changed_files_paginated(
                token, self.owner, self.repo, self.pr_number,
            ),
        )
        self._changed_files = list(files)
        return list(self._changed_files)

    def fetch_siblings(self, number: int) -> tuple[SiblingPr, ...]:
        key = int(number)
        if key in self._siblings:
            return self._siblings[key]
        from github_app_auth import with_install_token_retry  # type: ignore

        siblings = with_install_token_retry(
            self.installation_id,
            lambda token: merged_siblings(
                token, self.owner, self.repo, key, pr_number=self.pr_number,
            ),
        )
        self._siblings[key] = siblings
        return siblings


def build_chief_fetch_context(
    *, installation_id: int, owner: str, repo: str, pr_number: int = 0,
) -> ChiefFetchContext:
    """Create a fresh request-scoped fetch cache for one Chief evaluation."""
    return ChiefFetchContext(
        installation_id=installation_id,
        owner=owner,
        repo=repo,
        pr_number=pr_number,
    )


def build_issue_fetcher(
    *,
    installation_id: int,
    owner: str,
    repo: str,
    fetch_context: ChiefFetchContext | None = None,
) -> IssueFetcher:
    """Return a `number -> issue body` callable reading via the install
    token. Raises on any fetch failure (HTTP status, transport, auth) -
    `check_linked_issue_completeness` catches that and fails OPEN with the
    check marked `skipped`, so a GitHub blip never blocks merges and never
    masquerades as a pass either."""
    if fetch_context is not None:
        return fetch_context.fetch_issue

    def _fetch_issue_body(number: int) -> str:
        from github_app_auth import with_install_token_retry  # type: ignore
        return with_install_token_retry(
            installation_id,
            lambda token: _fetch_issue_payload(token, owner, repo, number).get("body") or "",
        )

    return _fetch_issue_body


def build_changed_files_fetcher(
    *,
    installation_id: int,
    owner: str,
    repo: str,
    pr_number: int,
    fetch_context: ChiefFetchContext | None = None,
) -> Callable[[], list[str]]:
    """Return a `() -> changed file paths` callable for the PR's diff.

    The in-scope check compares the PR's changed files against the linked
    issue's body (the scope oracle). Built as a no-arg callable capturing
    the PR coordinates, so `evaluate_pull_request` stays pure (the fetcher
    is a parameter, not a call inside it). Raises on fetch failure; the
    check fails OPEN with the check marked `skipped`."""
    if fetch_context is not None:
        return fetch_context.fetch_changed_files

    def _fetch_changed_files() -> list[str]:
        from github_app_auth import with_install_token_retry  # type: ignore
        return with_install_token_retry(
            installation_id,
            lambda token: _fetch_changed_files_paginated(token, owner, repo, pr_number),
        )

    return _fetch_changed_files


def build_issue_details_fetcher(
    *, installation_id: int, owner: str, repo: str,
) -> Callable[[int], dict[str, str]]:
    """Return a `number -> {title, body, state}` callable for review
    enrichment. `state` is GitHub's `open` or `closed` (grug#1766)."""

    def _fetch_issue_details(number: int) -> dict[str, str]:
        from urllib.parse import quote
        import httpx  # type: ignore

        def _get(token: str) -> dict[str, str]:
            response = httpx.get(
                f"https://api.github.com/repos/{quote(owner, safe='')}/"
                f"{quote(repo, safe='')}/issues/{int(number)}",
                headers={
                    "Authorization": f"token {token}",
                    "Accept": "application/vnd.github+json",
                },
                timeout=10,
            )
            response.raise_for_status()
            issue = response.json() or {}
            return {
                "title": issue.get("title") or "",
                "body": issue.get("body") or "",
                "state": issue.get("state") or "",
            }

        from github_app_auth import with_install_token_retry  # type: ignore
        return with_install_token_retry(installation_id, _get)

    return _fetch_issue_details


def _instant(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def merged_siblings(
    token: str, owner: str, repo: str, number: int, *, pr_number: int = 0,
) -> tuple[SiblingPr, ...]:
    """The merged pull requests of this repository that link issue `number`,
    other than `pr_number`, whose body is unedited since the merge (grug#1530).
    A cross-reference alone is a mention, so that body must link the issue the
    way a review reads a link. One GitHub read per timeline page, one more for
    the bodies, and no model call. Raises on a failed read."""
    from urllib.parse import quote
    import httpx  # type: ignore

    from personas.code_reviewer.linked_issue import linked_issue_numbers

    full_name = f"{owner}/{repo}".casefold()
    url = (
        f"https://api.github.com/repos/{quote(owner, safe='')}/"
        f"{quote(repo, safe='')}/issues/{int(number)}/timeline"
    )
    candidates: set[int] = set()
    for page in range(1, _MAX_TIMELINE_PAGES + 1):
        r = httpx.get(
            url,
            params={"per_page": 100, "page": page},
            headers={
                "Authorization": f"token {token}",
                "Accept": "application/vnd.github+json",
            },
            timeout=10,
        )
        r.raise_for_status()
        events = r.json() or []
        for event in events:
            if event.get("event") != "cross-referenced":
                continue
            source = (event.get("source") or {}).get("issue") or {}
            home = str(source.get("repository_url") or "").casefold()
            if (
                (source.get("pull_request") or {}).get("merged_at")
                and source.get("number") != pr_number
                and home.endswith(f"/repos/{full_name}")
            ):
                candidates.add(int(source["number"]))
        if len(events) < 100:
            break
    numbers = sorted(candidates)[-_MAX_SIBLINGS:]
    if not numbers:
        return ()
    return tuple(
        pr for pr in _unedited_merged_prs(token, owner, repo, numbers)
        if int(number) in linked_issue_numbers(pr.body, owner=owner, repo=repo, limit=None)
    )


def _unedited_merged_prs(
    token: str, owner: str, repo: str, numbers: list[int],
) -> tuple[SiblingPr, ...]:
    """The PRs whose body has not been edited since they merged, each with
    that body. Anyone who can edit a merged PR could otherwise write a gate's
    evidence into it, so the merged body is the only one that counts. The body
    comes from the same read as the edit time, and a title is never evidence
    because `lastEditedAt` does not cover it. One GraphQL read."""
    import httpx  # type: ignore

    fields = "".join(
        f"pr{int(n)}: pullRequest(number: {int(n)}) {{ "
        "number mergedAt lastEditedAt body mergeCommit { oid } } "
        for n in numbers
    )
    r = httpx.post(
        "https://api.github.com/graphql",
        json={
            "query": (
                "query($owner: String!, $name: String!) "
                f"{{ repository(owner: $owner, name: $name) {{ {fields}}} }}"
            ),
            "variables": {"owner": owner, "name": repo},
        },
        headers={"Authorization": f"bearer {token}"},
        timeout=10,
    )
    r.raise_for_status()
    payload = r.json() or {}
    if payload.get("errors"):
        raise RuntimeError("sibling pull request read returned errors")
    found: list[SiblingPr] = []
    for pr in ((payload.get("data") or {}).get("repository") or {}).values():
        merged, edited = (pr or {}).get("mergedAt"), (pr or {}).get("lastEditedAt")
        if not merged:
            continue
        if edited and _instant(edited) > _instant(merged):
            log.info("sibling_body_edited_after_merge", extra={"pr": pr.get("number")})
            continue
        found.append(SiblingPr(
            int(pr["number"]), pr.get("body") or "",
            str((pr.get("mergeCommit") or {}).get("oid") or ""),
        ))
    return tuple(sorted(found, key=lambda p: p.number))


def build_merged_siblings_fetcher(
    *,
    installation_id: int,
    owner: str,
    repo: str,
    pr_number: int,
    fetch_context: ChiefFetchContext | None = None,
) -> SiblingFetcher:
    """Return an `issue number -> merged sibling PRs` callable. Failures
    raise; a caller then has no sibling evidence, which is the plain check."""
    if fetch_context is not None:
        return fetch_context.fetch_siblings

    def _fetch(number: int) -> tuple[SiblingPr, ...]:
        from github_app_auth import with_install_token_retry  # type: ignore
        return with_install_token_retry(
            installation_id,
            lambda token: merged_siblings(token, owner, repo, number, pr_number=pr_number),
        )

    return _fetch


def _repo_of(issue: dict[str, Any]) -> str:
    """`owner/name` of the repository an issue payload is in, or empty when
    it names none. A native parent can be in another repository than its
    sub-issue, so its number alone does not say which issue it is."""
    found = re.search(
        r"/repos/([\w.-]+/[\w.-]+)\Z", str(issue.get("repository_url") or ""),
    )
    return found[1] if found else ""


def issue_facts(token: str, owner: str, repo: str, number: int) -> IssueFacts:
    """One issue's epic facts, read with a token already in hand (grug#1034,
    #1035). Two reads: the issue, and its native parent, where a 404 means "no
    parent" rather than a failure. Anything else raises; every caller treats
    that as fail-open."""
    issue = _fetch_issue_payload(token, owner, repo, number)
    parent, parent_repo = _fetch_parent_info(token, owner, repo, number)
    return _build_issue_facts(number, issue, parent, parent_repo)


def build_issue_facts_fetcher(
    *,
    installation_id: int,
    owner: str,
    repo: str,
    fetch_context: ChiefFetchContext | None = None,
) -> IssueFactsFetcher:
    """Return a `number -> IssueFacts` callable for the `which epic` check
    (grug#1034), acquiring the install token per call. Failures raise, and
    `check_linked_issue_in_epic` fails OPEN with the check marked `skipped`.
    """
    if fetch_context is not None:
        return fetch_context.fetch_issue_facts

    def _fetch(number: int) -> IssueFacts:
        from github_app_auth import with_install_token_retry  # type: ignore
        return with_install_token_retry(
            installation_id, lambda token: issue_facts(token, owner, repo, number),
        )

    return _fetch
