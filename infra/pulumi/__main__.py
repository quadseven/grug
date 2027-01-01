"""Composition root for Grug SaaS Pulumi project (PRD quadseven/grug#21).

Per `feedback_pulumi_export_single_source` from the user's memory:
component factories return resources, this file alone exports stack outputs.

Slice 1 (#22) scope: SSM secrets, ECR repo, webhook Lambda, Function URL,
IAM, OIDC role for GHA, Cloudflare DNS for webhook.grug.lol. No DDB / KMS /
api Lambda yet — those land in Slice 2 (#23).

Single-source secrets: ALL secrets (including Cloudflare creds) live in
SSM Parameter Store. Pulumi config holds NO secrets — only env name +
domain. CF zone_id is read from SSM at preview/up time. CF API token is
read from SSM by the cloudflare provider via env var (set in this file's
provider config).
"""

from __future__ import annotations

import json

import pulumi
import pulumi_aws as aws
import pulumi_random as random

from components import (
    cf_shared_secret,
    ddb_table,
    kms_cmk,
    oidc_role,
    ssm_secrets,
)
# NOTE: CF Worker (grug-webhook-host-rewrite) is managed OUT OF BAND
# via infra/cloudflare/deploy.sh because pulumi-cloudflare's
# WorkerScript resource fails idempotency and main_module handling
# (mirrors the same out-of-band host-rewrite Worker decision the operator
# made for other services).

config = pulumi.Config()
env = config.require("env")
domain = config.require("domain")

# GitHub App credentials are pre-loaded in SSM per docs/HITL_PREREQUISITES.md.
# Read their metadata without decrypting their values.
secrets = ssm_secrets.reference_existing(
    name_prefix="/grug",
    parameters=[
        "github-app-id",
        "github-app-client-id",
        "github-app-client-secret",
        "github-app-private-key",
        "github-app-webhook-secret",
    ],
)

# Cloudflare: this stack manages NOTHING in CF anymore. Both grug.lol
# DNS records are hand-owned pending the infra zone migration
# (the private tracker) - the stack token kept Workers perms (deploy.sh) but
# lost zone DNS. The Worker scripts themselves deploy via
# infra/cloudflare/deploy.sh (CF API), not Pulumi.

# OpenRouter API key — shared cross-project SecureString at the canonical
# `/infra/llm/<provider>_api_key` path (not a grug-specific copy), so the
# key is minted/rotated once. Consumed by the webhook Lambda only — Elder
# persona dispatches the LLM call from the same path that handles
# `pull_request:opened`. api Lambda never needs it; scoping to webhook
# keeps the IAM blast radius small.
_openrouter_api_key = aws.ssm.get_parameter(
    name="/infra/llm/openrouter_api_key",
    with_decryption=True,
)

# Poolside API key — same shared-path + webhook-only rationale as OpenRouter.
# The Elder persona round-robins via `installation_id % 2`; both keys
# must be present for the round-robin to work without permanent fallback
# to the other backend.
_poolside_api_key = aws.ssm.get_parameter(
    name="/infra/llm/poolside_api_key",
    with_decryption=True,
)

# OIDC trust for GitHub Actions deploys from quadseven/grug. Per
# `feedback_prefer_ssm_over_1p` — no long-lived AWS creds in the repo.
_deploy_role_bundle = oidc_role.create(
    name="grug-gha-deploy",
    repo="quadseven/grug",
    # Trust ONLY `main` (+ `v*` tags below). The SaaS conversion is past
    # cutover, so the permissive `feat/*` / `fix/*` / `hotfix/*` patterns
    # (closes #64) are retired: they let anyone who could push such a
    # branch to quadseven/grug assume the deploy role and act in the AWS
    # account. `pulumi up` only runs from `main` anyway (the deploy job is
    # gated on it), so a feature branch never legitimately needs the role.
    # (Audit #2.) Forks are already excluded — the trust is repo-scoped to
    # quadseven/grug, so this only ever governed first-party branches.
    branches=["main"],
    # deploy.k8s runs inside the k8s-prod environment (#354). preview.yml's
    # deploy/teardown jobs run inside k8s-preview (a separate, no-branch-
    # policy environment - a branch-restricted environment can never be
    # satisfied by a pull_request-triggered job, since GitHub evaluates its
    # policy against refs/pull/N/merge, never a literal branch name; see
    # docs/runbooks or the preview.yml fix commit for the full story).
    environments=["k8s-prod", "k8s-preview"],
    tags_pattern="v*",
    # Account rename githumps -> quadseven (2026-07-18): GitHub's default
    # OIDC sub now embeds immutable owner+repo IDs, so the plain
    # `repo:quadseven/grug:...` subs above no longer match a real token.
    # This ID-anchored twin (owner_id 59060157, repo_id 1227364190 - grug's
    # numeric ids, which survive any future rename) is what actually matches,
    # and keeps this stack's `pulumi up` from reverting the live emergency
    # trust patch. Both shapes trusted; drop the name shape in a later sweep.
    immutable_repo="quadseven@59060157/grug@1227364190",
)
gha_deploy_role = _deploy_role_bundle.role

