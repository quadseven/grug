"""Resolve Elder's own review threads once a later push fixes the code (#1102).

Elder posts inline threads but never closed them, so a PR author faced a
wall of stale markings after fixing the code. After a new review, this
module resolves each thread that is provably Elder's, whose anchored code a
later commit changed or removed, and which the new review does not raise
again, without posting an email-triggering reply (#1435).

Where resolving is forbidden (the integration lacks thread-resolve scope),
it edits Elder's root comment so its first line reads "Fixed in <sha>: ..."
and collapses it as OUTDATED. In both cases, closed threads are recorded
on the shared board's findings section with the short fixing sha.

Ownership is conservative on every axis:
  - the thread's first comment must be authored by the grug app AND carry
    the hidden `grug-rule` marker;
  - any comment in the thread by anyone else (a person may be disagreeing)
    leaves it untouched, as does a comment list too long to inspect in full;
  - a reply from the PR author that starts with "Fixed in" confirms the
    fix even when the anchor did not change;
  - "code changed" uses GitHub's `isOutdated` corroborated by the patch
    comparing the finding commit directly to the reviewed head (including
    readable blobs after a rebase). A deferred-ruff thread is the exception: its anchor can be a line the fix never touches,
    so the review no longer raising it is what says it is fixed (#1477);
  - a thread whose original commit is gone (force-push) or whose original
    commit is the head under review is skipped.

Entry point: `resolve_fixed_threads`. It never raises; every failure is
logged with its exception kind and the review outcome is unaffected.
"""
from __future__ import annotations

import logging
import os
import re
from difflib import SequenceMatcher
from urllib.parse import quote
from typing import Any

import httpx
from bot_identity import is_own_login
from github_app_auth import TokenPurpose, with_install_token_retry

from personas import board, board_client, review_publish
from personas.code_reviewer import deferred_ruff
from personas.code_reviewer.dedup import lines_of_thread, listed_lines, parse_rule
from personas.code_reviewer.persona import Finding

log = logging.getLogger(
    f"{os.getenv('DD_SERVICE', 'grug')}.persona.code_reviewer.thread_resolver"
)

_GRAPHQL_URL = "https://api.github.com/graphql"
_TIMEOUT = 10
_MAX_THREAD_PAGES = 5
# The most threads `_fetch_threads` returns (100 per page).
MAX_LISTED_THREADS = _MAX_THREAD_PAGES * 100
_COMMENTS_PER_THREAD = 20
# A re-raised finding counts as "the same" when it lands this close to the
# thread's original line: pushes shift lines, so exact equality under-matches
# and an under-match would resolve a thread the review just raised again.
_NEARBY_LINES = 10

_LIST_QUERY = """
query($owner: String!, $repo: String!, $pr: Int!, $after: String,
      $perThread: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $pr) {
      author { login }
      reviewThreads(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id isResolved isOutdated resolvedBy { login __typename }
          comments(first: $perThread) {
            totalCount
            nodes {
              id databaseId isMinimized url body path line originalLine
              author { login }
              originalCommit { oid }
            }
          }
        }
      }
    }
  }
}
"""
_RESOLVE_MUTATION = """
mutation($thread: ID!) {
  resolveReviewThread(input: {threadId: $thread}) { thread { isResolved } }
}
"""

_EDIT_COMMENT_MUTATION = """
mutation($comment: ID!, $body: String!) {
  updatePullRequestReviewComment(input: {
    pullRequestReviewCommentId: $comment, body: $body
  }) { pullRequestReviewComment { id } }
}
"""

_MINIMIZE_MUTATION = """
mutation($subject: ID!) {
  minimizeComment(input: {subjectId: $subject, classifier: OUTDATED}) {
    minimizedComment { isMinimized }
  }
}
"""


