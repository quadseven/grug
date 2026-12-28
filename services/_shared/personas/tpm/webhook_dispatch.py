"""Chief (TPM) persona - webhook pull_request dispatch (ADR-0010, #465).

The registry dispatch loop resolves this module from the PersonaSpec's
`dispatch_module` string and calls `dispatch_pull_request(ctx)`. The body
moved verbatim from `dispatcher._dispatch_tpm`: pure evaluate + publish,
catching BOTH evaluate-time and publish-time exceptions locally so the
personas dispatched after this one still run (independence, #185).

Imports stay inside the function: the ACK path pays import cost only for
personas that actually dispatch, and the historical patch targets
(`personas.tpm.persona.evaluate_pull_request` / `publish_tpm_evaluation`)
keep intercepting.

Since #550, `publish_tpm_evaluation` publishes via the shared
`publish_persona_check` seam and returns the seam's result map instead of
raising on a failed publish — so the httpx-shaped catch that used to live
here is gone (the seam classifies every publish failure into the returned
`"publish_failed"` sentinel and logs `tpm_publish_failed` itself), and the
persona result is read straight off the returned map.
"""
from __future__ import annotations

import logging
import os
from uuid import UUID

from personas.registry import PullRequestContext
from personas.tribe import CHECK_CHIEF

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.persona.tpm.webhook_dispatch")


def _delivered_head_has_chief_verdict(ctx: PullRequestContext) -> bool:
    """Honor a stored verdict for a GitHub delivery of this head."""
    if ctx.payload.get("action") not in ("opened", "synchronize"):
        return False
    # GitHub sends a delivery GUID. Poller recovery uses a synthetic key
    # and explicit rerequests dispatch without one.
    try:
        UUID(ctx.delivery_id)
    except ValueError:
        return False

    from github_app_auth import get_app_id, get_install_token  # type: ignore
    from github_checks_client import has_completed_check_run  # type: ignore

    from personas.publish_check import check_run_external_id  # type: ignore

    try:
        return has_completed_check_run(
            get_install_token(ctx.installation_id),
            ctx.owner, ctx.repo_name, ctx.head_sha,
            app_id=get_app_id(),
            name=CHECK_CHIEF,
            external_id=check_run_external_id(
                "tpm", ctx.owner, ctx.repo_name, ctx.pr_number, ctx.head_sha,
            ),
        )
    except Exception as exc:  # noqa: BLE001 - a failed read cannot justify skipping the verdict
        log.warning(
            "tpm_existing_verdict_read_failed",
            extra={"pr_number": ctx.pr_number, "kind": type(exc).__name__},
        )
        return False


