"""Reaction-poll engine for the Elder persona (#245).

The second of the two #190 quality-feedback loops: a developer's 👍/👎
on a Grug inline review comment is the HUMAN ground-truth label that
calibrates the LLM judge's `is_real_bug` guess. GitHub does not webhook
comment reactions, so a scheduled poller (#245b) batches reaction reads by
pull request and pipes the signal into DD LLM Obs as a
`human_verdict` annotation attached to every producer span. New records
trust only reactors with repository write permission; confirmed/false-positive labels also
update the repository ledger and refresh its bounded practices/examples.

This module is the engine: classify reactions → verdict, poll a
comment's reactions, and `poll_and_annotate` a batch with dedup. A reaction
is telemetry: it labels the ledger but never creates a suppression (#1571). The
scheduled trigger (Lambda + EventBridge) + the persist-on-publish
wiring live in #245b - this layer owns GH, DD, and ledger I/O and is fully
unit-testable.

Dedup: each comment record carries `last_verdict` (the verdict last
submitted and learned). We only act when the current classification
differs — so a 👎 that's been sitting for days doesn't re-submit every
poll cycle, but a developer flipping 👎→👍 (changed their mind) does.
Dedup is at-least-once, NOT exactly-once: if the DD submit succeeds but
the baseline write then fails, the next cycle re-submits. DD LLM Obs
evaluations are time-series events (each `submit_evaluation` carries a
generation timestamp), so a re-submit APPENDS a second `human_verdict`
event on the span — it does NOT overwrite. We accept that: a rare
duplicate (only on a submit-ok / baseline-write-fail partial failure,
which needs a DDB fault) is strictly better than advancing the baseline
before a confirmed submit and losing a human signal forever. The
calibration consumer MUST dedup by (span, label) taking the latest
timestamp — do not assume one eval per comment.
"""
from __future__ import annotations

import logging
import os
from typing import Callable, Optional
from urllib.parse import quote

import httpx
import psycopg

from adapters.install_store import CommentRecord, update_comment_record_reaction
from cave_drawings import is_app_actor
from llm_client import ReactionVerdict, submit_reaction_annotation
from pr_commits import pr_commit_logins
from personas import hunt_recorder
from personas.code_reviewer.model_metrics import (
    emit_learning_write,
    emit_verdict,
    origin_dims,
)

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.persona.code_reviewer.reactions")

_GH_API = "https://api.github.com"
_REACTIONS_TIMEOUT = 10