class GraphQLError(RuntimeError):
    """GitHub answered 200 with an `errors` array. `types` holds GitHub's
    error type codes (e.g. FORBIDDEN), never the messages, which can echo
    request content."""

    def __init__(self, types: tuple[str, ...] = ()):
        super().__init__("graphql returned errors: " + ",".join(types))
        self.types = types


def _graphql(token: str, query: str, variables: dict[str, Any]) -> dict:
    resp = httpx.post(
        _GRAPHQL_URL,
        json={"query": query, "variables": variables},
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        },
        timeout=_TIMEOUT,
    )
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("errors"):
        # Messages stay out of logs because they can echo request content;
        # the type codes are safe and say what went wrong.
        raise GraphQLError(tuple(
            str(e.get("type") or "") for e in payload["errors"] if isinstance(e, dict)
        ))
    return payload.get("data") or {}


def is_grug(login: str | None) -> bool:
    """True when this App (GRUG_BOT_SLUG) wrote it. GraphQL reports an
    App author without the REST `[bot]` suffix; both forms match."""
    return is_own_login(login)


def _fetch_threads(token: str, owner: str, repo: str, pr: int) -> list[dict]:
    out: list[dict] = []
    after: str | None = None
    for _ in range(_MAX_THREAD_PAGES):
        data = _graphql(token, _LIST_QUERY, {
            "owner": owner, "repo": repo, "pr": pr, "after": after,
            "perThread": _COMMENTS_PER_THREAD,
        })
        pr_data = (data.get("repository") or {}).get("pullRequest") or {}
        conn = pr_data.get("reviewThreads") or {}
        author = (pr_data.get("author") or {}).get("login")
        out.extend({**thread, "prAuthor": author} if author else thread
                   for thread in conn.get("nodes") or [])
        page = conn.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            break
        after = page.get("endCursor")
    return out


_MAX_COMPARED_HEADS = 20
_OLD_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@")


def _removed_lines(patch: str) -> set[int]:
    """Old-side line numbers deleted or replaced by a unified patch."""
    removed: set[int] = set()
    old_line = 0
    for row in patch.split("\n"):
        if match := _OLD_HUNK.match(row):
            old_line = int(match.group(1))
        elif old_line and row.startswith("-"):
            removed.add(old_line)
            old_line += 1
        elif old_line and row.startswith(" "):
            old_line += 1
    return removed


def _compare_removed_lines(token: str, owner: str, repo: str,
                           original: str, head: str, paths: tuple[str, ...]) -> dict[str, set[int]]:
    """Compare the original commit to the reviewed head; absent evidence stays open."""
    response = httpx.get(
        f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
        f"/compare/{quote(original, safe='')}...{quote(head, safe='')}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28"},
        params={"per_page": 1}, timeout=_TIMEOUT,
    )
    response.raise_for_status()
    result = response.json()
    if isinstance(result, dict) and result.get("status") == "diverged":
        return _rebased_removed_lines(token, owner, repo, original, head, paths)
    if not isinstance(result, dict) or result.get("status") != "ahead" or result.get("behind_by", 0) != 0:
        return {}
    files = result.get("files")
    if not isinstance(files, list):
        return {}
    return {
        str(file.get("previous_filename") or file["filename"]): _removed_lines(file["patch"])
        for file in files
        if isinstance(file, dict) and file.get("filename") and isinstance(file.get("patch"), str)
    }


def _rebased_removed_lines(token: str, owner: str, repo: str, original: str,
                           head: str, paths: tuple[str, ...]) -> dict[str, set[int]]:
    """Compare readable blobs directly when the compare API uses a merge base."""
    old = review_publish.fetch_file_contents(token, owner, repo, paths, original)
    new = review_publish.fetch_file_contents(token, owner, repo, paths, head)
    changed = {}
    for path in old.keys() & new.keys():
        matcher = SequenceMatcher(None, old[path].splitlines(), new[path].splitlines(), autojunk=False)
        changed[path] = {
            line + 1  # SequenceMatcher's old offsets are zero-based, end exclusive.
            for tag, start, end, _, _ in matcher.get_opcodes()
            if tag in {"replace", "delete"}
            for line in range(start, end)
        }
    return changed


