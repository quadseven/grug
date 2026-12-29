"""Interactive `/grug` command actions (#528, epic #522).

Executes a parsed GrugCommand after the dispatcher has GATED it (allowlist,
tpm-enabled, author-or-write-collaborator). All actions are default-safe -
they re-review, answer, or post; none mutate code. Idempotent per
comment_id so a re-delivered webhook doesn't double-act.

- improve   -> enqueue an Elder (code_reviewer) re-run via the rerun lane
- test-gaps -> enqueue a Smasher re-run
- ask <q>   -> enqueue LLM Q&A over the PR diff via the rerun lane
- fix       -> enqueue autofix commit action via the rerun lane
- docstrings -> enqueue docstring generation action via the rerun lane
- tests     -> enqueue unit test generation action via the rerun lane
- resume    -> lift Elder's auto-pause and enqueue an Elder re-run (grug#1188)
- review    -> enqueue one Elder re-run; an auto-pause stays
- learnings list  -> list the repo's remembered markings (read-only reply)
- learnings delete <digest>  -> forget one remembered marking by digest
- accept-removal <path>  -> record a trusted maintainer accepting one deleted
  guard path on the current head, then re-run Elder (grug#1405)

grug#1270 - an Elder re-run (a) puts the `grug:reviewing` label on the PR
while it runs and (b) is KEPT (deferred to the GitHub budget's reset)
instead of being dropped when the installation's hourly budget is exhausted.

grug#1430 - a comment-triggered Elder re-run is QUEUED per PR, never
refused or dropped: while a review is in flight the job waits behind it
(the rerun consumer holds it), every command gets its own queue
deduplication id, and an enqueue that fails is answered on the PR.
"""

from __future__ import annotations

import logging
import os
from functools import partial
from urllib.parse import quote as _q

import httpx  # type: ignore

import public_text
from adapters.pg_install_store import _learning_digest  # type: ignore

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.interactive")

_API = "https://api.github.com"
_TIMEOUT = 15.0


def _post_reply(token: str, owner: str, repo: str, pr_number: int, body: str) -> None:
    httpx.post(
        f"{_API}/repos/{_q(owner, safe='')}/{_q(repo, safe='')}/issues/{pr_number}/comments",
        json={"body": public_text.for_post(body, token=token, owner=owner, repo=repo)},
        headers={"Authorization": f"token {token}", "Accept": "application/vnd.github+json"},
        timeout=_TIMEOUT,
    ).raise_for_status()


def _post_reaction(token: str, owner: str, repo: str, comment_id: int, content: str) -> None:
    """Add a reaction to a PR conversation comment. A `/grug` command arrives
    as `issue_comment`, so its reactions live under issues/comments: the
    pulls/comments path is for review comments on a diff and answers 404 for
    this id. GitHub de-duplicates repeated reactions."""
    httpx.post(
        f"{_API}/repos/{_q(owner, safe='')}/{_q(repo, safe='')}/issues/comments/{comment_id}/reactions",
        json={"content": content},
        headers={"Authorization": f"token {token}", "Accept": "application/vnd.github+json"},
        timeout=_TIMEOUT,
    ).raise_for_status()


def _escape_html(s: str) -> str:
    """Escape HTML-significant chars in a displayed learning so a taught
    rule can't break out of the comment markup or inject tags."""
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _reply(token_fn, owner: str, repo: str, pr_number: int, body: str) -> bool:
    """Post one reply. True when the answer landed.

    Best-effort: the command's effect (the enqueue) already happened, so a
    reply GitHub refuses must not raise out of the command. The caller is
    told whether the answer landed, though - a command that was heard and
    never answered must stay answerable (grug#1270)."""
    try:
        token_fn(lambda t: _post_reply(t, owner, repo, pr_number, body))
    except (httpx.HTTPStatusError, httpx.RequestError) as e:
        log.warning("interactive_reply_failed", extra={"kind": type(e).__name__})
        return False
    return True


def _react(token_fn, owner: str, repo: str, comment_id: int, content: str) -> bool:
    """Add a reaction to a comment. True when the reaction landed.

    Best-effort: the command's effect (the enqueue) already happened, so a
    reaction GitHub refuses must not raise out of the command. GitHub
    de-duplicates repeated reactions, so a redelivery is harmless."""
    try:
        token_fn(lambda t: _post_reaction(t, owner, repo, comment_id, content))
    except (httpx.HTTPStatusError, httpx.RequestError) as e:
        log.warning("interactive_reaction_failed", extra={"kind": type(e).__name__})
        return False
    return True


