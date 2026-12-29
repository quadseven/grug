"""Carry Elder's still-open earlier findings into a re-review's check.

Elder reviews incrementally (Living Hunt): a push is reviewed as a delta.
A delta that touches other lines finds nothing, and the check went green
while Elder's own earlier inline threads, on untouched code, stayed open.

This module finds those threads from the one review-thread listing the
thread resolver already needs, and folds them into the check verdict:

  - a carried finding is a thread Elder opened (wholly Elder's, with the
    hidden rule marker, first comment not collapsed), not resolved, and
    not outdated (GitHub flips `isOutdated` only when the anchored lines
    changed, so an untouched line means the finding still stands);
  - resolved is read from the thread's own state first (#1440): the
    `isResolved` flag, or a resolver (`resolvedBy`) on the thread when
    the flag itself is not in the listing. A thread a person resolved
    is left out even when its anchored code did not change; a thread a
    person reopened has neither the flag nor a resolver, so it counts
    as open again. A bare author/App resolve is carried and blocks approval
    even when the finding is advisory (#2297);
  - a finding the new review raises again is not carried (it is already
    counted among the fresh findings);
  - a finding a maintainer dismissed (living review, #1187) is not carried;
  - a deferred-ruff thread is not carried: its anchor can be a line the
    fix never touches, and every review measures the rule again (#1477);
  - a whole-PR lane-work thread (the criteria check's intent-mismatch, an
    unbacked claim) is not carried when this review ran that rule cleanly
    over the full PR diff (#2156): it judges the PR, not the anchored
    line, so not raising it again means it no longer stands;
  - a carried high/critical finding is checked again against the current head
    (`reverify_carried`, grug#2179): one whose named identifiers resolve
    nowhere is carried as a non-blocking note, so a phantom finding posted
    before the unresolved-symbol guard stops holding the review;
  - severity comes from the first line of the inline comment body, which
    `dispatch._inline_comment_body` renders as `<chip> | <category> | ...`
    (read from the original body when living review has annotated it).

Everything here is pure except `say_cleared_unjudged` and `list_threads`, which fails open: a listing
error logs `elder_carry_forward_failed` and the check publishes as before.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, replace
from urllib.parse import quote

import httpx
import public_text
from github_app_auth import with_install_token_retry
from personas.code_reviewer import deferred_ruff, living_review
from personas.code_reviewer.lane_work import CRITERIA_COVERAGE, remeasured_by
from personas.code_reviewer.dedup import lines_of_thread, parse_rule
from personas.code_reviewer.persona import Finding
from personas.code_reviewer.thread_resolver import (
    _NEARBY_LINES,
    _fetch_threads,
    _is_app_actor,
    _is_pr_author,
    _owned_rule_and_line,
    is_grug,
    raised_again,
    unanswered_resolve,
)

log = logging.getLogger(
    f"{os.getenv('DD_SERVICE', 'grug')}.persona.code_reviewer.carry_forward"
)

MAX_LISTED = 10
_BLOCKING = ("critical", "high")
_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}
_CLEAR_TITLE_RE = re.compile(r"Elder clear - .*$")


@dataclass(frozen=True)
class CarriedFinding:
    path: str
    line: int
    rule: str
    severity: str
    url: str
    # The finding's own prose from the thread, for re-verification.
    message: str = ""
    # Identifiers the head no longer resolves: set when re-verification
    # demoted this finding to a note (grug#2179).
    reverified: tuple[str, ...] = ()
    # A bare author/App resolve cannot authorize approval at any severity.
    unanswered_resolve: bool = False

    @property
    def blocking(self) -> bool:
        return self.severity in _BLOCKING or self.unanswered_resolve


def parse_severity(body: str) -> str | None:
    """Severity word from the inline body's header line, else None.

    The header is `<emoji> <severity> | _category_ | `rule` | effort`, so
    the severity is the last word before the first pipe.
    """
    first = (body or "").lstrip().split("\n", 1)[0]
    head = first.split("|", 1)[0].strip().split()
    word = head[-1].lower() if head else ""
    return word if word in _RANK else None


def _standing_severity(body: str) -> str | None:
    """The finding's severity, or None when it no longer stands: a
    maintainer dismissed it (#1187) or its header does not parse. Living
    review's annotated bodies are read from the preserved original."""
    if living_review.parse_state(body) == living_review.DISMISSED:
        return None
    return parse_severity(living_review.original_body(body))


_PROSE_RE = re.compile(
    r"\*\*What Elder sees\*\*\s*\n\n(.*?)(?:\n\n\*\*(?:Evidence:|Why it matters)|\n\n</details>|\Z)",
    re.DOTALL,
)


def finding_message(body: str) -> str:
    """The "What Elder sees" prose of a posted finding, else "".

    The suggested fix and the footer sit outside it, so a name that only the
    fix proposes is never read as a claim about the code."""
    m = _PROSE_RE.search(living_review.original_body(body))
    return m.group(1).strip() if m else ""


def _thread_is_resolved(thread: dict) -> bool:
    """The thread's resolved state, read before anything else (#1440).

    The listing's `isResolved` flag is the primary signal; a resolver
    (`resolvedBy`, a login or a dict carrying one) is the same state in
    the other shape GitHub reports it, and counts when the flag itself
    is not in the thread dict. A reopened thread has neither, so this
    returns False for it and the finding counts as open again."""
    if thread.get("isResolved"):
        return True
    resolver = thread.get("resolvedBy")
    if isinstance(resolver, dict):
        return bool(resolver.get("login"))
    return bool(resolver)


def _carriable(thread: dict, pr_author: str | None = None) -> tuple[str, str, int] | None:
    """The anchor of a standing unchanged Elder finding, including an
    unanswered author/App resolve, unless its rule is remeasured."""
    if thread.get("isOutdated"):
        return None
    if _thread_is_resolved(thread) and not unanswered_resolve(thread, pr_author):
        return None
    owned = _owned_rule_and_line(thread, pr_author)
    if owned is None or owned[0] == deferred_ruff.RULE:
        return None
    return owned


def open_blocking_count(threads: list[dict]) -> int:
    """Unresolved threads at a blocking severity: what earlier rounds already
    spent of the comment budget (#1570)."""
    count = 0
    for thread in threads:
        comments = (thread.get("comments") or {}).get("nodes") or []
        if not comments or (_thread_is_resolved(thread) and not unanswered_resolve(thread)):
            continue
        if _standing_severity(comments[0].get("body") or "") in ("high", "critical"):
            count += 1
    return count


def select_carried(
    threads: list[dict], findings: tuple[Finding, ...],
    *, remeasured: frozenset[str] = frozenset(), pr_author: str | None = None,
) -> tuple[CarriedFinding, ...]:
    """Standing unchanged Elder-owned threads, including unanswered author/App resolves.

    `remeasured`: the whole-PR lane-work rules this review ran cleanly
    (`lane_work.measured_cleanly`); a thread one of them wrote is not
    carried (#2156). Empty, the default, carries them as before."""
    out: list[CarriedFinding] = []
    for t in threads:
        owned = _carriable(t, pr_author)
        if owned is None:
            continue
        rule, path, original_line = owned
        first = ((t.get("comments") or {}).get("nodes") or [{}])[0]
        body = first.get("body") or ""
        severity = _standing_severity(body)
        if severity is None:
            continue
        if remeasured_by(rule, living_review.original_body(body)) in remeasured:
            continue
        line = int(first.get("line") or original_line)
        unanswered = unanswered_resolve(t, pr_author)
        if not unanswered and raised_again(rule, path, lines_of_thread(first, line), findings):
            continue
        out.append(CarriedFinding(
            path, line, rule, severity, first.get("url") or "",
            message=finding_message(body),
            unanswered_resolve=unanswered,
        ))
    out.sort(key=lambda c: (_RANK[c.severity], c.path, c.line))
    return tuple(out)


_UNJUDGED_MARK = "<!-- grug-cleared-unjudged -->"


def _cleared_unjudged(
    threads: list[dict], findings: tuple[Finding, ...], remeasured: frozenset[str],
) -> list[int]:
    """The root comment ids of the criteria threads `select_carried` drops
    because the rule ran, less those that already say they were not judged."""
    if CRITERIA_COVERAGE not in remeasured:
        return []
    out: list[int] = []
    for t in threads:
        owned = _carriable(t)
        nodes = (t.get("comments") or {}).get("nodes") or [{}]
        body = nodes[0].get("body") or ""
        if owned is None or _standing_severity(body) is None:
            continue
        rule, path, line = owned
        if (
            remeasured_by(rule, living_review.original_body(body)) == CRITERIA_COVERAGE
            and not raised_again(rule, path, lines_of_thread(nodes[0], line), findings)
            and not any(_UNJUDGED_MARK in (n.get("body") or "") for n in nodes)
            and nodes[0].get("databaseId")
        ):
            out.append(int(nodes[0]["databaseId"]))
    return out


def say_cleared_unjudged(
    threads: list[dict], findings: tuple[Finding, ...], paths: tuple[str, ...], *,
    remeasured: frozenset[str], installation_id: int, owner: str, repo: str,
    pull_number: int,
) -> None:
    """Reply once in each criteria thread that no longer holds the review back
    while `paths` were too large to read (#2232). Unknown is not clean, so a
    person is told that nobody judged it. Never raises."""
    named = ", ".join(f"`{p}`" for p in paths)
    body = (
        "This no longer holds the review back, but it was cleared WITHOUT "
        f"JUDGING: {named} changed and is too large for Elder to read whole. "
        "Please check whether the change meets the criterion before you "
        f"resolve this thread.\n\n{_UNJUDGED_MARK}"
    )
    for comment_id in _cleared_unjudged(threads, findings, remeasured):
        try:
            with_install_token_retry(
                installation_id,
                lambda tok, cid=comment_id: _post_thread_reply(
                    tok, owner, repo, pull_number, cid, body,
                ),
            )
        except Exception as e:  # noqa: BLE001 - a missed note never fails a review
            log.warning(
                "elder_cleared_unjudged_reply_failed",
                extra={"pr": f"{owner}/{repo}#{pull_number}", "kind": type(e).__name__},
            )


def _post_thread_reply(
    token: str, owner: str, repo: str, pull_number: int, comment_id: int, body: str,
) -> None:
    resp = httpx.post(
        f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
        f"/pulls/{pull_number}/comments/{comment_id}/replies",
        json={"body": public_text.for_post(body, token=token, owner=owner, repo=repo)},
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=10.0,
    )
    resp.raise_for_status()


def head_with_anchors(
    carried: tuple[CarriedFinding, ...], head: dict[str, str] | None, *,
    installation_id: int, owner: str, repo: str, head_sha: str,
) -> dict[str, str]:
    """`head` plus the head text of each carried blocking finding's anchored
    file the review did not already read. A failed read leaves those files
    out, and a finding whose file is unread stays blocking. Never raises."""
    known = dict(head or {})
    missing = tuple(dict.fromkeys(
        c.path for c in carried if c.severity in _BLOCKING and c.message and c.path not in known
    ))
    if not missing:
        return known
    try:
        from personas import review_publish

        known.update(with_install_token_retry(
            installation_id,
            lambda tok: review_publish.fetch_file_contents(
                tok, owner, repo, missing, head_sha,
            ),
        ))
    except Exception as e:  # noqa: BLE001 - no evidence keeps the finding blocking
        log.warning(
            "elder_carry_reverify_fetch_failed",
            extra={"pr": f"{owner}/{repo}", "kind": type(e).__name__},
        )
    return known


def reverify_carried(
    carried: tuple[CarriedFinding, ...], head: dict[str, str],
    base: dict[str, str] | None, cross: dict[str, str] | None,
) -> tuple[CarriedFinding, ...]:
    """Check each carried high/critical finding against the current head
    (grug#2179).

    A thread posted before the unresolved-symbol guard can name code that
    exists nowhere in the head, and carry-forward kept it blocking for as
    long as the thread stayed open. The same downgrade a fresh finding gets
    (`verify.downgrade_unresolved_symbols`) now judges the carried one: when
    a name it claims exists resolves in no head, base or cross-file text and
    none of its names is in its anchored file, it is carried as a low
    severity note naming those identifiers. So is one that says a name is still
    in its file when the file does not hold it (#2348), and one that quotes an
    error handler its file does not hold (#1143). Anything else, including an
    anchored file the head text lacks, is carried unchanged. The thread
    itself is not touched. Never raises."""
    from personas.code_reviewer.absent_handlers import downgrade_absent_handlers
    from personas.code_reviewer.absent_names import downgrade_absent_names
    from personas.code_reviewer.verify import downgrade_unresolved_symbols

    candidates = {
        i: c for i, c in enumerate(carried) if c.severity in _BLOCKING and c.message
    }
    if not candidates:
        return carried
    out = list(carried)
    for i, c in candidates.items():
        try:
            probe = Finding(
                file=c.path, line=max(c.line, 1), severity=c.severity,  # type: ignore[arg-type]
                rule_name=c.rule, message=c.message, suggestion=None,
            )
            _, downgraded = downgrade_unresolved_symbols(
                (probe,), head or {}, base or {}, cross or {},
            )
            if not downgraded:
                _, downgraded = downgrade_absent_names((probe,), head or {})
            if not downgraded:
                _, downgraded = downgrade_absent_handlers((probe,), head or {})
        except Exception as e:  # noqa: BLE001 - re-verification never aborts a review
            log.warning("elder_carry_reverify_failed", extra={"kind": type(e).__name__})
            continue
        if downgraded:
            log.info(
                "elder_carry_reverified_unresolved",
                extra={"path": c.path, "line": c.line, "rule": c.rule,
                       "names": list(downgraded[0].names)},
            )
            out[i] = replace(c, severity="low", reverified=downgraded[0].names)
    return tuple(out)


def list_threads(
    installation_id: int, owner: str, repo: str, pull_number: int,
) -> list[dict] | None:
    """The PR's review threads, or None (logged) when listing fails."""
    try:
        return with_install_token_retry(
            installation_id,
            lambda tok: _fetch_threads(tok, owner, repo, pull_number),
        )
    except Exception as e:  # noqa: BLE001 - fail open: publish as before
        log.warning(
            "elder_carry_forward_failed",
            extra={"pr": f"{owner}/{repo}#{pull_number}", "kind": type(e).__name__},
        )
        return None


_KNOWN_SECURITY_RULES = frozenset({
    # SAST vulnerability classes and scanners
    "cleartext-secret-log",
    "command-injection",
    "env-file-static-delimiter-injection",
    "exposed-secret",
    "hardcoded-credential",
    "iac-misconfig",
    "lint-security",
    "path-traversal",
    "removed-verification-layer",
    "secret-in-log-or-trace",
    "sql-injection",
    "ssrf",
    "template-injection",
    "tls-verification-disabled",
    "unsafe-deserialization",
    "unvalidated-external-input",
    "weak-crypto",
    "xxe",
    # Specific rule IDs
    "gha-run-untrusted-interpolation",
    "gha-run-block-untrusted-interpolation",
    "ansible-tls-verification-disabled",
    "ansible-shell-interpolates-variable",
    "sql-injection-concat",
})


def _is_security_or_sast(finding: Finding) -> bool:
    """True when the finding is in the security category or comes from a SAST rule."""
    if getattr(finding, "category", None) == "security":
        return True
    rule = getattr(finding, "rule_name", "") or ""
    norm = rule.removeprefix("grug-")
    if norm in _KNOWN_SECURITY_RULES or rule in _KNOWN_SECURITY_RULES:
        return True
    return bool("security" in rule or "sast" in rule)


def _thread_resolver_counts(thread: dict, pr_author: str) -> bool:
    """True when the thread was resolved by a valid maintainer (not author, not App).

    A resolve by the PR author or an App must never hide a finding on re-review (#1582).
    A thread with no resolver recorded or an unknown PR author is not counted as a
    maintainer resolve.
    """
    if not _thread_is_resolved(thread) or not pr_author:
        return False
    resolver = thread.get("resolvedBy")
    if not resolver:
        return False
    if _is_pr_author(resolver, pr_author):
        return False
    if _is_app_actor(resolver):
        return False
    return True


def _thread_is_dismissed(thread: dict) -> bool:
    """True when the first comment has been dismissed via living review."""
    first = ((thread.get("comments") or {}).get("nodes") or [{}])[0]
    return living_review.parse_state(first.get("body") or "") == living_review.DISMISSED



def _elder_thread_rule_and_lines(
    thread: dict,
) -> tuple[str, str, tuple[int, ...]] | None:
    """`(rule, path, lines)` of an Elder-initiated thread, regardless of human
    replies: the anchor and every line a grouped thread lists (#2307)."""
    comments = thread.get("comments") or {}
    nodes = comments.get("nodes") or []
    if not nodes:
        return None
    first = nodes[0]
    if not is_grug((first.get("author") or {}).get("login")):
        return None
    rule = parse_rule(first.get("body") or "")
    path = first.get("path")
    line = first.get("line") or first.get("originalLine")
    if not rule or not path or not line:
        return None
    return rule, path, lines_of_thread(first, int(line))


def _earlier_answer(thread: dict) -> str | None:
    """The text of an earlier reply from a person on this thread, if any."""
    nodes = ((thread.get("comments") or {}).get("nodes") or [])
    for c in nodes[1:]:
        login = (c.get("author") or {}).get("login")
        if not is_grug(login) and c.get("body"):
            return str(c["body"]).strip()
    return None


def _with_reraised_explanation(finding: Finding, earlier_answer: str | None) -> Finding:
    """State what changed since the earlier answer (#1457)."""
    if "changed since earlier answer" in finding.message or "changed since the earlier answer" in finding.message:
        return finding
    if earlier_answer:
        first_line = earlier_answer.splitlines()[0][:100]
        note = (
            f"Re-raised: code changed since earlier answer ({first_line!r}). "
            "The pointed-at code was modified in a later commit."
        )
    else:
        note = (
            "Re-raised: code changed since earlier answer. "
            "The pointed-at code was modified in a later commit."
        )
    return replace(finding, message=f"{finding.message}\n\n{note}")


@dataclass(frozen=True)
class _ThreadBuckets:
    dismissed: list[tuple[str, str, int]]
    resolved_unchanged: list[tuple[str, str, int]]
    resolved_outdated: list[tuple[str, str, int, str | None]]

    @property
    def has_matches(self) -> bool:
        return bool(self.dismissed or self.resolved_unchanged or self.resolved_outdated)


def _partition_threads(threads: list[dict], pr_author: str) -> _ThreadBuckets:
    """Classify threads into dismissed, maintainer-resolved unchanged, and outdated."""
    dismissed: list[tuple[str, str, int]] = []
    resolved_unchanged: list[tuple[str, str, int]] = []
    resolved_outdated: list[tuple[str, str, int, str | None]] = []

    for t in threads:
        owned = _elder_thread_rule_and_lines(t)
        if owned is None:
            continue
        rule, path, lines = owned

        if _thread_is_dismissed(t):
            dismissed.extend((rule, path, n) for n in lines)
            continue

        if not _thread_resolver_counts(t, pr_author=pr_author):
            continue

        if t.get("isOutdated"):
            answer = _earlier_answer(t)
            resolved_outdated.extend((rule, path, n, answer) for n in lines)
        else:
            resolved_unchanged.extend((rule, path, n) for n in lines)

    return _ThreadBuckets(dismissed, resolved_unchanged, resolved_outdated)


def _matches_any(finding: Finding, targets: list[tuple[str, str, int]]) -> bool:
    """True when finding matches any (rule, path, line) within _NEARBY_LINES."""
    return any(
        finding.rule_name == rule and finding.file == path and abs(finding.line - line) <= _NEARBY_LINES
        for rule, path, line in targets
    )


def _filter_one_finding(finding: Finding, buckets: _ThreadBuckets) -> Finding | None:
    """Decide whether to keep, drop, or annotate a finding against thread buckets."""
    if _matches_any(finding, buckets.dismissed):
        return None

    if finding.rule_name == deferred_ruff.RULE or _is_security_or_sast(finding):
        return finding

    if _matches_any(finding, buckets.resolved_unchanged):
        return None

    for rule, path, line, ans in buckets.resolved_outdated:
        if (
            finding.rule_name == rule
            and finding.file == path
            and abs(finding.line - line) <= _NEARBY_LINES
        ):
            return _with_reraised_explanation(finding, ans)

    return finding


def filter_findings_against_resolved_threads(
    findings: tuple[Finding, ...],
    installation_id: int, owner: str, repo: str, pull_number: int,
    *,
    pr_author: str,
    threads: list[dict] | None = None,
) -> tuple[Finding, ...]:
    """Remove findings that match resolved or dismissed Elder threads.

    A finding matches a thread when they share the same rule, file, and
    the finding's line is within `_NEARBY_LINES` of the thread's anchor line
    or of a line a grouped thread lists (#2307).
    This prevents re-raising findings that a human maintainer has already
    addressed, unless the code it points at changed (`thread.isOutdated`): then
    the finding is re-raised and its message explains what changed since the
    earlier answer (#1457).

    A thread resolved by the PR author or an App does not hide a matching
    finding on re-review (#1582). A security or SAST finding is never dropped
    by a thread resolve alone: only code changes or maintainer dismissal
    (living review) can clear it.

    If `threads` is provided, it is used instead of fetching a new listing.
    """
    if threads is None:
        threads = list_threads(installation_id, owner, repo, pull_number)
    if threads is None:
        return findings

    buckets = _partition_threads(threads, pr_author)
    if not buckets.has_matches:
        return findings

    out: list[Finding] = []
    for f in findings:
        kept = _filter_one_finding(f, buckets)
        if kept is not None:
            out.append(kept)
    return tuple(out)


def _reverified_note(c: CarriedFinding) -> str:
    if not c.reverified:
        return ""
    names = ", ".join(f"`{n.replace('`', '')}`" for n in c.reverified)
    return (
        f" (was blocking; re-checked against this head: {names} not found "
        "where it says, so it no longer blocks)"
    )


def _summary_block(carried: tuple[CarriedFinding, ...]) -> str:
    high = sum(1 for c in carried if c.severity in _BLOCKING)
    lines = [
        "## Earlier findings still open",
        "",
        f"{len(carried)} earlier Elder finding(s) still require an answer "
        f"({high} high/critical).",
        "",
    ]
    for c in carried[:MAX_LISTED]:
        where = f"`{c.path.replace('`', '')}:{c.line}`"
        link = f" [thread]({c.url})" if c.url else ""
        unanswered = " (resolved without a reply or code change)" if c.unanswered_resolve else ""
        lines.append(f"- {where} `{c.rule}` {c.severity}{link}{_reverified_note(c)}{unanswered}")
    if len(carried) > MAX_LISTED:
        lines.append(f"- ... and {len(carried) - MAX_LISTED} more")
    return "\n".join(lines)


def review_note(carried: tuple[CarriedFinding, ...]) -> str:
    """The review-body paragraph naming carried findings that request changes,
    or "" (#2156). Without it a body-only review read
    "changes requested, 0 finding(s)" with no word on what still blocks."""
    blocking = [c for c in carried if c.blocking]
    if not blocking:
        return ""
    lines = [
        (
            f"Changes requested for {len(blocking)} earlier finding(s) still "
            "open on code this push did not change. Fix each or answer its "
            "thread with `Fixed in <sha>`, then run `/grug improve` once:"
        ),
        "",
    ]
    for c in blocking[:MAX_LISTED]:
        where = f"`{c.path.replace('`', '')}:{c.line}`"
        link = f" [thread]({c.url})" if c.url else ""
        unanswered = " (resolved without a reply or code change)" if c.unanswered_resolve else ""
        lines.append(f"- {where} `{c.rule}` {c.severity}{link}{unanswered}")
    if len(blocking) > MAX_LISTED:
        lines.append(f"- ... and {len(blocking) - MAX_LISTED} more")
    return "\n".join(lines)


def apply_to_check(
    carried: tuple[CarriedFinding, ...],
    *, conclusion: str, title: str, summary: str, blocking_mode: bool,
) -> tuple[str, str, str]:
    """Fold carried findings into the check's `(conclusion, title, summary)`.

    A carried high/critical finding or an unanswered author/App resolve
    in blocking mode turns a non-failing conclusion into `failure`.
    Advisory mode keeps the conclusion `_publish_shape` chose.
    """
    if not carried:
        return conclusion, title, summary
    high = sum(1 for c in carried if c.severity in _BLOCKING)
    note = f"{len(carried)} earlier finding(s) still open ({high} high/critical)"
    if _CLEAR_TITLE_RE.search(title):
        title = _CLEAR_TITLE_RE.sub(f"Elder: {note}", title)
    else:
        title = f"{title}; {note}"
    summary = f"{summary}\n\n{_summary_block(carried)}"
    if blocking_mode and any(c.blocking for c in carried) and conclusion != "failure":
        conclusion = "failure"
    return conclusion, title, summary