# The private-leaks guard's per-repo read role (grug-gha-leak-guard, grug#921)
# was retired under grug#1057: the guard reads the fleet's shared deny-list
# through the shared LEAK_SCAN_ROLE_ARN role, so nothing assumed it.
# tests/test_leak_guard_retired.py keeps it from being declared again.

# Sleep waiter that gates KMS-using Lambda Function ops on the deploy
# role's IAM policy having propagated. Closes #88 — replaces workflow-
# layer retry hack with in-IaC dependency edge.
_iam_propagation_wait = _deploy_role_bundle.iam_propagation_wait

# Slice 2 (#23) — DDB single-table + KMS CMK + api Lambda
grug_main_table = ddb_table.create(
    "grug-main", iam_propagation_wait=_iam_propagation_wait,
)
grug_tokens_cmk = kms_cmk.create("grug-tokens")

# CF→AWS auth boundary (parent #173). Provisioned before the Lambdas so
# both can receive the SSM param name via env var on first creation —
# avoids a second `pulumi up` to wire the env var after the secret lands.
cf_secret = cf_shared_secret.create()

# Both API replicas resolve this key at startup through their SSM path env var.
_session_signing_key = random.RandomPassword(
    "grug-session-signing-secret-value",
    length=64,
    special=False,
    keepers={"version": "v1"},
)
aws.ssm.Parameter(
    "grug-session-signing-secret-ssm",
    name="/grug/session-signing-secret",
    type="SecureString",
    value=pulumi.Output.secret(_session_signing_key.result),
    description="Dashboard session-cookie and OAuth CSRF signing key.",
)


# Full 40-char commit SHA — DD source-code linking requires the full
# SHA (review-bot P1 PR #81). CI passes via config; falls back to the api
# image tag (the webhook Lambda retired at the #354 k8s cutover).
# Elder prompt A/B experiment mode (#191). A plain String (NOT SecureString —
# it's a non-secret operational toggle): one of "off" | "split" | "all_v2".
# Pulumi OWNS the parameter's existence + the "off" default (all-Pulumi rule),
# but `ignore_changes=["value"]` hands the *value* to the operator so they can
# flip arms from the console/CLI during the experiment WITHOUT a redeploy and
# WITHOUT Pulumi reverting it on the next `up`. The webhook reads it
# fallback-safe (secrets_loader.get_prompt_experiment_mode → "off" on any
# error), so a missing/garbage value degrades to the shipped v1 prompt.
_prompt_experiment = aws.ssm.Parameter(
    "grug-elder-prompt-experiment",
    name="/grug/elder-prompt-experiment",
    type="String",
    value="off",
    description="Elder code-review prompt A/B arm: off | split | all_v2 (#191).",
    opts=pulumi.ResourceOptions(ignore_changes=["value"]),
)

# --- Elder cave fallback — SQS airlock to the self-hosted LLM (ADR-0005, #310) ---
# Feature flag. Pulumi OWNS the param + "false" default (all-Pulumi rule);
# `ignore_changes=["value"]` hands the toggle to the operator (no redeploy). The
# webhook reads it fallback-safe (secrets_loader.get_fallback_enabled → False on
# any error), so the fallback can never turn ITSELF on by accident.
_fallback_enabled = aws.ssm.Parameter(
    "grug-elder-fallback-enabled",
    name="/grug/elder-fallback-enabled",
    type="String",
    value="false",
    description="Enable Elder's owned cave fallback when both cloud LLMs fail (ADR-0005, #310).",
    opts=pulumi.ResourceOptions(ignore_changes=["value"]),
)

