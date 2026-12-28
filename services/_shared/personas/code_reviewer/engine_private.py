"""The `engine:private` marker read behind Elder's review dispatch (box 3 of
quadseven/infra#7557, leak-guard-allow: the fleet tracker for this repo's work).

A pull request that carries the `engine:private` label itself — or whose
linked ticket, or that ticket's parent epic, carries it — is private work:
Elder reviews it on the Spark arms only and never calls a cloud model.
Nothing in grug read a label before this module; `model_family.py` compares
families only after a review ran.

The read semantics are copied from the merged fleet side (the pick gate in
the fleet's crusher wrapper): every GitHub read is retried twice with a
short backoff (2s then 5s) before it counts as failed, and the third
failure fails closed — an unreadable ticket chain marks the PR private, so
the review stays on the Sparks rather than risk a cloud call on work that
might be marked.

Cross-repo refs (a grug PR linking its tracker ticket) are read with the
PR's own installation token: the App is installed across the same account,
and a token that cannot read the ticket fails closed like any other
unreadable chain.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable, Sequence
from typing import Any

from personas.code_reviewer.linked_issue import linked_issue_numbers
from personas.tpm.dor_checks import IssueFacts
from personas.tpm.ticket_compliance import strip_code_spans

log = logging.getLogger(
    f"{os.getenv('DD_SERVICE', 'grug')}.persona.code_reviewer.engine_private",
)

ENGINE_PRIVATE_LABEL = "engine:private"


def engine_private_labels(pr: dict[str, Any]) -> list[dict[str, str]]:
    """The `labels` a queued job keeps of a pull request: this one, if set."""
    names = {
        str(label.get("name") or "").strip().lower()
        for label in (pr.get("labels") or []) if isinstance(label, dict)
    }
    return [{"name": ENGINE_PRIVATE_LABEL}] if ENGINE_PRIVATE_LABEL in names else []


# One review reads at most this many linked tickets, each with at most two
# reads (the ticket and its parent), so a long ref list cannot drain the
# App's GitHub rate limit. Same bound as linked_issue.MAX_LINKED_ISSUES.
# A bound on READS is not a bound on the label's reach: refs past this
# bound go unread, and unread is not proven unmarked, so `pr_is_engine_
# private` fails closed when the ref count passes it.
MAX_LINKED_TICKETS = 3

# Copied from the fleet side: try, wait 2s, try, wait 5s, try; the third
# failure counts. A test patches `_sleep` to keep this instantaneous.
_READ_BACKOFFS_S: tuple[float | None, ...] = (None, 2.0, 5.0)
_sleep: Callable[[float], None] = time.sleep

# Owner and repository names are bounded as GitHub bounds them (the same
# shape as merge_hold's ref pattern), so a long run of name characters
# cannot make each start position rescan the run. Bare `name#N` refs name
# no owner, so they cannot be fetched and are not linked tickets here.
_CROSS_REPO_REF_RE = re.compile(
    r"\b(?:closes?|fixes?|resolves?|refs?|relates\s+to|part\s+of)\s+"
    r"([\w-][\w.-]{0,38})/([\w-][\w.-]{0,99})#(\d{1,9})\b",
    re.IGNORECASE,
)

# (owner, repo, number) -> the ticket's facts, read with a token already in
# hand. Dispatch builds one per review run; see `build_facts_fetcher`.
FactsFetcher = Callable[[str, str, int], IssueFacts]


def marked_ticket_refs(
    pr_body: str, *, owner: str, repo: str,
) -> tuple[tuple[str, str, int], ...]:
    """The tickets a PR links, in Chief's order (closing keywords first,
    then `Refs`/`Part of`), same-repo before cross-repo, deduped — not
    truncated: a ref dropped before its read is a label that cannot mark
    the PR, so the overflow decision belongs to `pr_is_engine_private`,
    which fails closed past the read bound. Text in code spans does not
    count."""
    body = pr_body or ""
    refs: dict[tuple[str, str, int], None] = {}
    for number in linked_issue_numbers(body, owner=owner, repo=repo, limit=None):
        refs.setdefault((owner, repo, number), None)
    clean_body = strip_code_spans(body)
    for match in _CROSS_REPO_REF_RE.finditer(clean_body):
        ref_owner, ref_repo, number = (
            match.group(1), match.group(2), int(match.group(3)),
        )
        if (
            ref_owner.casefold() == owner.casefold()
            and ref_repo.casefold() == repo.casefold()
        ):
            continue  # same repo, already counted above
        refs.setdefault((ref_owner, ref_repo, number), None)
    return tuple(refs)


def read_facts(
    fetch_facts: FactsFetcher, owner: str, repo: str, number: int,
) -> IssueFacts | None:
    """One ticket's facts, retried like the fleet side reads its labels:
    three tries with a short backoff between, then None. None is the
    caller's fail-closed signal, never a clean "no parent" — `issue_facts`
    answers a parentless ticket in band."""
    for wait in _READ_BACKOFFS_S:
        if wait:
            _sleep(wait)
        try:
            return fetch_facts(owner, repo, number)
        except Exception as e:  # noqa: BLE001 - every failure retries, then fails closed
            log.info(
                "engine_private_read_failed",
                extra={
                    "ticket": f"{owner}/{repo}#{number}",
                    "attempt": _READ_BACKOFFS_S.index(wait) + 1,
                    "kind": type(e).__name__,
                },
            )
    return None


def _carries_marker(facts: IssueFacts) -> bool:
    return ENGINE_PRIVATE_LABEL in {name for name in facts.labels}


def chain_marked(refs: tuple[tuple[str, str, int], ...], fetch_facts: FactsFetcher) -> bool:
    """Whether any linked ticket — or its parent epic — carries the label.
    An unreadable ticket or an unreadable parent is a mark: the chain is
    not proven unmarked, and private work never risks a cloud call."""
    for owner, repo, number in refs:
        facts = read_facts(fetch_facts, owner, repo, number)
        if facts is None:
            log.warning(
                "engine_private_fail_closed",
                extra={"ticket": f"{owner}/{repo}#{number}"},
            )
            return True
        if _carries_marker(facts):
            return True
        parent = facts.parent_number
        if parent:
            # The epic can be in another repository, where the same number
            # here is a different issue or none. Unnamed is unreadable.
            epic_owner, _, epic_repo = facts.parent_repo.partition("/")
            parent_facts = (
                read_facts(fetch_facts, epic_owner, epic_repo, parent)
                if epic_repo else None
            )
            if parent_facts is None:
                log.warning(
                    "engine_private_fail_closed",
                    extra={
                        "ticket": f"{facts.parent_repo or 'unknown'}#{parent} (parent)",
                    },
                )
                return True
            if _carries_marker(parent_facts):
                return True
    return False


def pr_is_engine_private(
    pr_body: str, *, fetch_facts: FactsFetcher, owner: str, repo: str,
    pr_labels: Sequence[str] = (),
) -> bool:
    """Whether this PR's review must stay on the Spark arms: the label on
    the PR itself, on a linked ticket, or on that ticket's parent epic; a
    chain that cannot be read; or a ticket list too long to read in full
    (the read bound cannot become a cap on the label's reach). The PR's own
    labels are checked first, before any GitHub read, so the label alone
    marks a PR that links no ticket. A PR with no marker anywhere is not
    marked by this rule."""
    if ENGINE_PRIVATE_LABEL in set(pr_labels or ()):
        return True
    refs = marked_ticket_refs(pr_body, owner=owner, repo=repo)
    if len(refs) > MAX_LINKED_TICKETS:
        log.warning(
            "engine_private_overflow_fail_closed",
            extra={"refs": len(refs), "cap": MAX_LINKED_TICKETS},
        )
        return True
    if not refs:
        return False
    return chain_marked(refs, fetch_facts)


def pull_request_is_private(
    pr: dict[str, Any], *, installation_id: int, owner: str, repo: str,
) -> bool:
    """`pr_is_engine_private` for a payload's `pull_request`."""
    return pr_is_engine_private(
        str(pr.get("body") or ""), owner=owner, repo=repo,
        fetch_facts=build_facts_fetcher(installation_id=installation_id),
        pr_labels=[label["name"] for label in engine_private_labels(pr)],
    )


def build_facts_fetcher(*, installation_id: int) -> FactsFetcher:
    """Return an `(owner, repo, number) -> IssueFacts` callable reading
    through this PR's installation token. The builder pattern follows
    `issue_fetcher`: imports stay inside the builder so the dispatch path
    pays their cost only when it runs, and one facts fetcher per repository
    is built on first use."""
    fetchers: dict[tuple[str, str], Callable[[int], IssueFacts]] = {}

    def _fetch(owner: str, repo: str, number: int) -> IssueFacts:
        key = (owner.casefold(), repo.casefold())
        fetch_one = fetchers.get(key)
        if fetch_one is None:
            from personas.tpm.issue_fetcher import build_issue_facts_fetcher

            fetch_one = build_issue_facts_fetcher(
                installation_id=installation_id, owner=owner, repo=repo,
            )
            fetchers[key] = fetch_one
        return fetch_one(number)

    return _fetch