def _outdated_paths(threads: list[dict], original: str) -> tuple[str, ...]:
    paths = set()
    for thread in threads:
        if not thread.get("isOutdated"):
            continue
        nodes = (thread.get("comments") or {}).get("nodes") or []
        root = nodes[0] if nodes else {}
        if not is_grug((root.get("author") or {}).get("login")):
            continue
        if (root.get("originalCommit") or {}).get("oid") == original and root.get("path"):
            paths.add(root["path"])
    return tuple(sorted(paths))


def verify_outdated_threads(installation_id: int, owner: str, repo: str,
                            head_sha: str, threads: list[dict]) -> list[dict]:
    """Corroborate outdated anchors with removals from their original commit.

    A listing can describe a different head from the review. Compare at most
    twenty distinct original commits against the reviewed head, reading blobs
    directly after a rebase. Missing, truncated or failed comparisons cannot establish a fixing change.
    Update the shared listing in place so its consumers see the same evidence.
    """
    comparisons: dict[str, dict[str, set[int]]] = {}
    for index, thread in enumerate(threads):
        if not thread.get("isOutdated"):
            continue
        nodes = (thread.get("comments") or {}).get("nodes") or []
        root = nodes[0] if nodes else {}
        original = (root.get("originalCommit") or {}).get("oid")
        path = root.get("path")
        line = root.get("originalLine")
        if not is_grug((root.get("author") or {}).get("login")):
            continue
        if original and original not in comparisons and len(comparisons) < _MAX_COMPARED_HEADS:
            try:
                comparisons[original] = with_install_token_retry(
                    installation_id, lambda token, ref=original: _compare_removed_lines(
                        token, owner, repo, ref, head_sha, _outdated_paths(threads, ref),
                    ),
                )
            except (httpx.HTTPError, ValueError, RuntimeError) as error:
                log.warning("elder_anchor_compare_failed", extra={"kind": type(error).__name__})
                comparisons[original] = {}
        original_lines = {line, *listed_lines(root.get("body") or "")}
        changed = bool(original_lines & comparisons.get(original, {}).get(path, set()))
        if not changed:
            threads[index] = {**thread, "isOutdated": False}
    return threads


def _only_grug_comments(thread: dict, pr_author: str | None = None) -> list[dict] | None:
    """The thread's comments when the first is Elder's, the list is
    complete, and any remaining comments are either Elder or the PR author
    replying "Fixed in" (case-insensitive). Returns None when a person may
    be disagreeing or we cannot see all comments."""
    comments = thread.get("comments") or {}
    nodes = comments.get("nodes") or []
    if not nodes or int(comments.get("totalCount") or 0) > len(nodes):
        return None
    if not is_grug((nodes[0].get("author") or {}).get("login")):
        return None
    for c in nodes[1:]:
        if not is_grug((c.get("author") or {}).get("login")) and not _is_author_fix_reply(c, pr_author):
            return None
    return nodes


def _owned_rule_and_line(thread: dict, pr_author: str | None = None) -> tuple[str, str, int] | None:
    """`(rule, path, original_line)` when the thread is Elder's (or the
    author has already answered "Fixed in") and safe to close, else None."""
    nodes = _only_grug_comments(thread, pr_author)
    if nodes is None:
        return None
    first = nodes[0]
    if first.get("isMinimized"):
        # Collapsed by an earlier pass (the resolve fallback): done.
        return None
    rule = parse_rule(first.get("body") or "")
    line = first.get("originalLine") or first.get("line")
    if rule is None or not first.get("path") or not line:
        return None
    if not (first.get("originalCommit") or {}).get("oid"):
        log.info("elder_thread_resolve_skipped_history_gone",
                 extra={"thread_id": thread.get("id")})
        return None
    return rule, first["path"], int(line)


_FIXED_REPLY_PREFIX = "Fixed in "