# Where that lane's jobs go (#2260): "true" stores them as Postgres rows that
# the consumer works off, anything else sends them to the SQS airlock below.
# Read at every job, so setting it back to "false" needs no redeploy.
_fallback_postgres_enabled = aws.ssm.Parameter(
    "grug-elder-fallback-postgres-enabled",
    name="/grug/elder-fallback-postgres-enabled",
    type="String",
    value="false",
    description="Store Elder's fallback jobs as Postgres rows instead of SQS messages (#2260).",
    opts=pulumi.ResourceOptions(ignore_changes=["value"]),
)

# --- Smasher Trial global master switch (ADR-0013, #469) ---
# Pulumi OWNS the param + "false" default (all-Pulumi rule); `ignore_changes`
# hands the toggle to the operator (no redeploy). The webhook + consumer read it
# fallback-safe (secrets_loader.get_smasher_enabled → False on any error), so
# Smasher can never turn ITSELF on. Enabling also requires per-repo opt-in AND a
# policy-enforcing CNI (see docs/SELF_HOST.md § Smasher).
_smasher_enabled = aws.ssm.Parameter(
    "grug-smasher-enabled",
    name="/grug/smasher-enabled",
    type="String",
    value="false",
    description="Global master switch for the Smasher Trial mutation testing (ADR-0013, #469).",
    opts=pulumi.ResourceOptions(ignore_changes=["value"]),
)

