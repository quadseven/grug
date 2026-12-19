"""Publish autofix commits and attribute repository check results to their stack."""

from __future__ import annotations

import logging
import os
import re
from collections import Counter
from typing import Any
from urllib.parse import quote as _q

import httpx

from autofix import _API, _TIMEOUT, _file_modes
from bot_identity import commit_identity, is_own_login

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.autofix")

_VERIFICATION_START = "<!-- grug-autofix-verification:start -->"
_VERIFICATION_END = "<!-- grug-autofix-verification:end -->"
_STACK_MARKER = "<!-- grug-autofix:v1"


def stacked_pr_apply(install_id: int):
    """Create the stacked branch and PR with the commit-purpose token."""
    def _apply(_review_token_fn, *args):
        from github_app_auth import TokenPurpose, with_install_token_retry  # type: ignore

        def commit_token_fn(fn):
            return with_install_token_retry(
                install_id, fn, purpose=TokenPurpose.COMMIT,
            )

        return _default_create_stacked_pr(commit_token_fn, *args)

    return _apply


def _default_create_stacked_pr(
    token_fn, owner: str, repo: str, pr_number: int, parent_sha: str,
    base_ref: str, branch_ref: str, changes: dict[str, str],
    body: str,
) -> dict[str, Any] | None:
    """Create a new commit branch and a draft PR against the source branch."""
    try:
        existing = _default_find_stacked_pr(token_fn, owner, repo, branch_ref)
        if existing:
            return existing
        return token_fn(lambda token: _do_create_stacked_pr(
            token, owner, repo, pr_number, parent_sha, base_ref, branch_ref,
            changes, body,
        ))
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as e:
        log.warning(
            "autofix_stacked_pr_failed",
            extra={"repo": f"{owner}/{repo}", "pr": pr_number,
                   "kind": type(e).__name__},
        )
        return None