def _elder_review_state(*, token_fn, owner: str, repo: str, head_sha: str) -> str:
    """"running" | "idle" | "unknown" - is Elder reviewing this head right now?

    The Elder CHECK RUN is the source of truth - the same ground truth
    `rerun._elder_check_already_terminal_or_pending` reads. Without this a
    second `/grug improve` queues a SECOND review of the same commit, which
    is how one burst of 14 PRs spent an hour of the installation's GitHub
    budget on 2026-10-18 (grug#1270).

    "unknown" is a real answer, not a failure: the check-run listing could
    not be read. It must not be read as "idle" (that would queue a second
    review of a commit Elder is already on), and it must not be reported as
    "Elder is reviewing" either (it may not be)."""
    if not head_sha:
        # An empty head is not a review that finished: it is a head nobody
        # knows. "idle" would read it as "Elder is not reviewing" and let a
        # second review queue on nothing (grug#1270).
        return "unknown"
    from review_label import elder_check_state  # type: ignore

    try:
        state = token_fn(
            lambda tok: elder_check_state(
                token=tok, owner=owner, repo=repo, head_sha=head_sha,
            )
        )
    except (httpx.HTTPStatusError, httpx.RequestError) as e:
        log.warning(
            "interactive_elder_state_failed",
            extra={"kind": type(e).__name__, "head_sha": head_sha[:8]},
        )
        return "unknown"
    if state == "running":
        return "running"
    if state == "unknown":
        # `elder_check_state` answers "unknown" when GitHub could not be
        # read. That is NOT "idle": queueing a second review of a commit
        # Elder may already be on is the overlap this ticket exists to stop.
        return "unknown"
    return "idle"


def _mark_reviewing(*, token_fn, owner: str, repo: str, pr_number: int) -> bool:
    """Add the `grug:reviewing` label - the visible sign that Elder is
    re-reviewing this PR.

    Best-effort by design: the CHECK RUN is the truth and the label is only
    the sign, so a write GitHub refuses must never fail the command (the
    consumer's sweep clears the label when no review is running). True when
    the PR carries the label afterwards - a refused write is logged as an
    error, because a missing sign and a raised sign must not look alike."""
    from review_label import add_reviewing_label  # type: ignore

    try:
        attached = bool(token_fn(
            lambda tok: add_reviewing_label(
                token=tok, owner=owner, repo=repo, pr_number=pr_number,
            )
        ))
    except (httpx.HTTPStatusError, httpx.RequestError) as e:
        log.warning(
            "interactive_reviewing_label_failed",
            extra={"kind": type(e).__name__, "pr": pr_number},
        )
        return False
    if not attached:
        log.error(
            "interactive_reviewing_label_refused",
            extra={"pr": pr_number, "repo": f"{owner}/{repo}"},
        )
    return attached


def _command_job(comment_id: int, verb: str = "", commented_at: float = 0.0) -> dict:
    """The fields that make a re-run job a COMMAND job (grug#1430).

    `comment_id` gives every command its own FIFO deduplication id, so two
    different `/grug improve` comments are never collapsed into one by
    SQS's 5-minute dedup window, and it tells the rerun consumer that this
    job may wait behind a review in flight and may be coalesced. A comment
    id of 0 (unknown) still queues, just without that identity.

    `/grug review` is the force request (#2268): its job carries `forced`,
    so the review runs on an unchanged approved head too. It counts as
    queued when the comment was written (`commented_at`), so a comment that
    is delivered twice is served by one review."""
    job: dict = {"comment_id": int(comment_id)} if comment_id else {}
    if verb == "review":
        job["forced"] = True
        if comment_id and commented_at > 0:
            job["queued_at"] = float(commented_at)
    return job


def _queued_note(head_sha: str, state: str) -> str:
    """The reply for a command queued while a review may be in flight."""
    if state == "running":
        return (
            f"Elder is already reviewing {head_sha[:8]}. Grug queued this "
            "command: Elder will look again when that review ends."
        )
    return (
        "Grug queued this command. Elder will review this PR once any "
        "review already in flight ends."
    )


def _answer_enqueue_failed(
    *, verb: str, token_fn, owner: str, repo: str, pr_number: int,
) -> dict[str, str]:
    """A command whose job could not be queued is ANSWERED, never dropped in
    silence (grug#1430). The comment stays unclaimed, so a redelivery can
    still queue it."""
    _reply(
        token_fn, owner, repo, pr_number,
        f"Grug could not queue this command. Comment `/grug {verb}` again.",
    )
    return {"status": "skip", "reason": "enqueue_failed", "verb": verb}