# Fail-closed egress precondition (codex peer-review PR #494): Smasher refuses to
# run author pytest unless the operator affirms a policy-enforcing CNI here.
# Default false so a config mistake can't run author code with unrestricted
# egress on flannel. Operator flips it once a policy CNI (Calico/Cilium) is live.
_smasher_netpol_enforced = aws.ssm.Parameter(
    "grug-smasher-network-policy-enforced",
    name="/grug/smasher-network-policy-enforced",
    type="String",
    value="false",
    description="Operator affirmation that a policy-enforcing CNI is present (Smasher egress gate, #469).",
    opts=pulumi.ResourceOptions(ignore_changes=["value"]),
)
# DLQs (#312): a poison message that fails maxReceiveCount times lands here
# instead of vanishing or looping forever — the operator-visible "stuck" signal.
# FIFO source → FIFO DLQ. The jobs DLQ is the meaningful one (a job the connector
# can't process); the results DLQ is mostly inert (the webhook handler never
# raises) but added for symmetry + hygiene.
_cave_jobs_dlq = aws.sqs.Queue(
    "grug-cave-jobs-dlq",
    name="grug-cave-jobs-dlq.fifo",
    fifo_queue=True,
    message_retention_seconds=1209600,  # 14d to inspect a poison job
    tags={"app": "grug", "service": "grug-cave"},
)
_cave_results_dlq = aws.sqs.Queue(
    "grug-cave-results-dlq",
    name="grug-cave-results-dlq.fifo",
    fifo_queue=True,
    message_retention_seconds=1209600,
    tags={"app": "grug", "service": "grug-cave"},
)
# The airlock: two FIFO queues. Grug and the Cave never connect — they only ever
# touch these. `jobs`: webhook → connector. `results`: connector → webhook (ESM).
_cave_jobs_queue = aws.sqs.Queue(
    "grug-cave-jobs",
    name="grug-cave-jobs.fifo",
    fifo_queue=True,
    # Producer supplies MessageDeduplicationId (head-scoped: a new push is a
    # DISTINCT fallback, unlike the rerun's head-less dedup) — NOT content-based.
    content_based_deduplication=False,
    message_retention_seconds=1209600,  # 14d: hold a backlog while the connector is down
    visibility_timeout_seconds=420,     # ≥ the connector's per-job review budget
    receive_wait_time_seconds=20,       # long polling (#312 free-tier guard)
    redrive_policy=_cave_jobs_dlq.arn.apply(
        lambda arn: json.dumps({"deadLetterTargetArn": arn, "maxReceiveCount": 5})
    ),
    tags={"app": "grug", "service": "grug-cave"},
)
_cave_results_queue = aws.sqs.Queue(
    "grug-cave-results",
    name="grug-cave-results.fifo",
    fifo_queue=True,
    content_based_deduplication=True,   # results keyed by content; connector needn't mint an id
    message_retention_seconds=1209600,
    receive_wait_time_seconds=20,       # long polling (#312 free-tier guard)
    redrive_policy=_cave_results_dlq.arn.apply(
        lambda arn: json.dumps({"deadLetterTargetArn": arn, "maxReceiveCount": 3})
    ),
    # AWS requires an SQS→Lambda event-source-mapping queue's visibility timeout
    # to be >= the consuming function's timeout. The webhook Lambda is 420s
    # (shared with the Elder async path), so this MUST be >= 420 or
    # CreateEventSourceMapping 400s (InvalidParameterValueException). The result
    # handler itself is fast; this ceiling just satisfies the ESM constraint.
    visibility_timeout_seconds=420,
    tags={"app": "grug", "service": "grug-cave"},
)
# Spilled-diff bucket (#311): a diff over the SQS 256 KB cap is written here and
# the job carries only an S3 pointer (DiffRef). Ephemeral — a 7-day lifecycle
# reaps them (a fallback job is consumed in minutes). Auto-named (globally
# unique) but `grug-`-prefixed so the deploy role's `grug-*` S3 scope matches.
# Private: all public access blocked (the connector reads it via IAM creds).
_cave_diff_bucket = aws.s3.BucketV2(
    "grug-cave-diffs",
    tags={"app": "grug", "service": "grug-cave"},
)
aws.s3.BucketPublicAccessBlock(
    "grug-cave-diffs-pab",
    bucket=_cave_diff_bucket.id,
    block_public_acls=True,
    block_public_policy=True,
    ignore_public_acls=True,
    restrict_public_buckets=True,
)
aws.s3.BucketLifecycleConfigurationV2(
    "grug-cave-diffs-lifecycle",
    bucket=_cave_diff_bucket.id,
    rules=[
        {
            "id": "expire-spilled-diffs",
            "status": "Enabled",
            "filter": {"prefix": "diffs/"},
            "expiration": {"days": 7},
        }
    ],
)
# Connector principal (grug-cave-connector, #316): consume jobs + send results,
# nothing more. The access key is minted out-of-band by #316 — NOT in Pulumi
# state — so this just establishes the permission boundary.
_cave_connector_doc = pulumi.Output.all(
    _cave_jobs_queue.arn, _cave_results_queue.arn, _cave_diff_bucket.arn
).apply(
        lambda a: json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        # ChangeMessageVisibility (#834): the connector heartbeats
                        # the in-flight job's visibility while Spark inference
                        # runs, the same lease-renewal shape the webhook consumer
                        # already uses on grug-rerun-jobs. Without it a review
                        # slower than the queue's visibility timeout redelivers
                        # mid-inference and dead-letters even when it succeeds.
                        "Effect": "Allow",
                        "Action": [
                            "sqs:ReceiveMessage",
                            "sqs:DeleteMessage",
                            "sqs:GetQueueAttributes",
                            "sqs:ChangeMessageVisibility",
                        ],
                        "Resource": a[0],
                    },
                    {
                        "Effect": "Allow",
                        "Action": ["sqs:SendMessage", "sqs:GetQueueAttributes"],
                        "Resource": a[1],
                    },
                    {
                        # Read spilled diffs (#311) — GetObject only, scoped to
                        # the diffs/ prefix. Never write, never list the bucket.
                        "Effect": "Allow",
                        "Action": ["s3:GetObject"],
                        "Resource": f"{a[2]}/diffs/*",
                    },
                ],
            }
        )
)
# grug#1625: the same document is the user's permissions boundary, so no inline
# policy the deploy role writes can ever exceed it. The deploy role can neither
# edit this managed policy nor change or remove the user's boundary; creating it
# and attaching it is an operator apply.
_cave_connector_boundary = aws.iam.Policy(
    "grug-cave-connector-boundary",
    name=oidc_role.USER_BOUNDARY_POLICY,
    description="Permissions boundary for grug-cave-connector (grug#1625)",
    policy=_cave_connector_doc,
)
_cave_connector_user = aws.iam.User(
    "grug-cave-connector",
    name="grug-cave-connector",
    permissions_boundary=_cave_connector_boundary.arn,
    tags={"app": "grug", "service": "grug-cave"},
)
aws.iam.UserPolicy(
    "grug-cave-connector-policy",
    user=_cave_connector_user.name,
    policy=_cave_connector_doc,
)