def dispatch_pull_request(ctx: PullRequestContext) -> dict[str, str]:
    """TPM persona dispatch - runs inline (fast, no LLM). Catches its own
    exceptions so a future bug in `evaluate_pull_request` or an import-time
    failure of personas.tpm cannot propagate and starve the other personas.
    """
    try:
        from personas.publish_check import PUBLISH_FAILED  # type: ignore
        from personas.tpm.issue_fetcher import (  # type: ignore
            build_changed_files_fetcher, build_chief_fetch_context,
            build_issue_facts_fetcher, build_issue_fetcher,
            build_merged_siblings_fetcher,
        )
        from personas.tpm.persona import (  # type: ignore
            _ADVISORY_CHECKS, evaluate_pull_request, is_trusted_operator,
            publish_tpm_evaluation,
        )
        # The fetcher is the only impure boundary of the evaluation:
        # evaluate_pull_request itself stays pure (spec 0002) -- the
        # fetcher is a parameter, not a call inside the pure function.
        # Built by the SAME builder the `/grug recheck` path uses (#782),
        # sharing one request-scoped fetch context across DoR checks and
        # ticket compliance so the two paths cannot drift or repeat reads.
        fetch_ctx = build_chief_fetch_context(
            installation_id=ctx.installation_id,
            owner=ctx.owner, repo=ctx.repo_name, pr_number=ctx.pr_number,
        )
        fetcher = build_issue_fetcher(
            installation_id=ctx.installation_id,
            owner=ctx.owner, repo=ctx.repo_name,
            fetch_context=fetch_ctx,
        )
        facts_fetcher = build_issue_facts_fetcher(
            installation_id=ctx.installation_id,
            owner=ctx.owner, repo=ctx.repo_name,
            fetch_context=fetch_ctx,
        )

        # The PR's changed files: the in-scope check compares them against
        # the linked issue body (the scope oracle). Built as a no-arg
        # callable capturing the PR coordinates, so evaluate_pull_request
        # stays pure (the fetcher is a parameter, not a call inside it).
        fetch_changed_files = build_changed_files_fetcher(
            installation_id=ctx.installation_id,
            owner=ctx.owner, repo=ctx.repo_name, pr_number=ctx.pr_number,
            fetch_context=fetch_ctx,
        )
        fetch_siblings = build_merged_siblings_fetcher(
            installation_id=ctx.installation_id,
            owner=ctx.owner, repo=ctx.repo_name, pr_number=ctx.pr_number,
            fetch_context=fetch_ctx,
        )

        # Advisory vs blocking: `in-scope` is advisory by default; org/repo
        # config (`tpm_in_scope_blocking`) promotes it to blocking. Repo id
        # lives on the webhook payload's repository object.
        advisory_checks = set(_ADVISORY_CHECKS)
        cfg: dict = {}
        try:
            if ctx.repo_config is not None:
                cfg = ctx.repo_config
            else:
                from adapters.install_store import get_repo_config  # type: ignore
                repo_id = ((ctx.payload or {}).get("repository") or {}).get("id")
                if isinstance(repo_id, int):
                    cfg = get_repo_config(ctx.installation_id, repo_id) or {}
            if cfg.get("tpm_in_scope_blocking"):
                advisory_checks.discard("in-scope")
        except Exception as exc:  # noqa: BLE001 - config read must not freeze Chief
            log.warning(
                "tpm_in_scope_config_read_failed",
                extra={"pr_number": ctx.pr_number, "kind": type(exc).__name__},
            )
        advisory_checks = frozenset(advisory_checks)

        if _delivered_head_has_chief_verdict(ctx):
            log.info("tpm_head_verdict_already_present", extra={"pr_number": ctx.pr_number})
            return {"persona": "tpm", "result": "already_checked"}

        # Trust affects only the check title; read it from the webhook payload.
        evaluation = evaluate_pull_request(
            ctx.pr_body,
            fetch_issue=fetcher,
            fetch_issue_facts=facts_fetcher,
            fetch_changed_files=fetch_changed_files,
            fetch_siblings=fetch_siblings,
            author_trusted=is_trusted_operator(
                (ctx.payload or {}).get("pull_request"),
            ),
            advisory_checks=advisory_checks,
        )
        result_map = publish_tpm_evaluation(
            evaluation,
            installation_id=ctx.installation_id,
            owner=ctx.owner,
            repo=ctx.repo_name,
            head_sha=ctx.head_sha,
            pr_number=ctx.pr_number,
            advisory_checks=advisory_checks,
        )
        if result_map["result"] == PUBLISH_FAILED:
            # Pre-#550 a failed publish raised past the compliance block,
            # so the advisory never ran on this path — preserve that
            # flow. The seam already logged `tpm_publish_failed` and
            # recorded the errored Activity row.
            return result_map
        # Ticket-compliance advisory (#529): best-effort, AFTER the DoR
        # verdict is published, in its own token+error boundary so a
        # compliance hiccup never affects the DoR result or the personas
        # dispatched after Chief. Advisory only - posts a comment, no gate.
        try:
            from github_app_auth import with_install_token_retry  # type: ignore
            from personas.tpm.ticket_compliance_run import run_ticket_compliance  # type: ignore
            result = with_install_token_retry(
                ctx.installation_id,
                lambda token: run_ticket_compliance(
                    token, owner=ctx.owner, repo=ctx.repo_name,
                    pr_number=ctx.pr_number, pr_body=ctx.pr_body,
                    fetch_issue=fetcher,
                    fetch_changed_files=fetch_changed_files,
                    fetch_siblings=fetch_siblings,
                ),
            )
            log.info("tpm_ticket_compliance", extra={"pr_number": ctx.pr_number, "result": result})
        except Exception as e:  # noqa: BLE001 - advisory must never break the verdict
            log.warning(
                "tpm_ticket_compliance_failed",
                extra={"pr_number": ctx.pr_number, "kind": type(e).__name__},
            )
        return result_map
    except Exception as e:  # noqa: BLE001 - final guard
        # Broad catch mirrors the async Elder worker's final-guard pattern
        # (async_dispatch.run_elder_job). Without it, an unexpected
        # exception in evaluate_pull_request (or its import) would
        # propagate up and skip the personas dispatched after this one.
        # exc_info=True carries the traceback to DD/error tracking.
        log.error(
            "tpm_dispatch_unhandled",
            extra={
                "installation_id": ctx.installation_id,
                "owner": ctx.owner,
                "repo": ctx.repo_name,
                "pr_number": ctx.pr_number,
                "kind": type(e).__name__,
            },
            exc_info=True,
        )
        return {"persona": "tpm", "result": "unhandled_error"}