def _is_author_fix_reply(comment: dict, pr_author: str | None) -> bool:
    return bool(
        pr_author and (comment.get("author") or {}).get("login") == pr_author
        and (comment.get("body") or "").lower().startswith(_FIXED_REPLY_PREFIX.lower())
    )



def settlement_reply(thread: dict) -> dict | None:
    """A visible, nonempty reply from someone other than Elder."""
    comments = (thread.get("comments") or {}).get("nodes") or []
    for comment in comments[1:]:
        login = (comment.get("author") or {}).get("login")
        if login and not is_grug(login) and (comment.get("body") or "").strip():
            return comment
    return None


def _normalize_login(login: str | None) -> str:
    """Normalize a GitHub login for comparison by stripping [bot] and lowercasing."""
    if not login:
        return ""
    return str(login).strip().lower().removesuffix("[bot]")


def _is_app_actor(actor: dict | str | None) -> bool:
    """True when the actor is a GitHub App or Bot."""
    if not actor:
        return False
    if isinstance(actor, dict):
        typename = str(actor.get("__typename") or actor.get("type") or "").strip().lower()
        if typename in {"bot", "app"}:
            return True
        login = str(actor.get("login") or "")
    else:
        login = str(actor)
    login_clean = login.strip().lower()
    return bool(login_clean.endswith("[bot]") or is_grug(login))


def _is_pr_author(actor: dict | str | None, pr_author: str) -> bool:
    """True when the actor matches the PR author."""
    if not pr_author or not actor:
        return False
    actor_login = actor.get("login") if isinstance(actor, dict) else actor
    norm_actor = _normalize_login(str(actor_login or ""))
    norm_author = _normalize_login(pr_author)
    return bool(norm_actor and norm_actor == norm_author)


def unanswered_resolve(thread: dict, pr_author: str | None = None) -> bool:
    """An author or App resolve of unchanged code without a reply (#2297)."""
    resolver = thread.get("resolvedBy")
    if not resolver or thread.get("isOutdated") or settlement_reply(thread):
        return False
    author = pr_author or thread.get("prAuthor") or ""
    return _is_app_actor(resolver) or _is_pr_author(resolver, author)


def _fixed_prefix(head_sha: str) -> str:
    return f"{_FIXED_REPLY_PREFIX}{head_sha[:7]}: this review no longer raises the finding."


def _blocked_by_person_reply(thread: dict, pr_author: str | None) -> bool:
    """True when a non-author person has commented, making the thread unsafe
    to close automatically."""
    comments = thread.get("comments") or {}
    nodes = comments.get("nodes") or []
    if not nodes or int(comments.get("totalCount") or 0) > len(nodes):
        return False
    if not is_grug((nodes[0].get("author") or {}).get("login")):
        return True
    return any(
        not is_grug((c.get("author") or {}).get("login"))
        and not _is_author_fix_reply(c, pr_author)
        for c in nodes[1:]
    )


def _is_remeasured(thread: dict) -> bool:
    nodes = (thread.get("comments") or {}).get("nodes") or []
    return bool(nodes) and parse_rule(nodes[0].get("body") or "") == deferred_ruff.RULE


def raised_again(
    rule: str, path: str, lines: tuple[int, ...], findings: tuple[Finding, ...],
) -> bool:
    """True when a finding of `rule` in `path` sits near one of a thread's
    `lines` (`dedup.lines_of_thread`)."""
    return any(
        f.rule_name == rule and f.file == path
        and any(abs(f.line - n) <= _NEARBY_LINES for n in lines)
        for f in findings
    )


