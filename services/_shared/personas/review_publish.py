"""Shared review-publish seam for the check-run + inline-review personas.

Elder (code_reviewer), Guard and Smasher all publish the same two surfaces
(a check run and an inline review) and all fetch the PR diff the same way.
This module is the one owner of that shared machinery, so no persona imports
an underscore-private name from another persona's module:

  * the GitHub reads every review needs (`fetch_pr_diff`, `fetch_file_contents`,
    `prior_finding_keys`);
  * the degradation vocabulary (`is_real_degradation` and friends);
  * `PublishOutcome`, the SINGLE derivation of "did it degrade / did a publish
    surface fail" - the check conclusion, the review event, the persona result
    string and the Activity-feed degraded reason all read off one value, so
    the check run, the log and the feed cannot tell different stories ("no
    lies", ADR-0003).
  * the neutral-reason helpers (`neutral_reason` and friends): a check that
    concludes `neutral` names its cause in its title and summary, so a
    clean-looking pass cannot hide behind a neutral conclusion (#1753).

Rendering of the Elder-voiced review body lives in `code_reviewer.markings` (#1591).
"""
from __future__ import annotations

import logging
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Literal
from urllib.parse import quote

import httpx

from github_app_auth import with_install_token_retry
from github_checks_client import CheckConclusion
from github_reviews_client import ReviewEvent
from personas.code_reviewer.dedup import prior_keys_from_comments
from personas.code_reviewer.persona import CodeReviewEvaluation

__all__ = [
    "BENIGN_DEGRADATIONS",
    "DIFF_FETCH_TIMEOUT",
    "LOW_CONFIDENCE",
    "MAX_CONTEXT_FILES",
    "PARTIAL_COVERAGE",
    "PUBLISHABLE_DEGRADATIONS",
    "PersonaResultStr",
    "PublishOutcome",
    "ReviewMode",
    "append_neutral_reason",
    "fetch_file_contents",
    "fetch_pr_diff",
    "fetch_pr_diff_from_files",
    "fetch_pr_diff_with_scope",
    "is_blackout",
    "is_diff_too_large",
    "is_low_confidence",
    "is_partial_coverage",
    "is_real_degradation",
    "neutral_check_title",
    "neutral_reason",
    "plan_publish",
    "prior_finding_keys",
    "verdict_event",
]

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.persona.code_reviewer")

# 10s (was 30s) - a GitHub diff fetch is fast; the over-generous 30s let a
# hung fetch alone eat most of the webhook Lambda budget (#252). Well under
# the 60s budget. NOTE: the FULL synchronous path (diff + review LLM + publish
# + dedup + capture + judge, xretries x2 backends) is NOT bounded by 60s - a
# hung backend can blow it; the real fix is async offload (#272).
DIFF_FETCH_TIMEOUT = 10
# The dedup comments-fetch is on the SYNCHRONOUS webhook path (now a 60s
# Lambda budget, #252) and is best-effort: it must not be able to exhaust the
# budget before its own try/except degrades to post-everything. So it
# gets a tight per-request timeout + a low page cap - distinct from the
# 10s diff fetch. 3 pages x 100 = 300 comments covers virtually every
# PR; beyond that, dedup degrades to partial (a few duplicate comments -
# the safe direction) rather than risking a hard handler timeout.
_COMMENT_FETCH_TIMEOUT = 4
_MAX_COMMENT_PAGES = 3
_MAX_PR_FILES_PAGES = 5

# Literal (not bool) so a future "degraded"/"experimental" mode can't
# silently invert `if not blocking` call sites.
ReviewMode = Literal["advisory", "blocking"]

# Closed set so a new return site can't introduce an undocumented value.
# `review_rejected` (#770): the check-run landed but GitHub returned a
# deterministic 4xx on the inline review. A completed pass minus its
# advisory surface - the durable lane treats it as terminal, never redrives.
PersonaResultStr = Literal[
    "pass", "fail", "skipped", "publish_failed", "review_rejected",
    "unhandled_error",
]

# Degradations that are NOT a failure to review. `no_diff` means there was
# nothing to look at (an empty commit, a docs-only push already covered) - the
# rest of dispatch already treats it as equivalent to clean at the two publish
# gates, and treating it as an alarm here contradicted that.
#
# Observed live on #801: an empty re-trigger commit produced "Grug eyes cloudy
# this pass - read for self", which reads as "the reviewer broke" for a PR
# where simply nothing had changed.
BENIGN_DEGRADATIONS = frozenset({"no_diff"})


# Elder reviewed most of the diff but not all of it. Distinct from a real
# degradation, where it saw nothing: the findings it DID publish are valid,
# diff-anchored evidence, so the surfaces must not tell the author to
# disregard the pass.
PARTIAL_COVERAGE = "partial_review"