# --- Re-run queue (#305, ADR-0004): operator backfill for `errored` rows -----
# api → enqueue, webhook → consume (event-source mapping). FIFO content-dedup on
# (install,repo,pr,persona) drops a double-click; MessageGroupId=install_id
# rate-controls a batch backfill. DLQ + redrive (maxReceiveCount=3) so a stuck
# re-run pages instead of vanishing.
_rerun_dlq = aws.sqs.Queue(
    "grug-rerun-jobs-dlq",
    name="grug-rerun-jobs-dlq.fifo",
    fifo_queue=True,
    message_retention_seconds=1209600,  # 14d to inspect a stuck re-run
    tags={"app": "grug", "service": "grug-rerun"},
)
_rerun_jobs_queue = aws.sqs.Queue(
    "grug-rerun-jobs",
    name="grug-rerun-jobs.fifo",
    fifo_queue=True,
    content_based_deduplication=False,  # api supplies MessageDeduplicationId
    # Long polling, matching grug-cave-jobs/-results (#312 free-tier guard).
    # This queue was created WITHOUT it, so every empty receive cost a
    # billable request: SQS bills per API call, and short polling returns
    # immediately, so an idle consumer bills continuously for nothing.
    # Measured 2026-08-08: the account was ~500k requests over the 1M/month
    # free tier at $0.20/mo, and this was the only short-polling live queue
    # (the private tracker). The DLQs stay at the default - nothing polls them in a
    # loop; they are read on demand during a redrive.
    receive_wait_time_seconds=20,
    # Fallback budget for deep Elder reviews if the consumer's review-only
    # ChangeMessageVisibility heartbeat is temporarily unavailable during a
    # deploy. Healthy consumers renew a 600s per-message lease every 120s, so
    # a pod death normally redrives much sooner than this shared 15m ceiling.
    visibility_timeout_seconds=900,
    # maxReceiveCount 3 -> 5 (grug#515 blocking hardening): a consumer pod
    # killed mid-review consumes one receive, and its orphaned snapshot lease
    # can bounce the redelivery off "claim busy" for another - two deploys in
    # a review's lifetime used to leave ONE receive of headroom before the
    # DLQ swallowed the (now merge-REQUIRED) review. The shutdown claim
    # release removes the bounce; the extra receives are the belt to those
    # suspenders.
    redrive_policy=_rerun_dlq.arn.apply(
        lambda arn: json.dumps({"deadLetterTargetArn": arn, "maxReceiveCount": 5})
    ),
    tags={"app": "grug", "service": "grug-rerun"},
)

# RETIRED at #389: the static grug-k8s-pod IAM user + AccessKey + the
# #386 rotator user. Every workload authenticates via Roles Anywhere
# (ADR-0008; role ra-grug in the infrastructure repo's infra-pki stack -
# the pod policy lives THERE now, as the tenant's inline role policy).


# Cloudflare DNS — webhook.grug.lol is NO LONGER managed by this stack.
# The stack's CF token verifies active but 10000s on every grug.lol
# DNS-records call (kept Workers perms, lost zone DNS), which wedged the
# retirement up twice (a failed update replays forever). The record
# lives on in the zone - content
# hand-PATCHed to the tunnel origin with the infra-zone token - and was
# `pulumi state delete`d from this stack 2026-06-12. The infra stack
# adopts BOTH grug.lol records (webhook + api) at the zone migration
# (the private tracker). The api record was likewise hand-PATCHed to its tunnel
# origin + state-deleted at the api cutover (#1172).

# Datadog: this stack manages NOTHING in Datadog anymore (#1223, epic #1129).
# Datadog was turned off and its keys revoked; the operator's decision was to
# `pulumi state delete` the monitors, synthetic, RUM app, dashboard, webhook
# integration and provider, and leave the objects in Datadog. The program
# reads no Datadog key and builds no Datadog provider; tests/test_no_datadog.py
# keeps it that way.


pulumi.export("webhook_public_url", f"https://webhook.{domain}/webhook/github")
pulumi.export("api_public_url", f"https://api.{domain}")
pulumi.export("gha_deploy_role_arn", gha_deploy_role.arn)
pulumi.export("ddb_table_name", grug_main_table.name)
pulumi.export("ddb_table_arn", grug_main_table.arn)
pulumi.export("kms_cmk_arn", grug_tokens_cmk.arn)
pulumi.export("kms_cmk_alias", grug_tokens_cmk.alias.name)

# CF→AWS auth boundary (issue #231 / parent #173). Sibling slice #232
# (infra/cloudflare/deploy.sh) reads this SSM param name and PUTs the
# value as the GRUG_CF_SECRET binding on both host-rewrite Workers.
pulumi.export("cf_shared_secret_ssm_name", cf_secret.ssm_parameter.name)