def select_fixed_threads(
    threads: list[dict], findings: tuple[Finding, ...],
    *, head_sha: str, pr_author: str | None = None,
) -> tuple[list[str], int, int]:
    """Select prior-head Elder threads whose findings were not re-raised.

    The caller corroborates outdated flags against this head. A changed
    anchor, an author fix reply, or a rule measured on every review provides
    evidence of a fix. Also return skip counts.
    """
    picked: list[str] = []
    skipped_person = 0
    skipped_reraised = 0
    for t in threads:
        if t.get("isResolved"):
            continue
        nodes = (t.get("comments") or {}).get("nodes") or []
        if not nodes or (nodes[0].get("originalCommit") or {}).get("oid") == head_sha:
            continue
        if not (
            t.get("isOutdated") or _is_remeasured(t)
            or any(_is_author_fix_reply(c, pr_author) for c in nodes[1:])
        ):
            continue
        owned = _owned_rule_and_line(t, pr_author)
        if owned is None:
            if _blocked_by_person_reply(t, pr_author):
                skipped_person += 1
            continue
        rule, path, line = owned
        line = int(nodes[0].get("line") or line)
        if raised_again(rule, path, lines_of_thread(nodes[0], line), findings):
            skipped_reraised += 1
            continue
        picked.append(t["id"])
    return picked, skipped_person, skipped_reraised


def _resolve_or_collapse(
    installation_id: int, thread_id: str, comment_id: str | None,
    comment_body: str = "", head_sha: str = "",
) -> str:
    """Resolve the thread; if GitHub forbids it, edit Elder's root comment
    so its first line reads "Fixed in <sha>: ..." and collapse it.

    GitHub answers `FORBIDDEN: Resource not accessible by integration` when
    the app lacks the permission resolving needs (seen live 2026-10-05),
    but an app may always minimize its own comment. Collapsing it as
    OUTDATED with the edited first line signals to consumers that the
    finding is fixed without posting an email-triggering reply.

    Returns ``resolved`` or ``collapsed``.
    """
    try:
        data = with_install_token_retry(
            installation_id,
            lambda tok: _graphql(tok, _RESOLVE_MUTATION, {"thread": thread_id}),
            # resolveReviewThread needs contents:write, which the review
            # token no longer carries (grug#1577, docs/app-permissions.md).
            purpose=TokenPurpose.COMMIT,
        )
        thread = (data.get("resolveReviewThread") or {}).get("thread") or {}
        if not thread.get("isResolved"):
            raise RuntimeError("Thread resolution was not confirmed")
        return "resolved"
    except GraphQLError as e:
        if "FORBIDDEN" not in e.types or not comment_id:
            raise
    fixed_line = _fixed_prefix(head_sha)
    if not comment_body.startswith(_FIXED_REPLY_PREFIX):
        new_body = f"{fixed_line}\n\n{comment_body}" if comment_body else fixed_line
    elif not comment_body.startswith(f"{_FIXED_REPLY_PREFIX}{head_sha[:7]}"):
        lines = comment_body.splitlines()
        new_body = "\n".join([fixed_line] + lines[1:])
    else:
        new_body = comment_body
    with_install_token_retry(
        installation_id,
        lambda tok: _graphql(
            tok, _EDIT_COMMENT_MUTATION, {"comment": comment_id, "body": new_body},
        ),
    )
    with_install_token_retry(
        installation_id,
        lambda tok: _graphql(tok, _MINIMIZE_MUTATION, {"subject": comment_id}),
    )
    log.info("elder_thread_collapsed_not_resolved", extra={"thread_id": thread_id})
    return "collapsed"


def _format_closed_thread(head_sha: str, thread_id: str) -> str:
    return f"- Fixed in {head_sha[:7]}: thread {thread_id}"