# grug#1097: the only answer for some of the diff was a short empty one that
# no other model confirmed, kept because every later model failed. It is a
# clean result, not a trusted one: findings from the rest still publish, the
# check stays advisory, and the surfaces say low confidence rather than
# "could not see".
LOW_CONFIDENCE = "low_confidence_review"

# Degradations whose findings are real, diff-anchored evidence and publish.
PUBLISHABLE_DEGRADATIONS = frozenset({PARTIAL_COVERAGE, LOW_CONFIDENCE})


def is_real_degradation(reason: str | None) -> bool:
    return bool(reason) and reason not in BENIGN_DEGRADATIONS


def is_partial_coverage(reason: str | None) -> bool:
    """Elder saw most of the diff, not none of it."""
    return reason == PARTIAL_COVERAGE


def is_low_confidence(reason: str | None) -> bool:
    """Elder has an answer, but a short empty one nobody confirmed."""
    return reason == LOW_CONFIDENCE


def is_blackout(reason: str | None) -> bool:
    """Elder produced nothing usable this pass - the 'could not see' case.

    Split out from `is_real_degradation` so partial coverage stops borrowing
    the blackout vocabulary. Both are still 'news' for `worth_an_email`; they
    are simply not the same news."""
    return is_real_degradation(reason) and reason not in PUBLISHABLE_DEGRADATIONS

def fetch_pr_diff(
    install_token: str,
    owner: str,
    repo: str,
    pull_number: int,
    *,
    base_sha: str = "",
    head_sha: str = "",
) -> str:
    """GET an immutable base/head diff, falling back when compare is unavailable."""
    diff, _, _ = fetch_pr_diff_with_scope(
        install_token, owner, repo, pull_number,
        base_sha=base_sha, head_sha=head_sha,
    )
    return diff


CompareAncestryStatus = Literal["clean", "unavailable", "rejected"]


def is_diff_too_large(error: Exception) -> bool:
    """Is this GitHub's "the diff is past the API size limit" answer?

    #1047: GitHub answers the diff media type with a 406 whose JSON body
    carries `errors[].code == "too_large"` (field `diff`). Both are required.
    A 406 alone could be media-type negotiation or a proxy, and treating that
    as terminal would tell the author to split a PR that is not too big.
    Reads only the machine-readable error code, never GitHub's prose."""
    try:
        response = getattr(error, "response", None)
    except RuntimeError:
        return False
    if getattr(response, "status_code", None) != 406:
        return False
    try:
        body = response.json()  # type: ignore[union-attr]
    except ValueError:  # unreadable or non-JSON body: not the size limit
        return False
    errors = body.get("errors") if isinstance(body, dict) else None
    if not isinstance(errors, list):
        return False
    return any(
        isinstance(item, dict) and item.get("code") == "too_large"
        for item in errors
    )