def _defer_elder_review(
    *, verb: str, install_id: int, owner: str, repo: str, pr_number: int,
    comment_id: int, token_fn, enqueue, claim, defer_until: float,
    commented_at: float = 0.0,
) -> dict[str, str]:
    """Keep an Elder re-run instead of dropping it.

    The installation's hourly GitHub budget was exhausted, so the review
    cannot run yet. The job goes back on the queue with a `not_before` at
    the budget's reset, and the reply says so: a command dropped with no
    reply looks exactly like a command that worked and did nothing, which
    is how the 2026-10-18 burst lost a dozen re-runs (grug#1270).

    The CLAIM is taken BEFORE the job is queued. A deferred job that sits
    on the queue is a review that WILL run later, so a redelivered comment
    must not queue the same command a second time - two Elder reviews of
    one head is the overlap this ticket exists to stop. A command that
    cannot even be queued is ANSWERED (the reader is told to comment
    again), so it is never dropped without a trace."""
    repo_full = f"{owner}/{repo}"
    if not claim(f"grugcmd:{comment_id}"):
        return {"status": "no_op", "reason": "comment already handled", "verb": verb}
    try:
        enqueue(
            install_id=install_id, repo=repo_full, pr_number=pr_number,
            persona="code_reviewer", not_before=float(defer_until),
            **_command_job(comment_id, verb, commented_at),
        )
    except Exception as e:  # noqa: BLE001 - the queue is the keep-path
        log.error(
            "interactive_defer_enqueue_failed",
            extra={"verb": verb, "kind": type(e).__name__},
            exc_info=True,
        )
        _reply(
            token_fn, owner, repo, pr_number,
            "Grug could not queue the deferred review. Comment "
            f"`/grug {'review' if verb == 'review' else 'improve'}` again.",
        )
        return {"status": "skip", "reason": "defer_enqueue_failed", "verb": verb}
    log.warning(
        "interactive_elder_rerun_deferred",
        extra={
            "verb": verb,
            "repo": repo_full,
            "pr": pr_number,
            "defer_until": int(defer_until),
        },
    )
    _reply(
        token_fn, owner, repo, pr_number,
        "Grug's GitHub budget is spent. Elder will re-review this PR when "
        "the budget resets.",
    )
    return {"status": "deferred", "reason": "github_rate_limited", "verb": verb}


def _already_reviewed_answer(
    *, install_id: int, owner: str, repo: str, pr_number: int, comment_id: int,
    token_fn, claim, head_sha: str,
) -> dict[str, str] | None:
    """Answer a `/grug improve` on a head Elder already passed, unchanged,
    without queueing it (#2268). None means queue the command as before.

    The answer is a `+1` on the comment and the structured result. No
    comment is posted: nothing changed, and every comment emails the operator. The
    reaction is posted before the claim, so a reaction that did not land
    leaves the command answerable on redelivery."""
    from rerun import already_reviewed_before_enqueue  # type: ignore

    try:
        result = already_reviewed_before_enqueue(
            install_id=install_id, owner=owner, repo_name=repo, pr_number=pr_number,
            head_sha=head_sha,
        )
    except Exception as error:  # noqa: BLE001 - an unproven head is queued
        log.warning(
            "interactive_preenqueue_check_failed",
            extra={"repo": f"{owner}/{repo}", "pr": pr_number, "kind": type(error).__name__},
        )
        return None
    if result is None:
        return None
    log.info(
        "interactive_elder_rerun_already_reviewed",
        extra={"repo": f"{owner}/{repo}", "pr": pr_number, "head_sha": head_sha[:8]},
    )
    if not _react(token_fn, owner, repo, comment_id, "+1"):
        return {"status": "skip", "reason": "reaction_failed", "verb": "improve"}
    if not claim(f"grugcmd:{comment_id}"):
        return {"status": "no_op", "reason": "comment already handled", "verb": "improve"}
    return {"status": "no_op", "reason": "already_reviewed", "verb": "improve"}