def _update_board_closed_threads(
    token: str,
    owner: str,
    repo: str,
    pull_number: int,
    closed_thread_ids: list[str],
    head_sha: str,
) -> None:
    found = board_client.find_board(token, owner, repo, pull_number)
    if found is None:
        return
    _, existing = found
    elder_section = board.extract_section(existing, "elder") or ""
    lines_to_add = [
        _format_closed_thread(head_sha, tid)
        for tid in closed_thread_ids
        if _format_closed_thread(head_sha, tid) not in elder_section
    ]
    if not lines_to_add:
        return

    closed_heading = "**Closed threads**"
    if closed_heading in elder_section:
        new_elder = f"{elder_section.rstrip()}\n" + "\n".join(lines_to_add)
    else:
        closed_block = f"{closed_heading}\n\n" + "\n".join(lines_to_add)
        if elder_section.strip():
            new_elder = f"{elder_section.rstrip()}\n\n{closed_block}"
        else:
            new_elder = closed_block

    board_client.upsert_board_section(
        token, owner, repo, pull_number,
        key="elder", section=new_elder, create_if_absent=False,
    )


def resolve_fixed_threads(
    installation_id: int, owner: str, repo: str, pull_number: int,
    *, head_sha: str, findings: tuple[Finding, ...],
    threads: list[dict] | None = None,
    pr_author: str | None = None,
) -> int:
    """Resolve each qualifying Elder thread without posting a reply comment.

    `threads` is a listing whose outdated flags were verified by carry-forward.
    None fetches and verifies it here. `pr_author` lets
    threads the PR author already answered "Fixed in" be closed.
    Closed threads are recorded on the board's findings section.
    Successful closures update the provided listing for subsequent consumers.
    Returns the number of threads resolved. Never raises.
    """
    pr_ref = f"{owner}/{repo}#{pull_number}"
    try:
        if threads is None:
            threads = with_install_token_retry(
                installation_id,
                lambda tok: _fetch_threads(tok, owner, repo, pull_number),
            )
            threads = verify_outdated_threads(installation_id, owner, repo, head_sha, threads)
        targets, skipped_person, skipped_reraised = select_fixed_threads(
            threads, findings, head_sha=head_sha, pr_author=pr_author,
        )
        first_comments = {
            t["id"]: ((t.get("comments") or {}).get("nodes") or [{}])[0]
            for t in threads if t.get("id") in targets
        }
    except Exception as e:  # noqa: BLE001 - never fail a review for tidying
        log.warning("elder_thread_list_failed",
                    extra={"pr": pr_ref, "kind": type(e).__name__})
        return 0

    resolved = 0
    collapsed = 0
    failed = 0
    closed_thread_ids: list[str] = []
    resolved_ids: set[str] = set()
    for thread_id in targets:
        first = first_comments.get(thread_id) or {}
        comment_id = first.get("id")
        comment_body = first.get("body") or ""
        try:
            outcome = _resolve_or_collapse(
                installation_id, thread_id, comment_id,
                comment_body=comment_body, head_sha=head_sha,
            )
            if outcome == "resolved":
                resolved += 1
                resolved_ids.add(thread_id)
                closed_thread_ids.append(thread_id)
            else:
                collapsed += 1
                closed_thread_ids.append(thread_id)
        except Exception as e:  # noqa: BLE001 - one bad thread must not stop the rest
            failed += 1
            log.warning("elder_thread_resolve_failed",
                        extra={"pr": pr_ref, "thread_id": thread_id,
                               "kind": type(e).__name__})

    if closed_thread_ids:
        for thread in threads:
            if thread.get("id") in resolved_ids:
                thread["isResolved"] = True
            elif thread.get("id") in closed_thread_ids:
                first_comments[thread["id"]]["isMinimized"] = True
        try:
            with_install_token_retry(
                installation_id,
                lambda tok: _update_board_closed_threads(
                    tok, owner, repo, pull_number, closed_thread_ids, head_sha,
                ),
            )
        except Exception as e:  # noqa: BLE001 - board update is best-effort
            log.warning("elder_thread_board_update_failed",
                        extra={"pr": pr_ref, "kind": type(e).__name__})

    log.info("elder_threads_resolved",
             extra={"pr": pr_ref, "resolved": resolved, "collapsed": collapsed,
                    "skipped_person": skipped_person,
                    "skipped_reraised": skipped_reraised,
                    "candidates": len(targets), "failed": failed})
    return resolved
