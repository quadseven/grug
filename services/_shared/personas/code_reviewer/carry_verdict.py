"""Carry Elder's passing verdict to a new head whose own diff is unchanged.

GitHub's update-branch and a stack's cascade rebase make new heads that
leave the PR's own diff (merge base to head) as it was. The merge gate
wants `Grug - Elder` success on the exact head, so each such head used to
wait for a full model review of code Elder had already passed (#1648).
The Living Hunt delta does not help: a merge-from-base range holds a
merge commit and a rebase rewrites history, so both fall back to a full
review of the PR's diff (review_publish, #845 and #1092).

On a re-review, Elder reads the record of the last head it finished with
(`ELDER#LAST`), which now also holds a patch-id of that head's PR diff and
an id of the review context (mode, title, body, labels, author family and
the base repo's `.grug.yaml`). It carries only when
every one of these holds:

  - that head's newest `Grug - Elder` run from this app completed
    `success` (read live from GitHub, so a later deep append's failure
    or a degraded run is never carried);
  - the new head's PR diff, read against the PR's own base ref (another
    PR's branch for a stacked PR), has the same patch-id; or (#2146) the
    diff has the same change-id (the same files, sections and changed
    lines, with only context lines from the base differing: main gained
    lines next to a line the PR added, so the strict patch-id moved) and
    the new head is a clean merge of a base commit into that head
    (`_merged_from`);
  - the review context is unchanged;
  - the review threads can be listed, so carry-forward still applies.

Then Elder posts the check with "carried from <sha>: diff unchanged", no
model call and no inline review. Anything else, including any read that
fails, returns None and the caller runs the normal review.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from activity_log import record_check_verdict
from github_app_auth import get_app_id, with_install_token_retry
from github_checks_client import CheckRunResult, list_check_runs_for_ref, post_check_run
from github_reviews_client import list_reviews
from personas.code_reviewer import carry_forward
from personas.code_reviewer.elder_review import check_review_job_cancelled
from personas.code_reviewer.review_timing import ReviewTiming
from personas.code_reviewer.thread_resolver import MAX_LISTED_THREADS, is_grug, verify_outdated_threads
from personas.tribe import CHECK_ELDER

log = logging.getLogger(
    f"{os.getenv('DD_SERVICE', 'grug')}.persona.code_reviewer.carry_verdict"
)

# Production reviews arrive from the durable queue as "review"; a raw
# webhook push is "synchronize". A "rerun" is idempotent only on the exact
# approved head with unchanged patch and context and no open carried
# thread (#2266); anything unproven reviews normally.
CARRY_ACTIONS = frozenset({"synchronize", "review"})

_ELDER_REVIEW_TAG = "<!-- grug:review persona=elder -->"

_HUNK_HEADER_RE = re.compile(r"^@@ [^@]* @@")
_BINARY_MARKERS = ("Binary files ", "GIT binary patch")


def patch_id(diff_text: str) -> str:
    """A patch-id of a unified diff, stable across line-number shifts.

    Every line is hashed byte for byte, whitespace included, since an
    indent can move a statement in or out of a block. Only `index` lines
    (blob ids change with the base) and the hunk line numbers are dropped;
    the hunk's section heading and its context lines stay, so lines moved
    under another function do not match. "" for a diff with no change, and
    for one with a binary file, whose content the diff text does not show."""
    lines: list[str] = []
    changed = False
    for raw in diff_text.splitlines():
        if raw.startswith(_BINARY_MARKERS):
            return ""
        if raw.startswith("index "):
            continue
        header = _HUNK_HEADER_RE.match(raw)
        if header:
            lines.append("@@" + raw[header.end():])
            continue
        if raw.startswith(("+", "-")) and not raw.startswith(("+++ ", "--- ")):
            changed = True
        elif raw.startswith(("rename from ", "deleted file", "new file", "old mode")):
            changed = True
        lines.append(raw)
    if not changed:
        return ""
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def change_id(diff_text: str) -> str:
    """The patch-id with each run of context lines reduced to one placeholder
    (#2146).

    A merge from the base can change a context line next to the PR's own
    change without touching the change. Every changed line, file header and
    hunk section heading still counts, and the placeholder keeps where one
    block of changes ends and the next begins, so a changed line, a file
    added to the PR, two blocks joined or split, or a change now under
    another function gives another id. On its own this does not see a PR's
    line moved among unchanged lines, so it carries only across a merge
    `_merged_from` proves clean."""
    lines: list[str] = []
    for raw in diff_text.splitlines():
        if raw.startswith(" "):
            if lines and lines[-1] == " ":
                continue
            raw = " "
        lines.append(raw)
    return patch_id("\n".join(lines))


@dataclass(frozen=True)
class DiffIds:
    """The two ids of one PR diff: strict patch-id and change-id."""

    patch: str = ""
    change: str = ""

    @classmethod
    def of(cls, diff_text: str) -> DiffIds:
        patch = patch_id(diff_text)
        return cls(patch, change_id(diff_text)) if patch else cls()


def carried_note(prior: str) -> str:
    """The line the carried approval adds, naming the head it came from."""
    return (
        f"Approval carried from `{prior}`: this head's own changes match "
        "that approved head, so no new model review ran."
    )


def context_id(*parts: str) -> str:
    """An id of the other review inputs: any change re-reviews."""
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


# The thread listing stops at this many threads. A listing that reached it may have lost
# threads, so it has no digest and an unchanged head is reviewed again.
MAX_DIGEST_THREADS = MAX_LISTED_THREADS


def thread_digest(threads: list[dict]) -> str:
    """A digest of the PR's review threads: the thread state an unchanged head
    stores with its verdict (#2268). A reply, a resolution, an outdated
    thread or a new thread each gives another digest.

    The result is a fixed 64-character hash, hashed one thread at a time so
    the whole listing is never serialized at once. A listing at the cap
    (`MAX_DIGEST_THREADS`) is incomplete and gives "" (no digest stored,
    none trusted)."""
    if len(threads) >= MAX_DIGEST_THREADS:
        return ""
    digest = hashlib.sha256()
    for thread in sorted(threads, key=lambda t: str(t.get("id") or "")):
        digest.update(json.dumps(thread, sort_keys=True, default=str).encode())
        digest.update(b"\0")
    return digest.hexdigest()


@dataclass(frozen=True)
class CarryRequest:
    """One review request, as dispatch_code_review sees it."""

    action: str
    installation_id: int
    owner: str
    repo_name: str
    pull_number: int
    head_sha: str
    blocking: bool
    title: str
    body: str
    labels: frozenset[str] = frozenset()
    author_family: str = ""
    # The base repo's loaded `.grug.yaml`, as its frozen dataclass repr.
    config: str = ""
    # The PR's base commit, which a carried base merge must come from.
    base_sha: str = ""
    # The app's own pull request: it never gets an approval.
    own_pr: bool = False

    @property
    def pr(self) -> str:
        return f"{self.owner}/{self.repo_name}#{self.pull_number}"

    @property
    def context(self) -> str:
        return context_id(
            "blocking" if self.blocking else "advisory", self.title, self.body,
            ",".join(sorted(self.labels)), self.author_family, self.config,
        )


def _read_record(req: CarryRequest) -> dict[str, str] | None:
    try:
        from adapters.install_store import get_elder_carry_record

        return get_elder_carry_record(
            install_id=req.installation_id,
            repo=f"{req.owner}/{req.repo_name}",
            pr_number=req.pull_number,
        )
    except Exception as e:  # noqa: BLE001 - no record means a normal review
        log.warning("elder_carry_record_read_failed", extra={"pr": req.pr, "kind": type(e).__name__})
        return None


def _passed_on(req: CarryRequest, sha: str) -> bool:
    """Whether `sha`'s newest Elder run from this app completed `success`."""
    try:
        own_app_id = str(get_app_id() or "")
        runs = with_install_token_retry(
            req.installation_id,
            lambda token: list_check_runs_for_ref(token, req.owner, req.repo_name, sha),
        )
    except Exception as e:  # noqa: BLE001 - unproven verdict means a normal review
        log.warning("elder_carry_prior_check_failed", extra={"pr": req.pr, "kind": type(e).__name__})
        return False
    own = [
        run for run in runs or ()
        if isinstance(run, dict)
        and run.get("name") == CHECK_ELDER
        and own_app_id
        and str((run.get("app") or {}).get("id")) == own_app_id
    ]
    return bool(own) and all(
        run.get("status") == "completed" and run.get("conclusion") == "success"
        for run in own
    )


_JSON = "application/vnd.github+json"
_DIFF_MEDIA = "application/vnd.github.diff"


def _github_get(req: CarryRequest, path: str, accept: str) -> Any:
    """GET a path under the PR's repo: parsed JSON, or the text of a diff."""
    url = (
        f"https://api.github.com/repos/{quote(req.owner, safe='')}/"
        f"{quote(req.repo_name, safe='')}/{path}"
    )

    def _get(token: str) -> Any:
        resp = httpx.get(url, headers={
            "Authorization": f"Bearer {token}",
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
        }, timeout=30.0)
        resp.raise_for_status()
        return resp.json() if accept == _JSON else resp.text

    return with_install_token_retry(req.installation_id, _get)


def _compare(req: CarryRequest, start: str, end: str, accept: str) -> Any:
    return _github_get(
        req, f"compare/{quote(start, safe='')}...{quote(end, safe='')}", accept,
    )


def _merged_from(req: CarryRequest, prior: str) -> bool:
    """Whether the new head is a clean merge of the base into `prior`.

    A same change-id alone does not bind a PR file's content: a crafted
    merge could move a PR line among unchanged lines. So the head must be a
    two-parent merge of `prior` and a commit on the PR's base (the base head
    or an ancestor of it), and what the merge changed on top of `prior`
    must be exactly what that base commit brought since it and `prior`
    forked. Then the head is `prior` plus the base's own changes, which the
    base already holds. Any read that fails, or a binary or empty diff the
    ids cannot compare, means a normal review."""
    try:
        commit = _github_get(req, f"commits/{quote(req.head_sha, safe='')}", _JSON)
        parents = tuple(str(parent["sha"]) for parent in commit["parents"])
        if len(parents) != 2 or prior not in parents or not req.base_sha:
            return False
        other = parents[1] if parents[0] == prior else parents[0]
        on_base = _compare(req, other, req.base_sha, _JSON)
        if on_base.get("status") not in ("identical", "ahead") or on_base.get("behind_by"):
            log.info("elder_carry_merge_not_from_base", extra={"pr": req.pr})
            return False
        merged = change_id(_compare(req, prior, req.head_sha, _DIFF_MEDIA))
        brought = change_id(_compare(req, prior, other, _DIFF_MEDIA))
    except Exception as e:  # noqa: BLE001 - an unproven merge means a normal review
        log.warning("elder_carry_merge_check_failed", extra={"pr": req.pr, "kind": type(e).__name__})
        return False
    if not merged or merged != brought:
        log.info("elder_carry_merge_not_clean", extra={"pr": req.pr})
        return False
    return True


@dataclass(frozen=True)
class _Carried:
    prior: str
    ids: DiffIds
    line: str
    same_head: bool = False
    # The thread digest stored with the passed head ("" for a record from
    # before #2268, which a same-head answer never trusts).
    thread_state: str = ""


def _carried_from(req: CarryRequest, fetch_pr_diff: Callable[[], str]) -> _Carried | None:
    """The prior head and the new diff's ids when the prior verdict carries."""
    if req.action not in CARRY_ACTIONS | {"rerun"}:
        return None
    record = _read_record(req)
    if not record:
        return None
    prior, stored = record.get("head_sha", ""), record.get("patch_id", "")
    stored_threads = record.get("thread_state", "")
    same_head = req.action == "rerun"
    if not prior or not stored or (prior == req.head_sha) != same_head:
        return None
    if record.get("context_id", "") != req.context:
        log.info("elder_carry_context_changed", extra={"pr": req.pr})
        return None
    if not _passed_on(req, prior):
        return None
    try:
        current = DiffIds.of(fetch_pr_diff())
    except Exception as e:  # noqa: BLE001 - unreadable diff means a normal review
        log.warning("elder_carry_diff_failed", extra={"pr": req.pr, "kind": type(e).__name__})
        return None
    if current.patch == stored:
        return _Carried(prior, current, f"carried from {prior[:12]}: diff unchanged",
                        same_head=same_head, thread_state=stored_threads)
    if same_head:
        return None
    stored_change = record.get("change_id", "")
    if stored_change and current.change == stored_change and _merged_from(req, prior):
        log.info("elder_carry_base_merge", extra={"pr": req.pr, "prior": prior[:8]})
        return _Carried(
            prior, current, f"carried from {prior[:12]}: base merge, changes unchanged",
        )
    log.info("elder_carry_diff_changed", extra={"pr": req.pr, "prior": prior[:8]})
    return None


def passed_diff_id(
    conclusion: str, *, full_diff: str | None, fetch_pr_diff: Callable[[], str],
    vouched: bool = True,
) -> DiffIds:
    """The diff ids to store beside a finished head: none unless it passed
    and Elder could vouch for it.

    A carried pass approves the next head, so a pass Elder did not vouch
    for (an unfinished security pass) stores no id and is never carried.
    `full_diff` is the review's own diff when it read the whole PR; a delta
    review passes None and the PR diff is read once. A failed read stores
    no id, so the next head reviews normally."""
    if conclusion != "success" or not vouched:
        return DiffIds()
    try:
        return DiffIds.of(full_diff if full_diff is not None else fetch_pr_diff())
    except Exception as e:  # noqa: BLE001 - no id only costs a later carry
        log.warning("elder_carry_patch_id_failed", extra={"kind": type(e).__name__})
        return DiffIds()


def store_record(req: CarryRequest, *, ids: DiffIds) -> None:
    """Move the Living Hunt baseline to this head, with its diff and context ids."""
    from adapters.install_store import put_elder_last_reviewed

    # The thread state a same-head answer later compares against (#2268).
    # A failed listing stores none, so the next repeat reviews.
    threads = carry_forward.list_threads(
        req.installation_id, req.owner, req.repo_name, req.pull_number,
    ) if ids.patch else None
    put_elder_last_reviewed(
        install_id=req.installation_id,
        repo=f"{req.owner}/{req.repo_name}",
        pr_number=req.pull_number,
        head_sha=req.head_sha,
        patch_id=ids.patch,
        context_id=req.context if ids.patch else "",
        change_id=ids.change,
        thread_state=thread_digest(threads) if threads is not None else "",
    )


_DIFF_PATH_RE = re.compile(r"^\+\+\+ b/(.+?)\s*$", re.MULTILINE)


def _reverified(
    req: CarryRequest, selected: tuple[carry_forward.CarriedFinding, ...],
    fetch_pr_diff: Callable[[], str],
) -> tuple[carry_forward.CarriedFinding, ...]:
    """The carried findings with each blocking one checked again against this
    head (grug#2179): a finding naming code that resolves nowhere in the PR's
    changed files or its own anchored file carries as a note, so a phantom
    thread posted before the unresolved-symbol guard stops holding a carried
    head at failure. Reads nothing unless a blocking finding is carried; a
    failed read keeps the finding blocking."""
    if not any(c.blocking for c in selected):
        return selected
    head: dict[str, str] = {}
    try:
        from personas import review_publish

        changed = tuple(dict.fromkeys(_DIFF_PATH_RE.findall(fetch_pr_diff())))
        head = with_install_token_retry(
            req.installation_id,
            lambda token: review_publish.fetch_file_contents(
                token, req.owner, req.repo_name, changed, req.head_sha,
            ),
        )
    except Exception as e:  # noqa: BLE001 - less evidence only keeps findings blocking
        log.warning("elder_carry_reverify_read_failed", extra={"pr": req.pr, "kind": type(e).__name__})
    head = carry_forward.head_with_anchors(
        selected, head, installation_id=req.installation_id, owner=req.owner,
        repo=req.repo_name, head_sha=req.head_sha,
    )
    return carry_forward.reverify_carried(selected, head, None, None)


def approval_owed(req: CarryRequest) -> bool:
    """Whether this passed head has no live approval by Elder: held back,
    withdrawn or never given. "Already reviewed" would leave it so, and the
    review runs instead. Reviews that cannot be read count as owed. The app
    never approves its own pull request, so nothing is owed there."""
    if req.own_pr:
        return False
    try:
        reviews = with_install_token_retry(
            req.installation_id,
            lambda token: list_reviews(token, req.owner, req.repo_name, pull_number=req.pull_number),
        )
    except Exception as e:  # noqa: BLE001 - unproven means a normal review
        log.warning("elder_same_head_reviews_unread", extra={"pr": req.pr, "kind": type(e).__name__})
        return True
    return not any(
        review.get("state") == "APPROVED"
        and review.get("commit_id") == req.head_sha
        and _ELDER_REVIEW_TAG in str(review.get("body") or "")
        and is_grug((review.get("user") or {}).get("login"))
        for review in reviews or ()
    )


def _same_head_answer(req: CarryRequest, carried: _Carried) -> dict[str, Any] | None:
    """The structured already-reviewed answer for an unchanged head, or None
    so the review runs (#2268).

    The thread state must be the one stored with the passed head: no open
    carried thread and a digest equal to the stored one. A thread that was
    resolved, replied to or added since the pass reviews again. So does a
    head on which no approval by Elder stands (`approval_owed`), a
    thread listing that fails, and a record with no digest (written before
    #2268)."""
    if approval_owed(req):
        log.info("elder_already_reviewed_approval_owed", extra={"pr": req.pr, "head": req.head_sha[:8]})
        return None
    threads = carry_forward.list_threads(
        req.installation_id, req.owner, req.repo_name, req.pull_number,
    )
    if threads is None or not carried.thread_state:
        return None
    threads = verify_outdated_threads(req.installation_id, req.owner, req.repo_name, req.head_sha, threads)
    if carry_forward.select_carried(threads, ()) or thread_digest(threads) != carried.thread_state:
        log.info("elder_already_reviewed_threads_changed", extra={"pr": req.pr, "head": req.head_sha[:8]})
        return None
    log.info("elder_already_reviewed", extra={"pr": req.pr, "head": req.head_sha[:8]})
    return {"persona": "code_reviewer", "result": "pass",
            "carried_from": carried.prior, "already_reviewed": True}


def already_reviewed(req: CarryRequest, *, fetch_pr_diff: Callable[[], str]) -> dict[str, Any] | None:
    """The answer to `/grug improve` on the PR's current head, before it is
    queued (#2268): the structured already-reviewed result when that head is
    one Elder passed unchanged, else None so the command enqueues as before.

    Read-only: it publishes no check and stores nothing. The same checks
    run again after dequeue (`carry_if_unchanged`), so a head that changed
    between the two is reviewed there."""
    if req.action != "rerun":
        return None
    carried = _carried_from(req, fetch_pr_diff)
    if carried is None or not carried.same_head:
        return None
    return _same_head_answer(req, carried)


def carry_if_unchanged(
    req: CarryRequest, *, fetch_pr_diff: Callable[[], str], timing: ReviewTiming,
) -> dict[str, Any] | None:
    """Publish the carried check and return the dispatch result, or None.

    None means the caller runs the normal review. A check publish failure
    returns `publish_failed`, so the durable consumer redrives. The result
    carries the published check's `check_id` so the caller can approve the
    head as this run's own word."""
    carried = _carried_from(req, fetch_pr_diff)
    if carried is None:
        return None
    if carried.same_head:
        return _same_head_answer(req, carried)
    prior, line = carried.prior, carried.line
    threads = carry_forward.list_threads(
        req.installation_id, req.owner, req.repo_name, req.pull_number,
    )
    if threads is None:
        return None
    threads = verify_outdated_threads(req.installation_id, req.owner, req.repo_name, req.head_sha, threads)
    selected = carry_forward.select_carried(threads, ())
    if any(finding.unanswered_resolve for finding in selected):
        return None  # A fresh review must account for the unresolved finding.
    selected = _reverified(req, selected, fetch_pr_diff)
    timing.advance("post")
    conclusion, title, summary = carry_forward.apply_to_check(
        selected,
        conclusion="success",
        title=f"Elder clear - {line}",
        summary=(
            f"{line}.\n\nThis head's own changes (merge base to head) match "
            f"`{prior[:12]}`, which Elder passed, so that "
            "verdict stands without a new model review."
        ),
        blocking_mode=req.blocking,
    )
    result = CheckRunResult(
        name=CHECK_ELDER, head_sha=req.head_sha, status="completed",
        conclusion=conclusion, title=title, summary=summary,
    )
    check_review_job_cancelled()
    try:
        response = with_install_token_retry(
            req.installation_id,
            lambda token: post_check_run(
                token, req.owner, req.repo_name,
                result,
                external_id=f"grug-cr:{req.pr}:{req.head_sha}",
            ),
        )
        timing.record_check(result, response)
    except (httpx.HTTPStatusError, httpx.RequestError) as e:
        log.error("elder_carry_publish_failed", extra={"pr": req.pr, "kind": type(e).__name__})
        return {"persona": "code_reviewer", "result": "publish_failed"}
    try:
        record_check_verdict(
            install_id=req.installation_id, persona_key="code_reviewer",
            repo=f"{req.owner}/{req.repo_name}", pr_number=req.pull_number,
            head_sha=req.head_sha, conclusion=conclusion, summary=title,
            findings_count=0, blocking=req.blocking,
        )
        if conclusion == "success":
            store_record(req, ids=carried.ids)
    except Exception as e:  # noqa: BLE001 - memory never changes the published check
        log.warning("elder_carry_record_failed", extra={"pr": req.pr, "kind": type(e).__name__})
    log.info("elder_verdict_carried", extra={"pr": req.pr, "from": prior[:8], "conclusion": conclusion})
    result = "pass" if conclusion == "success" else "fail"
    out: dict[str, Any] = {"persona": "code_reviewer", "result": result, "carried_from": prior}
    check_id = (response or {}).get("id") if isinstance(response, dict) else None
    if check_id is not None:
        out["check_id"] = check_id
    return out