def _already_reviewing(
    *, verb: str, owner: str, repo: str, pr_number: int, comment_id: int,
    token_fn, claim, head_sha: str, state: str = "running",
) -> dict[str, str]:
    """Answer a second `/grug improve` instead of queueing a second review.

    The reply names the head Elder is already on, so the reader can see
    that the command was heard and deliberately not queued - a silent
    no-op is what made people fire the command again (grug#1270). An
    unreadable check-run listing says exactly that, instead of claiming a
    review that may not be running.

    The answer is posted BEFORE the claim is taken. A claim taken first
    turns a failed reply into a command that was heard and never answered,
    which is the silent drop this ticket exists to stop: the command stays
    answerable until the answer has actually landed."""
    log.info(
        "interactive_elder_rerun_skipped_already_running",
        extra={
            "verb": verb,
            "repo": f"{owner}/{repo}",
            "pr": pr_number,
            "head_sha": head_sha[:8],
            "state": state,
        },
    )
    body = (
        f"Elder is already reviewing {head_sha[:8]}."
        if state == "running"
        else (
            "Grug could not tell whether Elder is already reviewing this "
            "PR, so the re-review was not queued. Comment `/grug improve` "
            "again."
        )
    )
    if not _reply(token_fn, owner, repo, pr_number, body):
        # The answer did not land: leave the command unclaimed so a
        # redelivery can answer it.
        return {"status": "skip", "reason": "reply_failed", "verb": verb}
    if not claim(f"grugcmd:{comment_id}"):
        return {"status": "no_op", "reason": "comment already handled", "verb": verb}
    return {"status": "no_op", "reason": "already_reviewing", "verb": verb}


def _pause_after_wake(
    verb: str, coords: dict, resume, is_paused,
) -> tuple[str, str]:
    """Apply `resume`/`review` to Elder's auto-pause. Returns the pause
    state after the command ("true"/"false"/"unknown") and the reply."""
    if resume is None or is_paused is None:
        from adapters.pg_install_store import (  # type: ignore
            is_elder_paused, resume_elder,
        )
        resume = resume or resume_elder
        is_paused = is_paused or is_elder_paused
    if verb == "resume":
        try:
            was_paused = resume(**coords)
        except Exception as e:  # noqa: BLE001 - the review is enqueued; say the pause may hold
            log.warning("interactive_resume_failed", extra={"kind": type(e).__name__})
            return "unknown", ("Elder is reviewing this PR, but Grug could not lift "
                               "the pause. Comment `/grug resume` again.")
        if was_paused:
            return "false", "Elder awake again. Elder review all that changed since the last look."
        return "false", "Elder was not resting. Elder is reviewing this PR."
    try:
        paused = is_paused(**coords)
    except Exception as e:  # noqa: BLE001 - only the reply wording depends on it
        log.warning("interactive_pause_lookup_failed", extra={"kind": type(e).__name__})
        return "unknown", "Elder is reviewing this PR."
    if paused:
        return "true", ("Elder take one look now, then keep resting. "
                        "Comment `/grug resume` to review every push again.")
    return "false", "Elder is reviewing this PR."


def _wake_elder(
    verb: str, *, install_id: int, owner: str, repo: str, pr_number: int,
    comment_id: int, token_fn, enqueue, claim, resume, is_paused,
    head_sha: str = "", defer_until: float = 0.0, commented_at: float = 0.0,
) -> dict[str, str]:
    """`/grug resume` and `/grug review` (grug#1188): both enqueue an Elder
    review of the current head. For `resume` the consumer scopes it to the
    delta since the last reviewed head, and it lifts the auto-pause.
    `review` is the force request (#2268): it reviews the whole PR diff,
    on an unchanged approved head too, and leaves the pause. The pause is
    touched only after the enqueue and the claim succeed, so a failed
    enqueue leaves the PR exactly as it was."""
    if enqueue is None:
        from rerun import enqueue_rerun  # type: ignore
        enqueue = partial(enqueue_rerun, requested_head_sha=head_sha)
    coords = {"install_id": install_id, "repo": f"{owner}/{repo}", "pr_number": pr_number}
    if defer_until:
        return _defer_elder_review(
            verb=verb, install_id=install_id, owner=owner, repo=repo,
            pr_number=pr_number, comment_id=comment_id, token_fn=token_fn,
            enqueue=enqueue, claim=claim, defer_until=defer_until,
            commented_at=commented_at,
        )
    if not head_sha:
        return _already_reviewing(
            verb=verb, owner=owner, repo=repo, pr_number=pr_number,
            comment_id=comment_id, token_fn=token_fn, claim=claim,
            head_sha=head_sha, state="unknown",
        )
    elder_state = _elder_review_state(
        token_fn=token_fn, owner=owner, repo=repo, head_sha=head_sha,
    )
    try:
        enqueue(
            **coords, persona="code_reviewer",
            **_command_job(comment_id, verb, commented_at),
        )
    except Exception as e:  # noqa: BLE001 - enqueue best-effort; NOT claimed on failure
        log.warning("interactive_enqueue_failed", extra={"verb": verb, "kind": type(e).__name__})
        return _answer_enqueue_failed(
            verb=verb, token_fn=token_fn, owner=owner, repo=repo,
            pr_number=pr_number,
        )
    if not claim(f"grugcmd:{comment_id}"):
        return {"status": "no_op", "reason": "comment already handled", "verb": verb}
    queued = elder_state != "idle"
    if not queued:
        # The sign goes up only on the path that owns the command: a comment
        # that was already handled must not leave a `grug:reviewing` label
        # behind for a review this delivery did not start (grug#1270). A
        # QUEUED command gets its sign from the consumer when it runs.
        _mark_reviewing(
            token_fn=token_fn, owner=owner, repo=repo, pr_number=pr_number,
        )
    paused, note = _pause_after_wake(verb, coords, resume, is_paused)
    if queued:
        note = f"{_queued_note(head_sha, elder_state)} {note}"
    try:
        token_fn(lambda t: _post_reply(t, owner, repo, pr_number, f"{note} So speaks Grug."))
    except Exception as e:  # noqa: BLE001 - the review is enqueued; the ack reply is cosmetic
        log.warning("interactive_ack_failed", extra={"verb": verb, "kind": type(e).__name__})
    result = {"status": "queued" if queued else "dispatched", "verb": verb,
              "persona": "code_reviewer", "paused": paused}
    if queued:
        result["reason"] = "queued_behind_review"
    return result