# Bound all three nested connections. Unmatched comments and incomplete
# reactor pages use the existing REST read.
_PR_REACTIONS_QUERY = """
query($owner: String!, $repo: String!, $pr: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $pr) {
      reviewThreads(first: 100) {
        nodes {
          comments(first: 3) {
            nodes {
              fullDatabaseId
              reactionGroups {
                content
                reactors(first: 5) {
                  pageInfo { hasNextPage }
                  totalCount
                  nodes {
                    __typename
                    ... on User { login }
                    ... on Bot { login }
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""
_GRAPHQL_REACTION_CONTENT = {
    "THUMBS_UP": "+1",
    "THUMBS_DOWN": "-1",
    "LAUGH": "laugh",
    "HOORAY": "hooray",
    "CONFUSED": "confused",
    "HEART": "heart",
    "ROCKET": "rocket",
    "EYES": "eyes",
}


def _annotation_targets(
    record: CommentRecord,
) -> list[tuple[dict, dict[str, str]]]:
    """Build per-producer annotation targets with legacy fallback."""
    base_tags = record.get("finding_tags", {})
    targets: list[tuple[dict, dict[str, str]]] = []
    origins = record.get("finding_origins", [])
    for origin in origins:
        span_context = origin.get("review_span_context")
        if not isinstance(span_context, dict):
            continue
        tags = dict(base_tags)
        backend = origin.get("backend")
        model = origin.get("model")
        if isinstance(backend, str):
            tags["source_backend"] = backend
        if isinstance(model, str):
            tags["source_model"] = model
        targets.append((span_context, tags))
    if targets:
        return targets
    if origins:
        # The finding has producer provenance, but none of those producers has
        # an exported span. Do not attach feedback to the response-level span,
        # which may belong to a different backend.
        return []
    span_context = record.get("review_span_context")
    if isinstance(span_context, dict):
        return [(span_context, dict(base_tags))]
    return []


def _classify_reactions(reactions: list[dict]) -> Optional[ReactionVerdict]:
    """Map a comment's reactions to a single verdict, or None.

    👎 (`-1`) → false_positive; 👍 (`+1`) → confirmed. When BOTH are
    present, 👎 wins: a developer flagging a false positive is the
    higher-value correction (it tells us the reviewer was wrong, which
    is what prompt-optimization needs most). Non-thumbs reactions
    (heart/rocket/eyes) carry no verdict signal → None.

    Caller filters new records to write-authorized collaborators; old records
    without the capture marker retain their historical DD-only behavior.
    """
    contents = {r.get("content") for r in reactions}
    if "-1" in contents:
        return "false_positive"
    if "+1" in contents:
        return "confirmed"
    return None


def _has_write_permission(
    install_token: str, owner: str, repo: str, login: str,
) -> bool:
    """Check whether a reactor can maintain repository code."""
    resp = httpx.get(
        f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/"
        f"collaborators/{quote(login, safe='')}/permission",
        headers={
            "Authorization": f"Bearer {install_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=_REACTIONS_TIMEOUT,
    )
    if resp.status_code == 404:
        return False
    resp.raise_for_status()
    body = resp.json()
    return isinstance(body, dict) and body.get("permission") in {"admin", "write"}


def _pr_writers(
    record: CommentRecord,
    *,
    install_id: int,
    owner: str,
    repo: str,
    commit_cache: dict[tuple[str, int], frozenset[str] | None],
) -> frozenset[str] | None:
    """The PR's author and commit identities, lower-case, or None when either
    is unknown, which trusts nobody. The same set the reply gate refuses."""
    author = str(record.get("author_login") or "").lower()
    if not author:
        return None
    key = (f"{owner}/{repo}".lower(), int(record["pr_number"]))
    if key not in commit_cache:
        commit_cache[key] = pr_commit_logins(install_id, owner, repo, key[1])
    commits = commit_cache[key]
    return None if commits is None else commits | {author}


def _may_write(
    login: str,
    *,
    install_token: str,
    owner: str,
    repo: str,
    permission_cache: dict[tuple[str, str], bool],
) -> bool:
    """Whether `login` has write access; a failed lookup is a no."""
    cache_key = (f"{owner}/{repo}".casefold(), login.casefold())
    if cache_key not in permission_cache:
        try:
            permission_cache[cache_key] = _has_write_permission(
                install_token, owner, repo, login,
            )
        except (httpx.HTTPStatusError, httpx.RequestError) as e:
            log.warning(
                "reaction_permission_check_failed",
                extra={
                    "repo": f"{owner}/{repo}",
                    "login": login,
                    "kind": type(e).__name__,
                },
            )
            permission_cache[cache_key] = False
    return permission_cache[cache_key]


def _trusted_reactions(
    record: CommentRecord,
    reactions: list[dict],
    *,
    install_id: int,
    install_token: str,
    owner: str,
    repo: str,
    permission_cache: dict[tuple[str, str], bool],
    commit_cache: dict[tuple[str, int], frozenset[str] | None],
) -> list[dict]:
    """Use only write-authorized people for newly captured records. An App
    can hold write access, so it is refused before the permission lookup. So
    is anyone who wrote the PR: the reviewed must not label its own review.

    The commit list costs a GitHub request and this runs on every record each
    cycle, so it is read only for a verdict that would change something; an
    unchanged verdict leads to no write, whoever cast it."""
    if not record.get("trust_reactors", False):
        # Old records can still annotate DD but lack the fields required for
        # automatic prompt learning.
        return reactions
    trusted: list[dict] = []
    for reaction in reactions:
        user = reaction.get("user") or {}
        login = str(user.get("login") or "")
        if not login or is_app_actor(login, str(user.get("type") or "")):
            continue
        if _may_write(
            login, install_token=install_token, owner=owner, repo=repo,
            permission_cache=permission_cache,
        ):
            trusted.append(reaction)
    verdict = _classify_reactions(trusted)
    if verdict is None or verdict == record.get("last_verdict"):
        return trusted
    writers = _pr_writers(
        record, install_id=install_id, owner=owner, repo=repo, commit_cache=commit_cache,
    )
    if writers is None:
        log.info(
            "reaction_pr_writers_unknown",
            extra={"repo": f"{owner}/{repo}", "pr": record.get("pr_number")},
        )
        return []
    return [
        r for r in trusted
        if str((r.get("user") or {}).get("login") or "").lower() not in writers
    ]


def _reaction_reviewers(record: CommentRecord) -> list[str]:
    """The ledger `reviewer` label(s) to credit for this finding's verdict.

    One per DISTINCT producing model (#540): `grug-elder/<model>`, falling back
    to `grug-elder/<backend>` when a model has no name, and to the single legacy
    `grug-elder` when the finding carries no producer provenance. Order-stable
    and deduped so re-polls overwrite the same rows."""
    # origin_dims keys producers by (backend, model); the ledger key is the
    # label alone, so dedupe again here or one verdict is written twice.
    return list(dict.fromkeys(
        label for label, _b, _m in origin_dims(record.get("finding_origins"))
    ))


def ledger_label(
    verdict: Optional[str], resolution: Optional[dict],
) -> Optional[str]:
    """The ledger verdict for a finding from its trusted reaction verdict and
    its living-review state (#1187), or None when neither is ground truth.

    A thumbs-down or a dismissal is a false positive whatever else happened.
    Code a later push changed (`addressed`) is `fixed`, which outranks a
    thumbs-up's `declined` so a late reaction never downgrades the row. A
    resolve alone is no label: people resolve threads for false positives too.
    """
    state = (resolution or {}).get("state")
    if verdict == "false_positive" or state == "dismissed":
        return "false-positive"
    if state == "addressed":
        return "fixed"
    if verdict == "confirmed":
        return "declined"
    return None


def _record_reaction_learning(
    record: CommentRecord, verdict: ReactionVerdict,
) -> bool:
    """Persist trusted feedback and refresh the repo's bounded prompt cache."""
    resolution = record.get("resolution")
    label = ledger_label(verdict, resolution)
    if label is None:
        return False
    return record_ledger_learning(record, label, resolution)


def record_ledger_learning(
    record: CommentRecord, ledger_verdict: str,
    resolution: Optional[dict] = None,
) -> bool:
    """Write the finding's stable evidence row(s) with `ledger_verdict` and
    refresh the repo's practices/examples. `resolution` adds the living-review
    state (#1187) as `resolution` / `resolution_sha`. Returns False when the
    record lacks the trusted-learning fields."""
    if not _can_learn(record):
        return False
    finding_text = record.get("finding_text", "")
    tags = record.get("finding_tags", {})
    rule_name = tags.get("rule_name", "")
    severity = tags.get("severity", "")

    from adapters.install_store import (  # type: ignore
        list_ledger_rows,
        put_ledger_row,
        put_repo_exemplars,
        put_repo_practices,
    )
    from best_practices import derive_practices, practices_to_dicts
    from few_shot import exemplars_from_rows, exemplars_to_dicts
    from ledger import accepted_findings_by_class, parse_row
    from review_types import category_or_default

    base_row: dict = {
        "repo": record["repo"],
        "pr": record["pr_number"],
        "severity": severity,
        "class": rule_name,
        # #683: the finding's taxonomy category, tagged at publish time
        # (judge.eval_tags); absent/off-taxonomy degrades, never blocks.
        "category": category_or_default(tags.get("category")),
        "finding": finding_text,
        "verdict": ledger_verdict,
        # Stable evidence makes a reaction flip overwrite the same ledger row
        # (the ledger key also includes `reviewer`, so per-model rows below are
        # distinct yet each idempotent under a flip).
        "evidence": f"github-review-comment:{record['comment_id']}",
        "ts": "",
        "commit": record.get("head_sha") or None,
        # #545: same value as `commit` above (kept for display continuity),
        # but under its own explicit field so elder_eval.corpus can trust it
        # as the reviewed PR-head SHA without having to guess whether
        # `commit` means "reviewed head" (this writer) or "fix commit"
        # (older hand-appended ledger rows use `commit` that way).
        "head_sha": record.get("head_sha") or None,
    }
    if resolution and resolution.get("state"):
        # #1187: the evidence for HOW the finding resolved. Not part of the
        # row key (finding + ts + evidence), so this heals the same row.
        base_row["resolution"] = resolution["state"]
        if resolution.get("sha"):
            base_row["resolution_sha"] = resolution["sha"]
    # #540: attribute the human verdict to the MODEL(s) that produced the
    # finding, so reviewer_precision() splits per backend/model -> the routing
    # signal (a low-precision arm gets weighted down). One row per distinct
    # producer; legacy findings with no origin keep the single "grug-elder" row.
    for reviewer in _reaction_reviewers(record):
        put_ledger_row({**base_row, "reviewer": reviewer})
    parsed_rows = [
        parsed
        for raw in list_ledger_rows(record["repo"])
        if (parsed := parse_row(raw)) is not None
    ]
    emit_verdict(
        record.get("finding_origins"), ledger_verdict != "false-positive",
        parsed_rows,
    )
    emit_learning_write(
        record.get("finding_origins"),
        ledger_verdict,
        rule_name,
    )
    log.info(
        "reaction_learning_written",
        extra={
            "repo": record["repo"],
            "pr": record["pr_number"],
            "comment_id": record["comment_id"],
            "verdict": ledger_verdict,
            "class": rule_name,
        },
    )
    put_repo_practices(
        record["repo"], practices_to_dicts(derive_practices(parsed_rows)),
    )
    put_repo_exemplars(
        record["repo"],
        exemplars_to_dicts(
            exemplars_from_rows(accepted_findings_by_class(parsed_rows))
        ),
    )
    return True


def _can_learn(record: CommentRecord) -> bool:
    tags = record.get("finding_tags", {})
    return bool(
        record.get("finding_text")
        and record.get("trust_reactors")
        and tags.get("rule_name")
        and tags.get("severity")
    )


def poll_comment_reactions(
    install_token: str, owner: str, repo: str, comment_id: int,
) -> list[dict]:
    """GET the reactions on one PR review comment. Raises on transport /
    HTTP error — the batch caller catches per-record so one failure
    doesn't abort the cycle.

    `per_page=100` (the max) — the endpoint defaults to 30/page and
    returns reactions in created_at order. Without this, a 👎 sitting
    past position 30 on a heavily-reacted comment would never be seen
    and the comment would misclassify as confirmed/None — defeating the
    "👎 wins" calibration premise. 100 makes a miss effectively
    impossible for a single review comment (full Link-header pagination
    would be over-engineering at that ceiling)."""
    resp = httpx.get(
        f"{_GH_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/"
        f"pulls/comments/{comment_id}/reactions",
        params={"per_page": 100},
        headers={
            "Authorization": f"Bearer {install_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=_REACTIONS_TIMEOUT,
    )
    resp.raise_for_status()
    body = resp.json()
    return body if isinstance(body, list) else []


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _connection_nodes(connection: object) -> list:
    nodes = _object(connection).get("nodes")
    return nodes if isinstance(nodes, list) else []


def _normalize_reaction_groups(groups: object) -> list[dict] | None:
    """Return REST-shaped reactions only when every group is complete."""
    if not isinstance(groups, list):
        return None
    reactions = []
    for group in groups:
        group = _object(group)
        content = group.get("content")
        if not isinstance(content, str) or content not in _GRAPHQL_REACTION_CONTENT:
            return None
        reactors = _object(group.get("reactors"))
        nodes = reactors.get("nodes")
        count = reactors.get("totalCount")
        if (
            not isinstance(nodes, list)
            or type(count) is not int
            or count != len(nodes)
            or _object(reactors.get("pageInfo")).get("hasNextPage") is not False
        ):
            return None
        for node in nodes:
            actor = _object(node)
            login, actor_type = actor.get("login"), actor.get("__typename")
            # Reaction.user is typed as User. Reactor includes Bot, whose
            # GraphQL login can lack the REST [bot] suffix.
            if not isinstance(login, str) or not login or actor_type not in ("User", "Bot"):
                return None
            reactions.append({
                "content": _GRAPHQL_REACTION_CONTENT[content],
                "user": {"login": login, "type": actor_type},
            })
    return reactions


def _poll_pr_reactions(
    install_token: str, owner: str, repo: str, pr_number: int, due_ids: set[str],
) -> dict[str, list[dict]]:
    """Read one bounded page per connection and index complete due comments."""
    try:
        resp = httpx.post(
            f"{_GH_API}/graphql",
            headers={
                "Authorization": f"Bearer {install_token}",
                "Accept": "application/vnd.github+json",
            },
            json={
                "query": _PR_REACTIONS_QUERY,
                "variables": {"owner": owner, "repo": repo, "pr": pr_number},
            },
            timeout=_REACTIONS_TIMEOUT,
        )
        resp.raise_for_status()
        payload = _object(resp.json())
    except (httpx.HTTPStatusError, httpx.RequestError, ValueError) as exc:
        log.warning("reaction_poll_graphql_failed", extra={"kind": type(exc).__name__})
        return {}
    if payload.get("errors"):
        log.warning("reaction_poll_graphql_failed", extra={"kind": "GraphQLError"})
        return {}

    repository = _object(_object(payload.get("data")).get("repository"))
    pr = _object(repository.get("pullRequest"))
    covered = {}
    for thread in _connection_nodes(pr.get("reviewThreads")):
        for node in _connection_nodes(_object(thread).get("comments")):
            comment = _object(node)
            # fullDatabaseId is a BigInt and can arrive as a JSON string.
            comment_id = str(comment.get("fullDatabaseId"))
            if comment_id in due_ids:
                reactions = _normalize_reaction_groups(comment.get("reactionGroups"))
                if reactions is not None:
                    covered[comment_id] = reactions
    return covered


def _dismiss_in_session(
    rec: CommentRecord, *, install_id: int, owner: str, name: str,
) -> None:
    """A trusted thumbs-down is a maintainer dismissing the finding: record
    it on the PR's canonical review session (#1207), where no later rerun
    reopens it. Best-effort, like the rest of the poll."""
    hunt_recorder.record_comment_event(
        hunt_recorder.PrRef(install_id, owner, name, int(rec["pr_number"])),
        int(rec["comment_id"]), "dismissed", sha=str(rec.get("head_sha", "")),
        reason="thumbs-down from a maintainer",
    )


def _submit_producer_annotations(
    annotation_targets: list[tuple[dict, dict[str, str]]],
    verdict: ReactionVerdict,
    *,
    install_id: int,
    comment_id: int,
) -> bool:
    """Submit annotations to each producer span. Returns True if all succeeded."""
    failed = False
    for span_context, tags in annotation_targets:
        try:
            submit_reaction_annotation(
                verdict=verdict,
                review_span_context=span_context,
                tags=tags,
            )
        except Exception as e:  # noqa: BLE001 - best-effort per producer span
            failed = True
            log.warning(
                "reaction_submit_or_persist_failed",
                extra={
                    "install_id": install_id,
                    "comment_id": comment_id,
                    "kind": type(e).__name__,
                    "source_backend": tags.get("source_backend"),
                },
            )
    return not failed


def _poll_and_annotate_record(
    rec: CommentRecord,
    *,
    install_id: int,
    fetch_token: Callable[[], str],
    read_reactions: Callable[[str, str, str, int, int], list[dict]],
    permission_cache: dict[tuple[str, str], bool],
    commit_cache: dict[tuple[str, int], frozenset[str] | None],
) -> tuple[int, int]:
    """Poll reactions for a single record. Returns (submitted, learned)."""
    comment_id = rec["comment_id"]
    annotation_targets = _annotation_targets(rec)
    if not annotation_targets and not _can_learn(rec):
        return 0, 0
    owner, sep, name = rec["repo"].partition("/")
    if not sep:
        log.warning(
            "reaction_record_malformed_repo",
            extra={"install_id": install_id, "comment_id": comment_id,
                   "repo": rec["repo"]},
        )
        return 0, 0
    try:
        install_token = fetch_token()
        reactions = read_reactions(
            install_token, owner, name, rec["pr_number"], comment_id,
        )
    except (httpx.HTTPStatusError, httpx.RequestError) as e:
        log.warning(
            "reaction_poll_failed",
            extra={
                "install_id": install_id, "comment_id": comment_id,
                "kind": type(e).__name__,
            },
        )
        return 0, 0
    reactions = _trusted_reactions(
        rec,
        reactions,
        install_id=install_id,
        install_token=install_token,
        owner=owner,
        repo=name,
        permission_cache=permission_cache,
        commit_cache=commit_cache,
    )
    verdict = _classify_reactions(reactions)
    if verdict is None or verdict == rec.get("last_verdict"):
        return 0, 0
    contents = {r.get("content") for r in reactions}
    if "+1" in contents and "-1" in contents:
        log.info(
            "reaction_mixed_signal",
            extra={"install_id": install_id, "comment_id": comment_id,
                   "verdict": verdict},
        )
    if not _submit_producer_annotations(
        annotation_targets, verdict, install_id=install_id, comment_id=comment_id,
    ):
        return 0, 0
    try:
        learned = 1 if _record_reaction_learning(rec, verdict) else 0
        update_comment_record_reaction(
            install_id=install_id, comment_id=comment_id, verdict=verdict,
        )
        if verdict == "false_positive":
            _dismiss_in_session(rec, install_id=install_id, owner=owner, name=name)
        return 1, learned
    except (
        httpx.HTTPStatusError, httpx.RequestError, OSError, psycopg.OperationalError,
    ) as e:
        log.warning(
            "reaction_submit_or_persist_failed",
            extra={"install_id": install_id, "comment_id": comment_id,
                   "kind": type(e).__name__},
        )
        return 0, 0


def poll_and_annotate(
    records: list[CommentRecord],
    *,
    install_id: int,
    fetch_token: Callable[[], str],
) -> int:
    """Batch reaction reads by PR and submit changed verdicts to DD.
    Returns the count submitted.

    Best-effort per-record: a single comment's poll failing (GH 5xx,
    deleted comment) logs + continues — one bad comment must not abort
    the whole poll cycle. `fetch_token` is a thunk so the caller owns
    install-token acquisition (and we don't re-fetch per record beyond
    what the thunk caches).
    """
    submitted = 0
    learned = 0
    permission_cache: dict[tuple[str, str], bool] = {}
    commit_cache: dict[tuple[str, int], frozenset[str] | None] = {}
    due_ids = {str(rec["comment_id"]) for rec in records}
    pr_reactions: dict[tuple[str, str, int], dict[str, list[dict]]] = {}
    graphql_records = 0
    rest_reaction_reads = 0

    def read_reactions(
        token: str, owner: str, repo: str, pr_number: int, comment_id: int,
    ) -> list[dict]:
        nonlocal graphql_records, rest_reaction_reads
        key = (owner.lower(), repo.lower(), pr_number)
        if key not in pr_reactions:
            pr_reactions[key] = _poll_pr_reactions(token, owner, repo, pr_number, due_ids)
        reactions = pr_reactions[key].get(str(comment_id))
        if reactions is not None:
            graphql_records += 1
            return reactions
        rest_reaction_reads += 1
        return poll_comment_reactions(token, owner, repo, comment_id)

    for rec in records:
        s, l = _poll_and_annotate_record(
            rec,
            install_id=install_id,
            fetch_token=fetch_token,
            read_reactions=read_reactions,
            permission_cache=permission_cache,
            commit_cache=commit_cache,
        )
        submitted += s
        learned += l
    log.info(
        "reaction_poll_cycle",
        extra={
            "install_id": install_id,
            "records": len(records),
            "submitted": submitted,
            "learned": learned,
            "graphql_reaction_queries": len(pr_reactions),
            "graphql_reaction_records": graphql_records,
            "rest_reaction_reads": rest_reaction_reads,
        },
    )
    return submitted