def _compare_ancestry_status(
    install_token: str, owner: str, repo: str, base_sha: str, head_sha: str,
) -> CompareAncestryStatus:
    """Classify `base_sha...head_sha` ancestry via GitHub's JSON compare API.

    Returns:
      - `"clean"`: `status == "ahead"`, `behind_by == 0`, full commit list
        present, and no merge commits in range (grug#845, grug#1092).
      - `"unavailable"`: GitHub returned 404 or 422 (GC'd / fork / uncomparable).
      - `"rejected"`: diverged, behind, merge commit present, truncated commit
        list, or malformed JSON body.

    Other HTTP >= 400 responses (403, 406, 429, 5xx) raise via
    `resp.raise_for_status()` so callers retry instead of misclassifying
    transient/rate-limit errors as rejected baselines."""
    resp = httpx.get(
        f"https://api.github.com/repos/{quote(owner, safe='')}/"
        f"{quote(repo, safe='')}/compare/{quote(base_sha, safe='')}..."
        f"{quote(head_sha, safe='')}",
        headers={
            "Authorization": f"Bearer {install_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=DIFF_FETCH_TIMEOUT,
    )
    if resp.status_code in {404, 422}:
        return "unavailable"
    if resp.status_code >= 400:
        resp.raise_for_status()
    try:
        body = resp.json()
    except ValueError:
        return "rejected"
    if not isinstance(body, dict):
        return "rejected"
    if not (body.get("status") == "ahead" and body.get("behind_by", 0) == 0):
        return "rejected"
    commits = body.get("commits")
    ahead_by = body.get("ahead_by", 0)
    if (
        not isinstance(commits, list)
        or not isinstance(ahead_by, int)
        or isinstance(ahead_by, bool)
        or len(commits) < ahead_by
    ):
        return "rejected"
    for commit in commits:
        parents = commit.get("parents") if isinstance(commit, dict) else None
        if not isinstance(parents, list) or len(parents) > 1:
            return "rejected"
    return "clean"


def _compare_is_clean_ancestor(
    install_token: str, owner: str, repo: str, base_sha: str, head_sha: str,
) -> bool:
    """Thin boolean wrapper over `_compare_ancestry_status` that fails closed
    on transport/HTTP errors."""
    try:
        return (
            _compare_ancestry_status(install_token, owner, repo, base_sha, head_sha)
            == "clean"
        )
    except httpx.HTTPError:
        return False


def fetch_pr_diff_with_scope(
    install_token: str,
    owner: str,
    repo: str,
    pull_number: int,
    *,
    base_sha: str = "",
    head_sha: str = "",
) -> tuple[str, bool, bool]:
    """Return (diff, used_compare, baseline_rejected).

    `used_compare` is whether an immutable compare supplied the diff.
    `baseline_rejected` (#845) is True only when a baseline WAS supplied
    but turned out not to be an ancestor of head (diverged/rewritten
    history) - distinct from merely unavailable (404/422), so the caller
    can report the rewrite instead of silently swallowing it."""
    repo_url = (
        f"https://api.github.com/repos/{quote(owner, safe='')}/"
        f"{quote(repo, safe='')}"
    )
    headers = {
        "Authorization": f"Bearer {install_token}",
        "Accept": "application/vnd.github.diff",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    baseline_rejected = False
    if base_sha and head_sha:
        # Preflight ancestry via JSON before downloading the full compare diff
        # so diverged, behind, merge-containing, or unavailable ranges never
        # waste bandwidth or double-download large diffs.
        status = _compare_ancestry_status(
            install_token, owner, repo, base_sha, head_sha,
        )
        if status == "clean":
            compare_url = (
                f"{repo_url}/compare/{quote(base_sha, safe='')}..."
                f"{quote(head_sha, safe='')}"
            )
            resp = httpx.get(compare_url, headers=headers, timeout=DIFF_FETCH_TIMEOUT)
            if resp.status_code not in {404, 422}:
                resp.raise_for_status()
                return resp.text, True, False
            # Handle the race where the branch was force-pushed between the
            # JSON ancestry check and the diff GET.
            log.info(
                "immutable_compare_unavailable_falling_back",
                extra={
                    "owner": owner,
                    "repo": repo,
                    "pull_number": pull_number,
                    "status_code": resp.status_code,
                },
            )
        elif status == "unavailable":
            log.info(
                "immutable_compare_unavailable_falling_back",
                extra={"owner": owner, "repo": repo, "pull_number": pull_number},
            )
        else:
            log.info(
                "immutable_compare_diverged_falling_back",
                extra={"owner": owner, "repo": repo, "pull_number": pull_number},
            )
            baseline_rejected = True

    resp = httpx.get(
        f"{repo_url}/pulls/{pull_number}",
        headers=headers,
        timeout=DIFF_FETCH_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.text, False, baseline_rejected


def _synthesize_file_diff(entry: dict) -> str | None:
    """Build a `diff --git` block compatible with `parse_diff` from one
    `/pulls/{pull_number}/files` item, or None when `patch` is absent."""
    filename = str(entry.get("filename") or "")
    patch = entry.get("patch")
    if not filename or not isinstance(patch, str) or not patch.strip():
        return None
    status = str(entry.get("status") or "")
    body = patch.rstrip("\n")
    if status == "added":
        return (
            f"diff --git a/{filename} b/{filename}\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            f"+++ b/{filename}\n"
            f"{body}"
        )
    if status == "removed":
        return (
            f"diff --git a/{filename} b/{filename}\n"
            "deleted file mode 100644\n"
            f"--- a/{filename}\n"
            "+++ /dev/null\n"
            f"{body}"
        )
    if status == "renamed":
        previous = str(entry.get("previous_filename") or filename)
        return (
            f"diff --git a/{previous} b/{filename}\n"
            f"rename from {previous}\n"
            f"rename to {filename}\n"
            f"--- a/{previous}\n"
            f"+++ b/{filename}\n"
            f"{body}"
        )
    return (
        f"diff --git a/{filename} b/{filename}\n"
        f"--- a/{filename}\n"
        f"+++ b/{filename}\n"
        f"{body}"
    )


def fetch_pr_diff_from_files(
    install_token: str,
    owner: str,
    repo: str,
    pull_number: int,
) -> tuple[str, tuple[str, ...], bool]:
    """Paginate `/pulls/{pull_number}/files` (up to 5 pages of 100) and
    synthesize a unified diff compatible with `parse_diff`.

    Returns `(diff_text, omitted_paths, truncated)` where `omitted_paths`
    lists files whose GitHub `/files` entry omitted `patch` (binary or
    individually oversized files) and `truncated` is True when page 5 was
    full (500 files)."""
    url = (
        f"https://api.github.com/repos/{quote(owner, safe='')}/"
        f"{quote(repo, safe='')}/pulls/{pull_number}/files"
    )
    headers = {
        "Authorization": f"Bearer {install_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    blocks: list[str] = []
    omitted_paths: list[str] = []
    truncated = False
    for page in range(1, _MAX_PR_FILES_PAGES + 1):
        resp = httpx.get(
            url,
            params={"per_page": 100, "page": page},
            headers=headers,
            timeout=DIFF_FETCH_TIMEOUT,
        )
        resp.raise_for_status()
        batch = resp.json()
        if not isinstance(batch, list):
            raise ValueError("unexpected /files response payload")
        for entry in batch:
            if not isinstance(entry, dict):
                continue
            filename = str(entry.get("filename") or "")
            if not filename:
                continue
            block = _synthesize_file_diff(entry)
            if block is None:
                omitted_paths.append(filename)
            else:
                blocks.append(block)
        if len(batch) < 100:
            break
        if page == _MAX_PR_FILES_PAGES:
            truncated = True
    diff_text = "\n".join(blocks) + "\n" if blocks else ""
    return diff_text, tuple(omitted_paths), truncated


# Full-file context (#336). Cap the number of changed files we fetch full
# content for, so a sweeping PR can't fan out into dozens of API calls or blow
# the LLM context budget. Files beyond the cap (and any that error) degrade to
# diff-only - correctness is unchanged, only the extra context is skipped.
MAX_CONTEXT_FILES = 20
_MAX_CONTEXT_FILES = MAX_CONTEXT_FILES
_FETCH_MAX_WORKERS = 8


class ContextFilesTruncated(RuntimeError):
    """More paths than `fetch_file_contents` reads, for a caller that reads
    an absent file as a fact."""


def _fetch_one_file(
    install_token: str,
    owner: str,
    repo: str,
    path: str,
    ref: str,
    *,
    only_404_skips: bool = False,
) -> tuple[str, str | None]:
    """Fetch one file's raw contents at `ref`, returning `(path, text | None)`."""
    try:
        # quote the path SEGMENT (safe="/" keeps the dir separators): a
        # filename with a space, `#`, `?`, or unicode would otherwise
        # truncate/reshape the URL -> silent 404 -> diff-only degrade that
        # masks the encoding bug as a "fetch skip".
        resp = httpx.get(
            f"https://api.github.com/repos/{owner}/{repo}/contents/{quote(path, safe='/')}",
            params={"ref": ref},
            headers={
                "Authorization": f"Bearer {install_token}",
                # `.raw` returns the file body directly (no base64 JSON).
                "Accept": "application/vnd.github.raw",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=DIFF_FETCH_TIMEOUT,
        )
        resp.raise_for_status()
        return path, resp.text
    except (httpx.HTTPStatusError, httpx.RequestError) as e:
        if only_404_skips and not (
            isinstance(e, httpx.HTTPStatusError)
            and e.response.status_code == httpx.codes.NOT_FOUND
        ):
            raise
        # Deleted-in-PR / binary / rename-old-path / transient - diff-only
        # is the correct, safe degrade. Log so a systemic fetch outage is
        # visible (not silently reverting every review to hunk-blind).
        log.info(
            "code_review_file_fetch_skipped",
            extra={"path": path, "ref": ref, "error": str(e)},
        )
        return path, None


_GRAPHQL_URL = "https://api.github.com/graphql"
# Files per GraphQL query. The context cap (20) fits in one; an uncapped
# read is split so one query stays far below GraphQL's node and size limits.
_GRAPHQL_BLOBS_PER_QUERY = 50


class GraphQLBlobsError(RuntimeError):
    """GitHub answered the blob query with an `errors` array. `types` holds
    GitHub's error type codes, never the messages, which can echo paths."""

    def __init__(self, types: tuple[str, ...] = ()):
        super().__init__("graphql returned errors: " + ",".join(types))
        self.types = types


def _post_graphql(
    install_token: str,
    query: str,
    variables: dict[str, str],
    *,
    timeout: float | None = None,
) -> dict:
    """POST one GraphQL query and return its `data`. Raises on a transport
    failure, a non-2xx status, or an `errors` array."""
    resp = httpx.post(
        _GRAPHQL_URL,
        json={"query": query, "variables": variables},
        headers={
            "Authorization": f"Bearer {install_token}",
            "Accept": "application/vnd.github+json",
        },
        timeout=DIFF_FETCH_TIMEOUT if timeout is None else timeout,
    )
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("errors"):
        raise GraphQLBlobsError(tuple(
            str(e.get("type") or "") for e in payload["errors"] if isinstance(e, dict)
        ))
    return payload.get("data") or {}


def _blob_query(count: int) -> str:
    """A query reading `count` blobs. Each path arrives as a variable, so no
    repository content is ever spliced into the query text."""
    params = "".join(f", $e{i}: String!" for i in range(count))
    fields = "".join(
        f" f{i}: object(expression: $e{i}) {{ __typename ... on Blob {{ text isBinary isTruncated }} }}"
        for i in range(count)
    )
    return (
        f"query($owner: String!, $name: String!{params}) "
        f"{{ repository(owner: $owner, name: $name) {{{fields} }} }}"
    )


def _read_blobs_graphql(
    install_token: str,
    owner: str,
    repo: str,
    paths: tuple[str, ...],
    ref: str,
    *,
    timeout: float | None = None,
) -> tuple[dict[str, str], set[str]]:
    """Read `paths` at `ref` through GraphQL, which bills its own budget
    rather than the installation's REST core budget (grug#2020).

    Returns `(texts, absent)`. A path in neither GraphQL could not answer in
    full (binary, truncated, not a blob), so the caller reads it over REST.
    Raises when a query fails, so the caller reads every path over REST."""
    texts: dict[str, str] = {}
    absent: set[str] = set()
    for start in range(0, len(paths), _GRAPHQL_BLOBS_PER_QUERY):
        chunk = paths[start:start + _GRAPHQL_BLOBS_PER_QUERY]
        variables = {"owner": owner, "name": repo}
        variables.update({f"e{i}": f"{ref}:{path}" for i, path in enumerate(chunk)})
        query = _blob_query(len(chunk))
        if timeout is None:
            data = _post_graphql(install_token, query, variables)
        else:
            data = _post_graphql(install_token, query, variables, timeout=timeout)
        repository = data.get("repository")
        if not isinstance(repository, dict):
            raise GraphQLBlobsError(("NO_REPOSITORY",))
        for i, path in enumerate(chunk):
            obj = repository.get(f"f{i}")
            if obj is None:
                absent.add(path)
                continue
            text = obj.get("text") if isinstance(obj, dict) else None
            if (
                obj.get("__typename") == "Blob"
                and isinstance(text, str)
                and not obj.get("isBinary")
                and not obj.get("isTruncated")
            ):
                texts[path] = text
    return texts, absent


def fetch_file_contents(
    install_token: str,
    owner: str,
    repo: str,
    paths: tuple[str, ...],
    ref: str,
    *,
    only_404_skips: bool = False,
    limit_to_context: bool = True,
) -> dict[str, str]:
    """Fetch the full content of each changed file at `ref` (head SHA) so the
    Elder + judge can see mitigations outside the diff hunk (#336 - the #1149
    false-positive class). Best-effort: a per-file fetch failure (deleted file,
    binary, 404, timeout) is skipped, not raised - the review still runs
    diff-only for that file. Returns path -> content for the files that fetched.

    `limit_to_context=False` reads all requested paths for post-review filters.
    `only_404_skips` is for a caller that reads an absent file as a fact: only
    a file GitHub says is not there is skipped, and any other failure raises,
    as does a path list truncated by the context cap (`ContextFilesTruncated`).
    """
    target_paths = paths[:MAX_CONTEXT_FILES] if limit_to_context else paths
    if only_404_skips and len(target_paths) < len(paths):
        raise ContextFilesTruncated(f"{len(paths)} paths over {MAX_CONTEXT_FILES}")
    if not target_paths:
        return {}
    try:
        texts, absent = _read_blobs_graphql(install_token, owner, repo, target_paths, ref)
    except (httpx.HTTPError, GraphQLBlobsError, ValueError) as e:
        # GraphQL is an optimization: any failure reads every file over REST,
        # exactly as before grug#2020.
        log.info(
            "code_review_file_graphql_degraded",
            extra={"ref": ref, "files": len(target_paths), "error": str(e)[:200]},
        )
        texts, absent = {}, set()
    for path in absent:
        log.info(
            "code_review_file_fetch_skipped",
            extra={"path": path, "ref": ref, "error": "absent at ref (graphql)"},
        )
    rest_paths = [p for p in target_paths if p not in texts and p not in absent]
    if not rest_paths:
        return texts
    if len(rest_paths) == 1:
        path, text = _fetch_one_file(
            install_token, owner, repo, rest_paths[0], ref,
            only_404_skips=only_404_skips,
        )
        return {**texts, path: text} if text is not None else texts

    workers = min(_FETCH_MAX_WORKERS, len(rest_paths))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(
                _fetch_one_file,
                install_token, owner, repo, path, ref,
                only_404_skips=only_404_skips,
            )
            for path in rest_paths
        ]
        results = [future.result() for future in futures]
    return {**texts, **{path: text for path, text in results if text is not None}}


def fetch_review_comment_body(
    install_token: str, owner: str, repo: str, comment_id: int,
) -> tuple[str, str]:
    """(author login, body) of one inline review comment. Raises on any
    failure, so an unread comment never reads as an empty one."""
    resp = httpx.get(
        f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
        f"/pulls/comments/{int(comment_id)}",
        headers={
            "Authorization": f"Bearer {install_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=DIFF_FETCH_TIMEOUT,
    )
    resp.raise_for_status()
    comment = resp.json() or {}
    author = (comment.get("user") or {}).get("login") or ""
    return str(author), str(comment.get("body") or "")


def _fetch_pr_review_comments(
    install_token: str, owner: str, repo: str, pull_number: int,
) -> list[dict]:
    """GET the PR's inline review comments (paginated). Used to dedup
    findings already posted on a prior review pass (#189). Returns the
    raw comment dicts (each carries `path`, `line`, `body`)."""
    out: list[dict] = []
    for page in range(1, _MAX_COMMENT_PAGES + 1):
        resp = httpx.get(
            f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/pulls/{pull_number}/comments",
            params={"per_page": 100, "page": page},
            headers={
                "Authorization": f"Bearer {install_token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=_COMMENT_FETCH_TIMEOUT,
        )
        resp.raise_for_status()
        body = resp.json()
        if not isinstance(body, list):
            # A non-list 200 (proxy interstitial / error envelope) is
            # NOT "no comments" - log it rather than silently treating
            # it as empty (which would let stale findings re-post).
            log.warning(
                "code_review_comments_non_list_body",
                extra={"repo": f"{owner}/{repo}", "pr": pull_number},
            )
            break
        out.extend(body)
        # GitHub returns a short (<per_page) final page; stop there.
        if len(body) < 100:
            break
    else:
        # Hit the page cap without a short page - a PR with >5000 review
        # comments is implausible; log so a runaway pagination is visible
        # rather than silently capping the dedup set.
        log.warning(
            "code_review_comments_page_cap_hit",
            extra={"repo": f"{owner}/{repo}", "pr": pull_number,
                   "max_pages": _MAX_COMMENT_PAGES},
        )
    return out

def prior_finding_keys(
    installation_id: int, owner: str, repo_name: str, pull_number: int,
) -> tuple[frozenset[str], bool]:
    """Fetch prior Grug review comments and build the dedup key set.
    Returns `(keys, degraded)`. Best-effort: a fetch failure returns
    `(frozenset(), True)` - we fall back to posting everything (a
    duplicate comment is a lesser evil than skipping the whole review).
    `degraded` lets the caller distinguish "fetch failed -> empty" from
    the legitimate "no prior comments -> empty" in the dispatch log."""
    try:
        comments = with_install_token_retry(
            installation_id,
            lambda token: _fetch_pr_review_comments(
                token, owner, repo_name, pull_number,
            ),
        )
    except (httpx.HTTPStatusError, httpx.RequestError) as e:
        log.warning(
            "code_review_prior_comments_fetch_failed",
            extra={
                "installation_id": installation_id,
                "pr": f"{owner}/{repo_name}#{pull_number}",
                "kind": type(e).__name__,
            },
        )
        return frozenset(), True
    return frozenset(prior_keys_from_comments(comments)), False


@dataclass(frozen=True)
class PublishOutcome:
    """The publish state x verdict of one review, derived once.

    Built by `plan_publish` BEFORE anything is posted (it fixes the check
    conclusion and review event), then `settled` with what the two publish
    surfaces actually did. Every consumer - the check-run payload, the
    `code_reviewer_dispatched` log's `result`, `record_check_verdict` - reads
    this one value instead of re-deriving the degrade/publish decision.
    """

    conclusion: CheckConclusion
    event: ReviewEvent
    eval_degraded_reason: str | None
    passed: bool
    check_publish_failed: bool = False
    review_publish_failed: bool = False
    review_publish_rejected: bool = False

    def settled(
        self,
        *,
        check_publish_failed: bool = False,
        review_publish_failed: bool = False,
        review_publish_rejected: bool = False,
    ) -> "PublishOutcome":
        """Record what the publish surfaces did; returns a new outcome."""
        return replace(
            self,
            check_publish_failed=check_publish_failed,
            review_publish_failed=review_publish_failed,
            review_publish_rejected=review_publish_rejected,
        )

    @property
    def result(self) -> PersonaResultStr:
        """The per-persona result string.

        Either publish surface failing -> `publish_failed`. The
        `code_reviewer_dispatched` log uses this result; without consulting
        `review_publish_failed`, an inline-comment publish 5xx would let the
        log fire with `result="pass"` while comments never reached GitHub -
        DD dashboards would overstate success rate.

        `review_publish_rejected` (#770) is the permanent-4xx sibling: GitHub
        refused the inline review outright (422 for a comment outside the
        diff), so a retry with the same payload is guaranteed waste. It maps
        to `review_rejected`, which rerun completes rather than redrives. It
        ranks BELOW `publish_failed` (a real outage still owns the redrive)
        and below a degraded eval (whose degradation owns the retry decision
        - `all_failed` must still redrive for the model, whatever GitHub said
        about the deterministic findings that rode along), and above
        pass/fail so the dashboard never counts a lost review as a clean one.
        """
        if self.check_publish_failed or self.review_publish_failed:
            return "publish_failed"
        if self.eval_degraded_reason:
            return "skipped"
        if self.review_publish_rejected:
            return "review_rejected"
        return "pass" if self.passed else "fail"

    @property
    def feed_degraded_reason(self) -> str | None:
        """Degraded reason for the Activity feed row.

        The verdict resolves to `errored` (never a fake pass/block) when the
        LLM degraded OR the check-run never reached GitHub: the feed must not
        claim a verdict for a check that isn't on the PR.
        """
        return self.eval_degraded_reason or (
            "check_publish_failed" if self.check_publish_failed else None
        )


def verdict_event(
    evaluation: CodeReviewEvaluation, *, conclusion: CheckConclusion,
    carried_blocking: bool = False, vouched: bool = True,
    superseded: bool = False, lane_advisory: bool = False,
) -> ReviewEvent:
    """Elder's formal review state for one head (#1758).

    Merge gates read GitHub review state, so Elder's review carries the
    verdict: `APPROVE` for a clean head, `REQUEST_CHANGES` while a blocking
    finding stands, `COMMENT` when the run cannot speak for the head.

    The mode (`code_reviewer_blocking`) is deliberately NOT an input. The
    flag picks the check-run conclusion (`plan_publish`); the review state
    is the verdict in both modes, which is what a gate counts.

    - `superseded`: a newer review owns the head, so this run never blocks
      or approves.
    - Any `degraded_reason`, `no_diff` included, is `COMMENT`: a run that
      did not read the whole head never approves (fail closed), and a
      degraded review is not a verdict to request changes on (ADR-0023).
    - `conclusion` is the check conclusion after every fold, so a
      carried-forward block in blocking mode reads as `failure` here;
      `carried_blocking` says the same in advisory mode, where the check
      stays `neutral`. A carried block still requests changes when this
      pass published nothing (grug#2144).
    - An empty published finding list never requests changes. A vouched
      empty failure is `COMMENT`, never `APPROVE`: a merge gate counts an
      approval, and the ticket allows an approval or a comment. A vouched
      success whose check conclusion is `failure`, and which published
      nothing, is also `COMMENT`. A published finding on a failure stays
      `REQUEST_CHANGES`. A vouched success whose check did not fail stays
      `APPROVE`. A neutral evaluation with no findings stays `COMMENT`
      (grug#2144).
    - `vouched=False` means the run could not confirm that nothing earlier
      still stands (the carry-forward listing failed, or a lock file went
      unread), so a clean pass is `COMMENT`, not `APPROVE`.
    - `lane_advisory` (ADR-0029, the fast lane): findings never request
      changes, so a vouched head is `APPROVE` with its findings as
      comments. Degraded, superseded and unvouched runs still never approve.
    """
    if superseded or evaluation.degraded_reason:
        return "COMMENT"
    if lane_advisory:
        return "APPROVE" if vouched else "COMMENT"
    # grug#2144: REQUEST_CHANGES needs a published finding on a failure,
    # or a carried block. An empty failure is COMMENT, never APPROVE: a
    # merge gate counts an approval. A vouched success whose check failed
    # and published nothing is also COMMENT. A vouched success whose check
    # did not fail stays APPROVE.
    published = bool(evaluation.findings)
    if carried_blocking or (
        published
        and (evaluation.conclusion == "failure" or conclusion == "failure")
    ):
        return "REQUEST_CHANGES"
    if (
        evaluation.conclusion == "success"
        and vouched
        and conclusion != "failure"
    ):
        return "APPROVE"
    return "COMMENT"


def plan_publish(
    evaluation: CodeReviewEvaluation, *, mode: ReviewMode,
    degraded_fails_closed: bool = False, outage_advisory: bool = False,
    lane_advisory: bool = False,
) -> PublishOutcome:
    """Single source of truth for the advisory-vs-blocking gate.

    The returned outcome's (conclusion, event) both encode the same mode
    toggle and must stay aligned. Centralising avoids the class of bug where
    the check-run says "failure" but the inline review says "COMMENT" (or
    vice-versa) because the two if/else branches drifted.

    `degraded_fails_closed` (grug#1212, ADR-0023) is Elder's: a required
    check that concludes `neutral` passes on GitHub, so in BLOCK mode a
    degraded Elder review (every model failed, a parse failure, a partial
    or low-confidence review) concludes `failure`. The event stays
    `COMMENT`: a degraded review is not a verdict to request changes on.
    `no_diff` is not a degradation (nothing to review) and keeps neutral.
    Guard and Smasher share this gate and do not opt in.

    `outage_advisory` (ADR-0027) is the caller's finding that the degraded
    review is a sustained backend outage: the fail-closed `failure` becomes
    `neutral`, and the caller labels the check as an advisory. It changes
    nothing unless the review is a fail-closed degraded one.

    `lane_advisory` (ADR-0029) is Elder's fast lane: a review that read
    the code concludes `success` whatever it found, and its findings post
    as comments; a degraded one concludes `neutral`, since nothing was
    reviewed. Mode and the fail-closed rule do not apply to it.
    """
    if lane_advisory:
        conclusion: CheckConclusion = (
            "neutral" if evaluation.degraded_reason else "success"
        )
        return PublishOutcome(
            conclusion=conclusion, event="COMMENT",
            eval_degraded_reason=evaluation.degraded_reason,
            passed=evaluation.passed,
        )
    conclusion, event = _gate(
        evaluation, mode, degraded_fails_closed, outage_advisory,
    )
    return PublishOutcome(
        conclusion=conclusion,
        event=event,
        eval_degraded_reason=evaluation.degraded_reason,
        passed=evaluation.passed,
    )


def _gate(
    evaluation: CodeReviewEvaluation, mode: ReviewMode, degraded_fails_closed: bool,
    outage_advisory: bool = False,
) -> tuple[CheckConclusion, ReviewEvent]:
    if (
        degraded_fails_closed
        and mode == "blocking"
        and is_real_degradation(evaluation.degraded_reason)
    ):
        if outage_advisory:
            return "neutral", "COMMENT"
        return "failure", "COMMENT"
    # Otherwise a degraded evaluation (LLM outage, parse failure, empty
    # diff) forces advisory regardless of mode.
    if mode == "advisory" or evaluation.degraded_reason:
        return "neutral", "COMMENT"
    if evaluation.conclusion == "failure" and evaluation.findings:
        return "failure", "REQUEST_CHANGES"
    if evaluation.conclusion == "failure":
        # grug#2144: the check still fails; nothing published is a comment.
        return "failure", "COMMENT"
    return evaluation.conclusion, "COMMENT"


def neutral_reason(
    evaluation: CodeReviewEvaluation, *, mode: ReviewMode,
    outage_advisory: bool = False,
    unreviewed_lock_files: tuple[str, ...] = (),
) -> str:
    """Why a check concluded `neutral` instead of a pass (grug#1753).

    A neutral Elder check cannot clear a blocking merge gate, so the check
    output must name the cause: a lock file with no machine check, a
    sustained backend outage, the exact `degraded_reason` value, or
    advisory mode. Call only when the published conclusion is `neutral`;
    the arguments are the same ones the gate and the later lock-file rule
    read, so the words here cannot drift from the decision they explain
    ("no lies", ADR-0003).
    """
    if unreviewed_lock_files:
        names = ", ".join(f"`{name}`" for name in unreviewed_lock_files)
        return f"lock files {names} were kept from review and have no machine check"
    if outage_advisory:
        return "the Elder review backends are in a sustained outage, so the check is advisory"
    if evaluation.degraded_reason == "no_diff":
        # Not a degradation: there was nothing to review (degraded_gate.py).
        return "there was no reviewable diff on this head (`no_diff`)"
    if evaluation.degraded_reason:
        return f"the review was degraded (`{evaluation.degraded_reason}`)"
    if mode == "advisory":
        return "the Elder check is in advisory mode"
    return "the review itself concluded neutral"


def append_neutral_reason(summary: str, reason: str) -> str:
    """Add the standalone 'Neutral because ...' line to a check summary.

    Appended after the pinned closure so a reader sees the review's own
    verdict first, then why it did not become a pass. The dedicated line
    lets a scan of the Checks tab find every neutral Elder check without
    parsing the prose above it.
    """
    return f"{summary.rstrip()}\n\nNeutral because {reason}."


def neutral_check_title(title: str, reason: str) -> str:
    """Make a neutral check's title say so, instead of reading like a pass."""
    return f"Neutral because {reason} - {title}"