def _run_persona_rerun(
    verb: str, *, install_id: int, owner: str, repo: str, pr_number: int,
    comment_id: int, token_fn, enqueue, claim, head_sha: str = "",
    defer_until: float = 0.0, acknowledge: bool = True,
) -> dict[str, str]:
    """`/grug improve` (Elder) and `/grug test-gaps` (Smasher): enqueue the
    persona's re-run, label it (Elder only), and answer.

    Elder's re-run is the one that must not overlap, must carry the
    `grug:reviewing` label, and must be kept when the installation's GitHub
    budget is spent (grug#1270)."""
    persona = "code_reviewer" if verb == "improve" else "smasher"
    if enqueue is None:
        from rerun import enqueue_rerun  # type: ignore
        enqueue = partial(
            enqueue_rerun, requested_head_sha=head_sha if verb == "improve" else "",
        )
    repo_full = f"{owner}/{repo}"
    elder_state = "idle"
    # The command comment rides the job, so the consumer can swap the eyes
    # below for the outcome (grug#1620); for Elder it is also the command's
    # queue identity (grug#1430).
    extra = _command_job(comment_id)
    if verb == "improve":
        if defer_until:
            return _defer_elder_review(
                verb=verb, install_id=install_id, owner=owner, repo=repo,
                pr_number=pr_number, comment_id=comment_id, token_fn=token_fn,
                enqueue=enqueue, claim=claim, defer_until=defer_until,
            )
        if not head_sha:
            return _already_reviewing(
                verb=verb, owner=owner, repo=repo, pr_number=pr_number,
                comment_id=comment_id, token_fn=token_fn, claim=claim,
                head_sha=head_sha, state="unknown",
            )
        # grug#1430: a review in flight no longer REFUSES the command. The
        # job is queued with its own identity and the rerun consumer holds
        # it until that review ends, so nothing the commenter changed since
        # goes unreviewed.
        elder_state = _elder_review_state(
            token_fn=token_fn, owner=owner, repo=repo, head_sha=head_sha,
        )
        if elder_state == "idle":
            # #2268: an unchanged head Elder passed is answered here, before
            # any job is queued. Any doubt queues the command as before.
            answer = _already_reviewed_answer(
                install_id=install_id, owner=owner, repo=repo, pr_number=pr_number,
                comment_id=comment_id, token_fn=token_fn, claim=claim, head_sha=head_sha,
            )
            if answer is not None:
                return answer
    try:
        enqueue(install_id=install_id, repo=repo_full, pr_number=pr_number,
                persona=persona, **extra)
    except Exception as e:  # noqa: BLE001 - enqueue best-effort; NOT claimed on failure
        log.warning("interactive_enqueue_failed", extra={"verb": verb, "kind": type(e).__name__})
        return _answer_enqueue_failed(
            verb=verb, token_fn=token_fn, owner=owner, repo=repo,
            pr_number=pr_number,
        )
    if not claim(f"grugcmd:{comment_id}"):
        return {"status": "no_op", "reason": "comment already handled", "verb": verb}
    queued = elder_state != "idle"
    if verb == "improve" and not queued:
        # The sign goes up only on the path that owns the command: a
        # comment that was already handled must not leave a
        # `grug:reviewing` label behind for a review this delivery did
        # not start (grug#1270). A QUEUED command gets its sign from the
        # consumer when it runs.
        _mark_reviewing(
            token_fn=token_fn, owner=owner, repo=repo, pr_number=pr_number,
        )
    if queued:
        log.info(
            "interactive_elder_rerun_queued_behind_review",
            extra={"verb": verb, "repo": repo_full, "pr": pr_number,
                   "head_sha": head_sha[:8], "state": elder_state},
        )
    # Comment commands get a reaction; label commands have no comment to react to.
    if acknowledge:
        _react(token_fn, owner, repo, comment_id, "eyes")
    if queued:
        return {"status": "queued", "reason": "queued_behind_review",
                "verb": verb, "persona": persona}
    return {"status": "dispatched", "verb": verb, "persona": persona}