def _do_create_stacked_pr(
    token: str, owner: str, repo: str, pr_number: int, parent_sha: str,
    base_ref: str, branch_ref: str, changes: dict[str, str], body: str,
) -> dict[str, Any]:
    """Create a branch at `parent_sha`, then open a draft against `base_ref`."""
    base_url = f"{_API}/repos/{_q(owner, safe='')}/{_q(repo, safe='')}"
    commit_sha = _create_stacked_commit(
        token, base_url, parent_sha, changes, pr_number, branch_ref,
    )
    try:
        response = _github_request(
            token, "POST", f"{base_url}/pulls", json={
                "title": f"Address review findings from PR #{pr_number}",
                "head": branch_ref,
                "base": base_ref,
                "body": body,
                "draft": True,
            },
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not payload.get("number"):
            raise ValueError("GitHub returned a malformed stacked pull request")
        return {
            "number": int(payload["number"]),
            "html_url": str(payload.get("html_url") or ""),
            "head_sha": commit_sha,
        }
    except httpx.HTTPStatusError as exc:
        # Only a definite rejection proves no pull request was created.
        if exc.response.status_code in (401, 403, 404, 422):
            _delete_stacked_ref(token, base_url, branch_ref)
        raise


def _create_stacked_commit(
    token: str, base_url: str, parent_sha: str, changes: dict[str, str],
    pr_number: int, branch_ref: str,
) -> str:
    """Write changed blobs and one commit, then create its new branch ref."""
    import base64

    parent = _github_request(token, "GET", f"{base_url}/git/commits/{parent_sha}")
    parent.raise_for_status()
    tree_sha = parent.json()["tree"]["sha"]
    modes = _file_modes(token, base_url, tree_sha, changes, _github_request)
    if any(modes.get(path) not in {"100644", "100755"} for path in changes):
        raise ValueError("Autofix may modify only existing regular files")
    blob_shas = {}
    for path, content in changes.items():
        blob = _github_request(
            token, "POST", f"{base_url}/git/blobs", json={
                "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
                "encoding": "base64",
            },
        )
        blob.raise_for_status()
        blob_shas[path] = blob.json()["sha"]
    entries = [
        {"path": path, "mode": modes[path],
         "type": "blob", "sha": sha}
        for path, sha in blob_shas.items()
    ]
    tree = _github_request(
        token, "POST", f"{base_url}/git/trees",
        json={"base_tree": tree_sha, "tree": entries},
    )
    tree.raise_for_status()
    commit = _github_request(
        token, "POST", f"{base_url}/git/commits", json={
            "message": f"Address review findings from PR #{pr_number}",
            "tree": tree.json()["sha"],
            "parents": [parent_sha],
            "author": commit_identity(),
            "committer": commit_identity(),
        },
    )
    commit.raise_for_status()
    commit_sha = commit.json()["sha"]
    ref = _github_request(
        token, "POST", f"{base_url}/git/refs", json={
            "ref": f"refs/heads/{branch_ref}", "sha": commit_sha,
        },
    )
    ref.raise_for_status()
    return str(commit_sha)


def _github_request(token: str, method: str, url: str, json: Any = None):
    """One bounded GitHub REST request with the standard API headers."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if method == "GET":
        return httpx.get(url, headers=headers, timeout=_TIMEOUT)
    if method == "DELETE":
        return httpx.delete(url, headers=headers, timeout=_TIMEOUT)
    if method == "PATCH":
        return httpx.patch(url, headers=headers, json=json, timeout=_TIMEOUT)
    return httpx.post(url, headers=headers, json=json, timeout=_TIMEOUT)


def _delete_stacked_ref(token: str, base_url: str, branch_ref: str) -> None:
    """Remove an orphan branch if GitHub refuses the pull request creation."""
    from urllib.parse import quote

    try:
        response = _github_request(
            token, "DELETE",
            f"{base_url}/git/refs/heads/{quote(branch_ref, safe='/')}",
        )
        if response.status_code not in (204, 404):
            response.raise_for_status()
    except Exception as e:  # noqa: BLE001 - cleanup error is separately logged
        log.warning("autofix_stacked_branch_cleanup_failed", extra={"kind": type(e).__name__})


def _valid_stack_branch(head_branch: str, head_sha: str) -> bool:
    """Accept only the branch and commit shape created by this feature."""
    return bool(
        re.fullmatch(r"grug/autofix/pr-[1-9][0-9]*-[0-9a-f]{8}-[0-9]+", head_branch)
        and re.fullmatch(r"[0-9a-f]{40}", head_sha)
    )


def _check_run_page(token_fn, url: str) -> list[dict[str, Any]]:
    """Fetch one page of check runs. The URL is a parameter, so no closure captures a loop variable."""
    def _fetch(token: str) -> list[dict[str, Any]]:
        response = _github_request(token, "GET", url)
        response.raise_for_status()
        rows = response.json().get("check_runs")
        if not isinstance(rows, list):
            raise ValueError("GitHub returned malformed check runs")
        return [row for row in rows if isinstance(row, dict)]

    return token_fn(_fetch)


def _default_check_runs(token_fn, owner: str, repo: str, head_sha: str) -> list[dict[str, Any]]:
    """Read all check runs for a commit, refusing an incomplete page scan."""
    from urllib.parse import quote

    collected: list[dict[str, Any]] = []
    for page in range(1, 11):
        url = (
            f"{_API}/repos/{_q(owner, safe='')}/{_q(repo, safe='')}"
            f"/commits/{quote(head_sha, safe='')}"
            f"/check-runs?filter=latest&per_page=100&page={page}"
        )

        batch = _check_run_page(token_fn, url)
        collected.extend(batch)
        if len(batch) < 100:
            return collected
    raise RuntimeError("check run listing exceeded the verification page limit")


def _default_find_stacked_pr(
    token_fn, owner: str, repo: str, head_branch: str,
) -> dict[str, Any] | None:
    """Find the open PR carrying our marker for this generated branch."""
    from urllib.parse import quote

    head = quote(f"{owner}:{head_branch}", safe="")
    url = (
        f"{_API}/repos/{_q(owner, safe='')}/{_q(repo, safe='')}"
        f"/pulls?state=open&head={head}&per_page=100"
    )

    def _fetch(token: str) -> dict[str, Any] | None:
        response = _github_request(token, "GET", url)
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list):
            raise ValueError("GitHub returned malformed pull requests")
        return next(
            (row for row in rows if isinstance(row, dict)
             and is_own_login((row.get("user") or {}).get("login"))
             and _STACK_MARKER in str(row.get("body") or "")),
            None,
        )

    return token_fn(_fetch)


def _default_update_pr_body(
    token_fn, owner: str, repo: str, pr_number: int, body: str,
) -> None:
    """Write the completed verification result into the stacked PR body."""
    url = (
        f"{_API}/repos/{_q(owner, safe='')}/{_q(repo, safe='')}"
        f"/pulls/{int(pr_number)}"
    )

    def _update(token: str) -> None:
        response = _github_request(token, "PATCH", url, json={"body": body})
        response.raise_for_status()

    token_fn(_update)


def _verification_section(
    check_runs: list[dict[str, Any]], *, head_sha: str,
    owner: str, repo: str, pr_number: int,
) -> tuple[str, str]:
    """Summarize the repository checks observed for the exact stacked head."""
    actions_runs = [
        run for run in check_runs
        if (run.get("app") or {}).get("slug") == "github-actions"
        and run.get("head_sha") == head_sha
    ]
    pending = sum(run.get("status") != "completed" for run in actions_runs)
    conclusions = Counter(
        run.get("conclusion") for run in actions_runs if run.get("status") == "completed"
    )
    passed = conclusions.pop("success", 0)
    skipped = conclusions.pop("skipped", 0) + conclusions.pop("neutral", 0)
    failed = sum(conclusions.values())
    result = "pending"
    if failed:
        result = "FAILED"
    elif passed and not pending:
        result = "PASSED"
    url = f"https://github.com/{_q(owner, safe='/')}/{_q(repo, safe='')}/pull/{int(pr_number)}/checks"
    text = "\n".join([
        f"Verification result: {result}",
        (
            f"Observed {len(actions_runs)} GitHub Actions checks: {passed} passed, "
            f"{failed} failed, {pending} pending, {skipped} skipped or neutral."
        ),
        f"Checks: [View repository checks]({url}) for `{head_sha[:12]}`.",
    ])
    return text, result


def _replace_verification_section(body: str, section: str) -> str | None:
    """Replace only the generated verification region in the PR body."""
    start = body.find(_VERIFICATION_START)
    end = body.find(_VERIFICATION_END)
    if start < 0 or end < start:
        return None
    after_start = start + len(_VERIFICATION_START)
    return body[:after_start] + "\n" + section + "\n" + body[end:]


def update_autofix_verification(
    *, owner: str, repo: str, head_branch: str, head_sha: str, token_fn,
    list_check_runs=None, find_stacked_pr=None, update_pr_body=None,
) -> dict[str, Any]:
    """Record GitHub Actions results after the stacked PR checks complete."""
    if not _valid_stack_branch(head_branch, head_sha):
        return {"status": "no_op", "reason": "not an autofix branch"}
    list_check_runs = list_check_runs or _default_check_runs
    find_stacked_pr = find_stacked_pr or _default_find_stacked_pr
    update_pr_body = update_pr_body or _default_update_pr_body
    try:
        stacked_pr = find_stacked_pr(token_fn, owner, repo, head_branch)
        if not stacked_pr:
            return {"status": "no_op", "reason": "stacked PR not found"}
        if (stacked_pr.get("head") or {}).get("sha") != head_sha:
            return {"status": "no_op", "reason": "check suite is for a different head"}
        runs = list_check_runs(token_fn, owner, repo, head_sha)
        number = int(stacked_pr.get("number") or 0)
        body = str(stacked_pr.get("body") or "")
        section, result = _verification_section(
            runs, head_sha=head_sha, owner=owner, repo=repo, pr_number=number,
        )
        updated = _replace_verification_section(body, section)
        if updated is None:
            return {"status": "skip", "reason": "verification marker not found"}
        if updated != body:
            update_pr_body(token_fn, owner, repo, number, updated)
        return {"status": "pending" if result == "pending" else "recorded",
                "result": result, "pr_number": number}
    except Exception as exc:  # noqa: BLE001 - expose failure for webhook replay
        log.warning(
            "autofix_verification_record_failed",
            extra={"repo": f"{owner}/{repo}", "kind": type(exc).__name__},
        )
        return {"status": "skip", "reason": "verification_update_failed"}
