"""Never let an Elder approval stand over a red required check (grug#2075).

THE PROBLEM. A merge gate trusts Elder's APPROVED review. Elder used to
approve on the strength of its own reading alone, so a head whose required
test check was red (or went red a few minutes after the review, because
Elder finished before CI did) still carried an approval: on a pull request
in this repo (#2071) Elder approved a head at 19:53 and its required
`grug python tests` check failed at 19:57.

THE RULE. Two halves, one test of "red":

- Before an approval is posted, the head's check runs are read fresh. A
  required check that completed `failure` or `timed_out` turns the approval
  into a COMMENT that names the check.
- When a required check completes red after the approval landed
  (`check_run.completed`), Elder's approvals on that exact head are
  dismissed with a message naming the check.

"Required" is the base branch's active rules (`required_status_checks`).
Grug's own checks are never counted: Elder's verdict does not judge itself.
When the rules cannot be read, every red non-Grug check counts (fail
closed): a stray red report-only check costs one `/grug improve`, while a
missed red test check costs a merge of broken code.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from urllib.parse import quote

import httpx
from github_rulesets_client import GRUG_RULESET_PREFIXES

_GH_API = "https://api.github.com"
RED_CONCLUSIONS = frozenset({"failure", "timed_out"})
_RULES_PER_PAGE = 100
_MAX_RULE_PAGES = 10
_MAX_NAMED = 5
_MAX_NAME_CHARS = 80


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def is_grug_check(name: str) -> bool:
    """A check Grug itself posts (`Grug - Elder`, `Grug - Chief`, ...)."""
    return any(str(name or "").startswith(p) for p in GRUG_RULESET_PREFIXES)


def is_red(run: dict[str, Any]) -> bool:
    """A completed check run whose conclusion is a failure."""
    return (
        str(run.get("status") or "").lower() == "completed"
        and str(run.get("conclusion") or "").lower() in RED_CONCLUSIONS
    )


def _app_id(run: dict[str, Any]) -> str:
    app = run.get("app")
    return str(app.get("id") or "") if isinstance(app, dict) else ""


def latest_runs(runs: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The newest run of each check name per App, in first-seen order.

    `filter=latest` keeps one run per name within a check suite only. A
    closed and reopened pull request gets new suites on the same head, so
    the listing still holds the old suite's red run beside the new green
    one. The newest start wins; the higher id breaks a tie, and a run that
    has not started yet is newer than any that has."""
    newest: dict[tuple[str, str], dict[str, Any]] = {}
    order: list[tuple[str, str]] = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        key = (str(run.get("name") or ""), _app_id(run))
        rank = (str(run.get("started_at") or "\uffff"), int(run.get("id") or 0))
        held = newest.get(key)
        if held is None:
            order.append(key)
        elif (str(held.get("started_at") or "\uffff"), int(held.get("id") or 0)) >= rank:
            continue
        newest[key] = run
    return [newest[key] for key in order]


def red_required_checks(
    runs: Iterable[dict[str, Any]], required: frozenset[str] | None,
) -> tuple[str, ...]:
    """Names of the red required checks in `runs`, in order, deduped.

    Only the newest run of each check counts (`latest_runs`): a red run a
    later run of the same check superseded is history, not the head's state.
    `required=None` means the rules could not be read: every red check that
    is not Grug's counts (fail closed). An empty set means the branch
    requires no check, so nothing counts."""
    names: list[str] = []
    for run in latest_runs(runs):
        if not isinstance(run, dict) or not is_red(run):
            continue
        name = str(run.get("name") or "")
        if not name or is_grug_check(name):
            continue
        if required is not None and name not in required:
            continue
        if name not in names:
            names.append(name)
    return tuple(names)


def required_check_names(
    token: str, owner: str, repo: str, branch: str,
) -> frozenset[str]:
    """The status-check contexts the base branch's active rules require.

    The endpoint is paginated, so every page is read until a short one; a
    listing that still runs past the page cap raises (the caller fails
    closed) rather than return a partial set. Raises on any HTTP or shape
    error; callers decide how to fail."""
    rules: list[Any] = []
    for page in range(1, _MAX_RULE_PAGES + 1):
        resp = httpx.get(
            f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
            f"/rules/branches/{quote(branch, safe='')}",
            params={"per_page": _RULES_PER_PAGE, "page": page},
            headers=_headers(token),
            timeout=10,
        )
        resp.raise_for_status()
        batch = resp.json()
        if not isinstance(batch, list):
            raise TypeError("branch rules response is not a list")
        rules.extend(batch)
        if len(batch) < _RULES_PER_PAGE:
            break
    else:
        raise ValueError("branch rules run past the page cap")
    names: set[str] = set()
    for rule in rules:
        if not isinstance(rule, dict) or rule.get("type") != "required_status_checks":
            continue
        params = rule.get("parameters") or {}
        for check in params.get("required_status_checks") or ():
            context = (check or {}).get("context") if isinstance(check, dict) else None
            if context:
                names.add(str(context))
    return frozenset(names)


def pull_base_branch(token: str, owner: str, repo: str, pull_number: int) -> str:
    """The pull request's base branch name ("" when the response has none).

    Raises on any HTTP error; callers decide how to fail."""
    resp = httpx.get(
        f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
        f"/pulls/{int(pull_number)}",
        headers=_headers(token),
        timeout=10,
    )
    resp.raise_for_status()
    body = resp.json()
    if not isinstance(body, dict):
        return ""
    return str((body.get("base") or {}).get("ref") or "")


def _named(names: tuple[str, ...]) -> str:
    shown = [f"`{n[:_MAX_NAME_CHARS].replace('`', '')}`" for n in names[:_MAX_NAMED]]
    more = f" and {len(names) - _MAX_NAMED} more" if len(names) > _MAX_NAMED else ""
    return ", ".join(shown) + more


def red_ci_note(names: tuple[str, ...]) -> str:
    """The sentence an approval-turned-COMMENT carries, or ""."""
    if not names:
        return ""
    return (
        f"Elder does not approve this head: required check(s) {_named(names)} "
        "failed on it. Push a fix, or comment `/grug improve` once the check "
        "passes, for a fresh verdict."
    )


def withdrawal_message(check_name: str, head_sha: str) -> str:
    """The dismissal message for an approval a later red check overturns."""
    return (
        f"Withdrawn: required check {_named((check_name,))} failed on "
        f"{head_sha[:7]} after Elder approved it. Push a fix, or comment "
        "`/grug improve` once the check passes."
    )