def _enqueue_mutating_action(
    verb: str, *, install_id: int, owner: str, repo: str, pr_number: int,
    comment_id: int, token_fn, enqueue_action, claim, head_sha: str,
    acknowledge: bool = True,
) -> dict[str, str]:
    """Enqueue a mutating slash command (`/grug fix`, `/grug docstrings`,
    `/grug tests`) on the durable rerun queue so the webhook ACKs fast.

    Enqueue happens BEFORE claim so a queue outage leaves `grugcmd:{comment_id}`
    unclaimed and answers with a retry prompt via `_answer_enqueue_failed`
    instead of falling back to inline execution or silently dropping the command.
    """
    if enqueue_action is None:
        from rerun import enqueue_action as _ea  # type: ignore
        enqueue_action = _ea
    repo_full = f"{owner}/{repo}"
    try:
        enqueue_action(
            verb=verb,
            install_id=install_id,
            repo=repo_full,
            pr_number=pr_number,
            comment_id=comment_id,
            head_sha=head_sha,
        )
    except Exception as e:  # noqa: BLE001 - enqueue failure must answer, never run inline
        log.warning(
            "interactive_action_enqueue_failed",
            extra={"verb": verb, "kind": type(e).__name__},
        )
        return _answer_enqueue_failed(
            verb=verb, token_fn=token_fn, owner=owner, repo=repo,
            pr_number=pr_number,
        )
    if not claim(f"grugcmd:{comment_id}"):
        return {"status": "no_op", "reason": "comment already handled", "verb": verb}
    if acknowledge:
        _react(token_fn, owner, repo, comment_id, "eyes")
    return {"status": "dispatched", "verb": verb}


def _run_autofix(
    *, install_id: int, owner: str, repo: str, pr_number: int,
    comment_id: int, token_fn, claim, head_sha: str,
    enqueue_action=None, acknowledge: bool = True,
) -> dict[str, str]:
    """`/grug fix` (#676): enqueue applying open committable suggestions as one
    bot commit in the rerun consumer."""
    return _enqueue_mutating_action(
        "fix", install_id=install_id, owner=owner, repo=repo,
        pr_number=pr_number, comment_id=comment_id, token_fn=token_fn,
        enqueue_action=enqueue_action, claim=claim, head_sha=head_sha,
        acknowledge=acknowledge,
    )


def _run_docstrings(
    *, install_id: int, owner: str, repo: str, pr_number: int,
    comment_id: int, token_fn, claim, head_sha: str,
    enqueue_action=None, acknowledge: bool = True,
) -> dict[str, str]:
    """`/grug docstrings`: enqueue generating docs and landing them in one
    bot commit in the rerun consumer."""
    return _enqueue_mutating_action(
        "docstrings", install_id=install_id, owner=owner, repo=repo,
        pr_number=pr_number, comment_id=comment_id, token_fn=token_fn,
        enqueue_action=enqueue_action, claim=claim, head_sha=head_sha,
        acknowledge=acknowledge,
    )


def _run_tests(
    *, install_id: int, owner: str, repo: str, pr_number: int,
    comment_id: int, token_fn, claim, head_sha: str,
    enqueue_action=None, acknowledge: bool = True,
) -> dict[str, str]:
    """`/grug tests` (#1459): enqueue generating unit tests for uncovered
    changed paths and landing them in one bot commit in the rerun consumer."""
    return _enqueue_mutating_action(
        "tests", install_id=install_id, owner=owner, repo=repo,
        pr_number=pr_number, comment_id=comment_id, token_fn=token_fn,
        enqueue_action=enqueue_action, claim=claim, head_sha=head_sha,
        acknowledge=acknowledge,
    )


def run_command(
    verb: str, arg: str, *, install_id: int, owner: str, repo: str,
    pr_number: int, comment_id: int, token_fn, enqueue=None, enqueue_ask=None,
    enqueue_action=None, claim=None, resume=None, is_paused=None,
    head_sha: str = "", defer_until: float = 0.0, actor: str = "",
    reveal_learning_authors: bool = True,
    acknowledge: bool = True, commented_at: float = 0.0,
) -> dict[str, str]:
    """Execute a gated command. All heavy work is ASYNC via the rerun lane -
    the webhook only enqueues (fast) so the delivery ACK never blocks on an
    LLM call (#528 LORE). `enqueue`/`enqueue_ask`/`claim`/`resume`/
    `is_paused` are injectable for tests. Claim happens AFTER a successful
    enqueue, so a claim-then-crash can't silently swallow the command.

    The DEFERRED path is the one exception: there the enqueue is a KEEP (a
    job that will run later, not the work itself), so the claim comes
    first - a redelivered comment must not queue the same command twice.
    A command that cannot even be queued is answered instead, so it is
    never dropped without a trace (grug#1270).

    `head_sha` is the PR's current head - the ground truth for "is Elder
    already reviewing this?". `defer_until` is the epoch second the
    installation's GitHub budget resets at: a non-zero value keeps the
    command instead of dropping it (grug#1270). `actor` is the login that
    passed `accept-removal`'s stricter trust gate (#1405).
    `commented_at` is the epoch second the comment was written; only
    `/grug review` uses it (#2268)."""
    if verb == "accept-removal":
        from accept_removal import run_accept_removal  # type: ignore
        return run_accept_removal(
            arg, install_id=install_id, owner=owner, repo=repo,
            pr_number=pr_number, comment_id=comment_id, head_sha=head_sha,
            actor=actor, token_fn=token_fn, enqueue=enqueue, claim=claim,
        )

    if claim is None:
        from adapters.pg_install_store import claim_delivery  # type: ignore
        claim = claim_delivery

    if verb in ("resume", "review"):
        return _wake_elder(
            verb, install_id=install_id, owner=owner, repo=repo,
            pr_number=pr_number, comment_id=comment_id, token_fn=token_fn,
            enqueue=enqueue, claim=claim, resume=resume, is_paused=is_paused,
            head_sha=head_sha, defer_until=defer_until, commented_at=commented_at,
        )

    repo_full = f"{owner}/{repo}"
    if verb in ("improve", "test-gaps"):
        return _run_persona_rerun(
            verb, install_id=install_id, owner=owner, repo=repo,
            pr_number=pr_number, comment_id=comment_id, token_fn=token_fn,
            enqueue=enqueue, claim=claim, head_sha=head_sha,
            defer_until=defer_until, acknowledge=acknowledge,
        )

    if verb == "fix":
        return _run_autofix(
            install_id=install_id, owner=owner, repo=repo, pr_number=pr_number,
            comment_id=comment_id, token_fn=token_fn, claim=claim,
            head_sha=head_sha, enqueue_action=enqueue_action,
            acknowledge=acknowledge,
        )

    if verb == "tests":
        return _run_tests(
            install_id=install_id, owner=owner, repo=repo, pr_number=pr_number,
            comment_id=comment_id, token_fn=token_fn, claim=claim,
            head_sha=head_sha, enqueue_action=enqueue_action,
            acknowledge=acknowledge,
        )

    if verb == "docstrings":
        return _run_docstrings(
            install_id=install_id, owner=owner, repo=repo, pr_number=pr_number,
            comment_id=comment_id, token_fn=token_fn, claim=claim,
            head_sha=head_sha, enqueue_action=enqueue_action,
            acknowledge=acknowledge,
        )

    if verb == "ask":
        if not arg:
            try:
                token_fn(lambda t: _post_reply(t, owner, repo, pr_number,
                                               "Ask Grug what? Usage: `/grug ask <question>`."))
            except Exception:  # noqa: BLE001
                pass
            return {"status": "no_op", "reason": "empty question", "verb": verb}
        if enqueue_ask is None:
            from rerun import enqueue_ask as _ea  # type: ignore
            enqueue_ask = _ea
        try:
            # The heavy LLM Q&A runs in the CONSUMER (async), not here - the
            # webhook must ACK fast. The consumer redacts + answers + replies.
            enqueue_ask(install_id=install_id, repo=repo_full, pr_number=pr_number,
                        comment_id=comment_id, question=arg)
        except Exception as e:  # noqa: BLE001
            log.warning("interactive_ask_enqueue_failed", extra={"kind": type(e).__name__})
            return {"status": "skip", "reason": "enqueue_failed", "verb": verb}
        if not claim(f"grugcmd:{comment_id}"):
            return {"status": "no_op", "reason": "comment already handled", "verb": verb}
        return {"status": "dispatched", "verb": verb}

    if verb == "learnings":
        parts = arg.split(None, 1)
        sub = parts[0].lower() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""

        if sub == "list":
            try:
                rows = _wake_learnings_list(repo_full)
            except Exception as e:  # noqa: BLE001
                log.warning("interactive_learnings_list_failed",
                            extra={"kind": type(e).__name__})
                rows = []
            lines = [f"Grug's remembered markings for `{repo_full}` (active, newest first):"]
            for row in reversed(rows):
                text = str(row.get("text", "")).strip()
                digest = _learning_digest(text)
                scope = str(row.get("scope_path", "")).strip()
                scope_txt = f", scoped to `{_escape_html(scope)}`" if scope else ""
                line = f"- `{digest}`: {_escape_html(text)}{scope_txt} | "
                if reveal_learning_authors:
                    line += f"taught by `{_escape_html(str(row.get('author', '')))}` | "
                line += (
                    f"on PR #{row.get('source_pr', 0)} | "
                    f"used {int(row.get('usage_count', 0) or 0)}"
                )
                lines.append(line)
            if not rows:
                lines.append("(none)")
            lines.append("")
            lines.append("Use `/grug learnings delete <digest>` to forget one.")
            body = "\n".join(lines)
            try:
                token_fn(lambda t: _post_reply(t, owner, repo, pr_number, body))
            except Exception:  # noqa: BLE001 - the list is read-only; a failed post is cosmetic
                log.warning("interactive_learnings_list_post_failed")
            return {"status": "dispatched", "verb": "learnings", "sub": "list"}

        if sub == "delete":
            if not rest:
                try:
                    token_fn(lambda t: _post_reply(t, owner, repo, pr_number,
                                                   "Usage: `/grug learnings delete <digest>`."))
                except Exception:  # noqa: BLE001, S110 - cosmetic reply; a failed post must not fail the command
                    pass
                return {"status": "no_op", "reason": "missing digest", "verb": verb}
            digest = rest.strip().strip("`")
            removed = False
            if claim(f"learnings:{comment_id}"):
                try:
                    removed = _wake_learnings_delete(repo_full, digest)
                except Exception as e:  # noqa: BLE001
                    log.warning("interactive_learnings_delete_failed",
                                extra={"digest": digest, "kind": type(e).__name__})
            if removed:
                body = f"Forgot marking `{digest}` on `{repo_full}`."
            else:
                body = f"No such marking `{digest}` on `{repo_full}`."
            try:
                token_fn(lambda t: _post_reply(t, owner, repo, pr_number, body))
            except Exception:  # noqa: BLE001, S110 - cosmetic reply; a failed post must not fail the command
                pass
            return {"status": "dispatched", "verb": "learnings", "sub": "delete"}

        try:
            token_fn(lambda t: _post_reply(t, owner, repo, pr_number,
                                           "Usage: `/grug learnings list` or `/grug learnings delete <digest>`."))
        except Exception:  # noqa: BLE001, S110 - cosmetic reply; a failed post must not fail the command
            pass
        return {"status": "no_op", "reason": "unknown learnings sub-command", "verb": verb}

    return {"status": "no_op", "reason": f"unknown verb {verb}", "verb": verb}


def _wake_learnings_list(repo: str) -> list[dict]:
    """Fetch the repo's active learnings (store seam - monkeypatched in tests)."""
    from adapters.pg_install_store import list_learnings  # type: ignore
    return list_learnings(repo)


def _wake_learnings_delete(repo: str, digest: str) -> bool:
    """Forget one learning by digest (store seam - monkeypatched in tests)."""
    from adapters.pg_install_store import delete_learning  # type: ignore
    return delete_learning(repo, digest)
