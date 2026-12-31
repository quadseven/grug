# Grug - Operations Runbook

Living doc for deploying, rotating secrets, debugging, and recovering grug.
Updated as patterns lock in.

> **Runtime:** grug runs on **Kubernetes** (the #354 self-hosting migration
> retired the AWS Lambdas). One Dockerfile (`services/Dockerfile`, ARG
> SERVICE) builds the two images backing Deployments `grug-api`,
> `grug-webhook`, `grug-consumer` and CronJob `grug-poller` (manifests in
> `k8s/`; api runs its own image, the rest share the webhook image). The
> app store is **Postgres** (table `grug_kv`; the `grug_fallback_job` table
> stays empty until the fallback lane is switched to it, #2260, and the
> `grug_rerun_job` table until the rerun lane is switched to it, #2261); SQS FIFO queues carry async work;
> SSM holds secrets. AWS Lambda / DynamoDB / ECR / Function URLs are gone.

## Deploy

Two independent GitHub Actions pipelines, both on push to `main`:

- **App** — `.github/workflows/deploy.k8s.yml` (paths `services/**`, `k8s/**`).
  Builds the arm64 images, pushes them to the private registry, **seeds
  `grug-secrets` from SSM** (`/grug/*`) and `registry-pull` from the
  environment's registry credentials, then `kubectl apply -k k8s/` and
  rolls the workloads. The
  image is deployed by **immutable digest**, not a mutable tag.
- **Infra** — `.github/workflows/iac.deploy.yml` (paths `infra/pulumi/**`).
  Runs `pulumi up` for the AWS supporting resources (KMS, SQS, S3, IAM/OIDC,
  SSM references; Datadog monitors/RUM were retired in #1223). It does **not**
  deploy the app and does not build images.

Public-repo discipline: no infra identifiers are committed. The registry host,
cluster credential, and tailnet join key arrive via the `k8s-prod` GitHub
**environment** (vars/secrets); manifests carry `REGISTRY_PLACEHOLDER` /
`TAG_PLACEHOLDER` that the workflow rewrites at deploy time. The cluster, the
in-cluster registry, the Cloudflare tunnel, and the Postgres (CNPG) database
are provisioned in the **private infrastructure repo**, not here.

First-time bring-up: seed the SSM parameters (see `docs/HITL_PREREQUISITES.md`),
seed the `k8s-prod` environment vars/secrets, run `iac.deploy.yml` (infra), then
`deploy.k8s.yml` (app). The first `pulumi up` must run with credentials that can
create the `grug-gha-deploy` OIDC role (chicken-egg: CI assumes that role).

Smoke test:
```bash
curl -i -X POST https://webhook.grug.lol/webhook/github \
  -H 'X-Hub-Signature-256: sha256=invalid' -d '{}'
# Expect: HTTP 401 {"detail":"invalid signature"}
curl -sf https://api.grug.lol/livez && curl -sf https://webhook.grug.lol/livez
```

Ingress: `<service>.grug.lol` resolves to the Cloudflare tunnel, which forwards
to the in-cluster Service on port 8080. The `X-Grug-CF-Secret` shared-secret
boundary (`cf_auth.py`) rejects requests that bypass Cloudflare.

## Secret rotation

Runtime app secrets live in SSM under `/grug/*` (per-project) and `/infra/*` (cross-cutting, e.g. `/infra/llm/*`). Pods read those parameters directly from SSM at startup via their `*_SSM` env vars (`secrets_loader`, authorized by Roles Anywhere), so rotating an SSM-loaded runtime secret does **not** require re-running `deploy.k8s.yml`: **put the new value in SSM, then rollout-restart the workloads** (matching `docs/HITL_PREREQUISITES.md`; `grug-poller` reads SSM fresh on its next 15m CronJob run).

```bash
# Reload rotated SSM-backed runtime secrets (App key, webhook secret, OAuth secret, LLM keys, CF secret):
kubectl -n grug rollout restart deploy/grug-api deploy/grug-webhook deploy/grug-consumer
```

Reserve `deploy.k8s.yml` re-seeding for the `grug-secrets` app-config keys (`AWS_DEFAULT_REGION`, `GRUG_DATABASE_URL` from `/grug/database-url`, `GRUG_KMS_CMK_ARN` from `/grug/kms-cmk-arn`, the three `*_QUEUE_URL`s, and `GRUG_CAVE_DIFF_BUCKET`) or `registry-pull` pull credentials:

```bash
# Re-seed grug-secrets (app config only) and registry-pull without a code change:
gh workflow run deploy.k8s.yml --repo quadseven/grug --ref main
```

### App private key (rotate quarterly OR on suspected compromise)
1. GitHub App settings -> Generate new private key -> download `.pem`.
2. `aws ssm put-parameter --overwrite --name /grug/github-app-private-key --type SecureString --value "$(cat <new>.pem)"`
3. Run `kubectl -n grug rollout restart deploy/grug-api deploy/grug-webhook deploy/grug-consumer`. 4. Old key auto-revokes after ~1h (GitHub side).

### Webhook secret (rotate annually)
1. `NEW=$(openssl rand -hex 32)`. 2. Update the GH App webhook-secret field.
3. `aws ssm put-parameter --overwrite --name /grug/github-app-webhook-secret --type SecureString --value "$NEW"`. 4. Run `kubectl -n grug rollout restart deploy/grug-api deploy/grug-webhook deploy/grug-consumer`.

### Dashboard session signing key

Pulumi generates the signing key in SSM. To rotate it, bump the signing
password's `keepers["version"]` in the Pulumi program, deploy the AWS stack,
then roll both API replicas (`kubectl -n grug rollout restart deploy/grug-api`) so they reload the key. The new key invalidates
existing dashboard sessions and in-flight OAuth sign-ins.

### OAuth client secret (on suspected compromise)
GH App -> Generate new client secret -> `aws ssm put-parameter --overwrite --name /grug/github-app-client-secret ...` -> `kubectl -n grug rollout restart deploy/grug-api deploy/grug-webhook deploy/grug-consumer`.

### LLM keys (`/infra/llm/{opencode_go,openrouter,poolside}_api_key`)
Shared cross-project SecureStrings. Update in SSM -> `kubectl -n grug rollout restart deploy/grug-api deploy/grug-webhook deploy/grug-consumer`.

### Datadog / Discord notify
Retired: the Pulumi program no longer reads the Datadog keys or builds the
Datadog Webhook integration that `/infra/discord/monitoring-alerts` fed
(#1223). Nothing in `iac.deploy.yml` rotates them any more.

### AWS pod credentials
RETIRED as a stored secret (#389): no static AWS key exists anywhere.
Every workload derives short-lived creds from its Roles Anywhere
certificate - see the Roles Anywhere section below.

## Common failure modes

| Symptom | Cause | Fix |
|---|---|---|
| Pod in `CrashLoopBackOff` | bad image / missing dep / failing startup self-check (#405) | `kubectl -n grug describe pod <p>` + `kubectl -n grug logs <p> --previous` |
| Deployment stuck `0/2` ready (e.g. `grug-api`, `grug-webhook`, or `grug-consumer` — `replicas: 2` in `k8s/api-deployment.yaml`, `k8s/webhook-deployment.yaml`, `k8s/consumer-deployment.yaml`), rollout stalled | new pod fails the dependency-aware `/readyz` (#404) — SSM/KMS or Postgres unreachable | last-good pods keep serving (`RollingUpdate` `maxUnavailable: 0`); fix the dependency and the rollout self-recovers |
| `ImagePullBackOff` | `registry-pull` secret stale / wrong digest | re-run `deploy.k8s.yml` (re-seeds the pull secret + deploys a fresh digest) |
| `/readyz` 503 but `/livez` 200 | a dependency (SSM/KMS/Postgres) is down — by design (#404) | check the dependency; `/readyz` recovers on the next TTL once it's back |
| 5xx through Cloudflare | tunnel down or pods not ready | check the tunnel + `kubectl -n grug get pods -o wide` and `kubectl -n grug get deploy` |
| `cf_shared_secret_mismatch` burst | CF shared-secret drifted vs SSM, or a direct-to-origin probe | check `kubectl -n grug logs deploy/grug-webhook \| grep cf_shared_secret_mismatch` and `kubectl -n grug logs deploy/grug-api \| grep cf_shared_secret_mismatch`; reconcile `/grug/cf-shared-secret` |
| A required PR check stuck/missing after a brief outage | the inline DoR/TPM delivery errored and GitHub does not auto-redeliver (infra #1254) | self-heals: the `grug-poller` CronJob replays errored deliveries every 15m (#407); force it with the manual replay below |
| An async deep review never appeared after a GitHub brownout | the deep `post_review` failed after the reasoner call finished | self-heals: the review was stored (`elder_deep_publish_retry_queued`) and the `grug-poller` CronJob retries it every 15m with backoff, never posting it twice (ADR-0025). `elder_deep_publish_retry_abandoned` means it gave up after 8 retries; the row stays in `grug_kv` under pk `PUBLISH_RETRY` until its 7-day TTL |
| A PR still carries the `grug:reviewing` label hours after the review ended | a removal path was missed (the run crashed, the head moved) | self-heals: the consumer's sweep removes any `grug:reviewing` label whose head has no in-progress Elder check, every ~10 min; the label is only a sign - the Elder check run is the truth |
| `/grug improve` answered "Grug's GitHub budget is spent" | the installation's hourly GitHub budget was exhausted | the command was KEPT: it re-runs when the budget resets (`not_before` = the reset epoch). Nothing is dropped - check `interactive_elder_rerun_deferred` in the webhook log for the reset time. If the queue itself refuses the deferred job, the command answers "Comment `/grug improve` again" instead of vanishing |
| `/grug resume` or `/grug review` answered "Elder is already reviewing <sha>. Grug queued this command" (or `/grug improve` got only an `eyes` reaction with no reply) | a review was already in flight on that head | the command is queued behind it (#1430): `/grug improve` acknowledges with an `eyes` reaction only (no queued comment reply), while `/grug resume` and `/grug review` post the queued reply comment. The consumer logs `rerun_command_held_behind_review` every 60s until the check ends, then runs it; a run in progress past the stuck-run cutoff (109 min, #1447) is closed as abandoned (`rerun_command_superseded_abandoned_run`) and the command runs at once; a hold that reaches the same cap is answered on the PR as not run (`rerun_command_hold_cap_reached`); or logs `rerun_command_coalesced` when a later command-triggered run of the same head already served it (a `/grug review` counts only another `/grug review`, #2268) |
| `/grug improve` answered "Grug could not queue this command" or "could not read this PR" | the rerun queue send or the PR fetch failed | nothing was queued; comment the command again. Check `interactive_enqueue_failed` / `recheck_pr_fetch_failed` in the webhook logs |

### GitHub API error rate

Inspect GitHub API retries and failures via `kubectl -n grug logs` on
`deploy/grug-webhook`, `deploy/grug-consumer`, and `-l app=grug-poller` for
`github_api_retry` lines (`with_install_token_retry` also emits the kept
`grug.github_api.error` signal when a metrics backend is wired). Check the
status codes in `github_api_retry`: a run of 401s means the App's credentials
need attention (rotation, revoked install); a run of 5xx/secondary-rate-limit
means GitHub itself is degraded and should self-clear once it recovers.

### Check run stuck

The check-run reconciler (#947, `check_run_reconciler.py`) in `grug-poller`
closes any of grug's own check runs that sat `in_progress` past
`GRUG_CHECK_RUN_STUCK_MAX_AGE_MINUTES` (default 60). Check
`kubectl -n grug logs -l app=grug-poller --tail=200` to see swept runs. The
run is already closed out honestly (`conclusion: failure`, a summary saying it
errored), almost always during a GitHub or grug outage mid-review. Confirm the
underlying degradation (see the error-rate triage above) has cleared; the
author gets a real review on their next push.

### Stale NEUTRAL Elder after a switch to blocking

When a repo's Elder moves from advisory to blocking (`code_reviewer_blocking`),
open PRs keep the NEUTRAL Elder they got under advisory, and a blocking merge
gate never accepts it. The same reconciler pass (#1872) re-queues Elder once
per PR head on the rerun lane, with no PR comment. At most
`GRUG_STALE_NEUTRAL_REQUEUE_MAX_PER_TICK` (default 10) go out per poller tick
across all repos, so a busy repo drains over several ticks. Each re-queue logs
`check_run_stale_neutral_requeued`, and each tick logs
`check_run_stale_neutral_tick` with `requeued` and `deferred` counts. The pass
runs only for repos with `check_run_reconcile_enabled` set, so turn that flag
on for every repo whose Elder is blocking (the repo config `PUT` in the API,
`/installations/<install_id>/repos/<repo_id>/config`).

### Inbound webhook silence

Check `kubectl -n grug logs deploy/grug-webhook --since=4h | grep webhook_received`
(`services/webhook/main.py` logs `webhook_received` once per HMAC-verified
delivery) if PRs stop receiving checks while pods stay healthy.

**This does not mean grug is unhealthy.** Historical incident (2026-09-17):
Cloudflare's edge started returning 403 to every `GitHub-Hookshot/*` request
to `webhook.grug.lol/webhook/github` (a bot-protection rule), while
`/livez`/`/readyz` kept answering 200 and the pods stayed `2/2 Ready`
throughout — health probes watch grug itself, not whether GitHub's traffic is
reaching it.

To confirm this same cause: check the Cloudflare zone's Security → Bots /
WAF settings for a rule affecting the `GitHub-Hookshot` user agent or
GitHub's published webhook IP ranges — a generic `curl`/browser request to
the same URL can succeed while Hookshot specifically is blocked, so testing
with a browser or `curl` does NOT rule this out. If that's clear, check
GitHub's own status (githubstatus.com) and whether the App's webhook
delivery is otherwise configured correctly (Settings → Webhooks on the
`grug-tribe` App). The check-run reconciler (`check_run_reconcile_enabled`,
grug#947) dispatches missing checks via grug's own outbound GitHub API
calls, independent of inbound delivery — enabling it per-repo is a
mitigation for this exact failure class, not a fix for the block itself.

### Check-run publish failing

Check for failed check-run publishes across all personas (`tpm_publish_failed`
in `services/_shared/personas/tpm/persona.py`,
`guard_check_run_publish_failed` in `services/_shared/personas/guard/dispatch.py`,
and `code_review_check_run_publish_failed` in
`services/_shared/personas/code_reviewer/dispatch.py`):

```bash
kubectl -n grug logs deploy/grug-webhook --since=1h \
  | grep -E 'tpm_publish_failed|guard_check_run_publish_failed|code_review_check_run_publish_failed'
kubectl -n grug logs deploy/grug-consumer --since=1h \
  | grep -E 'tpm_publish_failed|guard_check_run_publish_failed|code_review_check_run_publish_failed'
```

**Historical note (2026-10-05):** from 15:30 to 16:05 UTC, Chief and Guard got
403s publishing check runs and every PR was merge-blocked while Elder's
successful calls kept overall GitHub API error averages low. Searching
specifically for per-persona publish-failure events avoids a healthy persona
hiding a broken one.

Triage:

1. Inspect the `status_code` and `error` fields on the event lines above; the
   event name says which persona failed.
2. `403`: the GitHub App lost a permission, a permission change is waiting for
   approval on the installation, or the installation was suspended or removed.
   Check the App's permissions and recent installation events in GitHub.
   `401`: the App key or installation token path (see Secret rotation).
   `5xx`: GitHub is degraded; it self-clears.
3. After the cause is fixed, re-run the affected PRs' checks (the
   `grug-poller` replay or a push) so the missing required checks land.

### Elder review failure rate

Check `kubectl -n grug logs deploy/grug-consumer --since=2h | grep code_reviewer_dispatched`
for elevated `degraded_reason` values of `parse_failed` or `partial_review`.

Group the failing `code_reviewer_dispatched` logs by `backend` and `model`.
One model concentrating the failures points at that model (or a benched
model leaving a weaker one in the chain: grep `llm_model_benched` in
`kubectl -n grug logs deploy/grug-consumer`); failures across every model
right after a deploy point at a prompt or parser regression.

### Subscription lanes and their standby (grug#1811)

Elder's subscription tier can name more than one lane, asked in order. The first is `GRUG_SUBSCRIPTION_URL`, named by `GRUG_SUBSCRIPTION_LANE_NAME` (default `primary`). `GRUG_SUBSCRIPTION_STANDBY_URLS` adds more as comma-separated `name=url` entries, for example `standby=http://your-standby.internal:8080/v1/chat/completions`. Every lane takes the same bearer token. Unset, there is one lane and nothing changes.

A lane that could not answer (a transport failure or a 5xx) hands the same call to the next lane. A 429 or a spent allowance does not, because it opens the shared subscription breaker. Names are short role words (`[a-z][a-z0-9-]{0,31}`), never a hostname, because they go into logs. A URL is never logged. A bad, unnamed or repeated entry is skipped with `grug_subscription_standby_lane_skipped`, which names only its position and the problem. A standby outside the `subscription-lane` namespace also needs an egress rule in `k8s/networkpolicy.yaml`.

What to read:

- `elder_last_resort_tier_served` carries `lane`: the lane that answered.
- `elder_subscription_lane_failover` (INFO) is one lane down and the next one asked. Nothing to do while the standby serves.
- `elder_subscription_lanes_exhausted` (ERROR) is every lane asked and none answered, with `lanes` listing them in order. This is the line to page on.

### Elder: "Grug cannot read this pull request: 403 from GitHub"

Elder logs `elder_pr_read_forbidden` when GitHub denies its initial
`GET /repos/<owner>/<repo>/pulls/<n>` after one token refresh. The event includes
`install_id`, `repo`, `pr`, `head_sha`, `status`, and `github_request_id`.
The job ends as `pr_read_forbidden` without calling a model. When the job
has a queued head, Elder posts a failing check on that commit. If that
check fails to publish, the queue retries the job. Jobs without a queued
head record the denial in the log.

The original incident's specific cause is unconfirmed. Ask the owner of
the installation identified by `install_id` to open its GitHub App
configuration, confirm the affected repository is selected, and accept any
pending **Pull requests** permission grant. See [App permissions](app-permissions.md).

If the settings already grant access, reproduce the same GET from the
consumer's network using `get_install_token(install_id, force_refresh=True)`
with the default review purpose. Record the response status, GitHub request
ID, and `X-Accepted-GitHub-Permissions` header in the private incident record.
Use those details to check the token grant and the organization's IP policy
with the installation owner. After the GET returns 200, comment
`/grug improve` on the affected PR.

## Missed-delivery replay (#407)

The DoR/TPM check runs inline on the webhook. GitHub does not automatically
redeliver a failed webhook, so recovery is owned here:

- **Missing checks:** the poller scans recent open PR heads for enabled Chief
  and Elder checks, including events absent from the delivery log. Chief
  publishes inline and Elder goes to the same durable review queue as a webhook.
  A late webhook reuses a completed Chief check and the same Elder review
  snapshot. The broader stuck-check sweep is still a per-repo opt-in.
- **Automatic:** the `grug-poller` CronJob (every 15m) calls
  `delivery_replay.replay_since()` each tick — it lists App webhook deliveries
  via `GET /app/hook/deliveries`, and `POST .../attempts` re-sends every event
  (`guid`) that never got a 200-399 delivery. Idempotent: a `guid` whose
  redelivery succeeds is skipped next tick, and the redelivered webhook carries
  that `guid` as `X-GitHub-Delivery`, so the consumer's `claim_delivery`
  dedupes a second processing. (Note: `post_check_run` is NOT idempotent - it
  POSTs the Checks create endpoint - so correctness rests on the guid-skip +
  claim_delivery, never on re-posting being a no-op.)
- **Manual fallback** (force a replay now, or widen the window) — runs the same
  code inside a webhook pod (App SSM env already wired, no local creds needed):

  ```bash
  kubectl -n grug exec deploy/grug-webhook -- python replay_deliveries.py --hours 6
  # or an explicit window start:
  kubectl -n grug exec deploy/grug-webhook -- python replay_deliveries.py --since 2026-06-14T20:00:00Z
  ```

  Exit code is non-zero if any redeliver attempt errored. Default poller window
  is `GRUG_REPLAY_WINDOW_HOURS` (6h).

### Async SQS jobs need no replay (confirmed)

The async layers — `grug-rerun-jobs` (Elder re-runs) and `grug-cave-results`
(cave fallback) — are already outage-resilient and require **no** replay
mechanism: SQS persists each message until acknowledged, with a visibility
timeout + DLQ (redrive after maxReceiveCount). When the `grug-consumer` pod
recovers it long-polls and auto-drains the backlog (#368), and its fail-fast
startup self-check (#405) guarantees it only starts when AWS is reachable. So a
consumer outage delays — never drops — re-run / cave-result jobs.

## Tear-down + rebuild / disaster recovery

The app is fully reconstructable from code + SSM. There is no Lambda/ECR
bootstrap dance: rebuild = re-run the deploy pipelines.

**What persists (lives outside grug's Pulumi state):**
- App data — **Postgres `grug_kv`** (CNPG, managed in the private infra repo;
  survives a grug `pulumi destroy` entirely, since grug's Pulumi never owned it).
- SSM parameters seeded or managed outside the grug stack, including the GitHub App credentials and shared LLM keys.
- GitHub App registration + installations + branch-protection (github.com).
- The OKE cluster, in-cluster registry, and Cloudflare tunnel (private infra).

**What grug's `pulumi up`/`destroy` owns (recreated from code):** The dashboard
session signing key, KMS CMK
(`alias/grug-tokens`, 7-day deletion delay), SQS queues + DLQs, the cave-diffs
S3 bucket, IAM/OIDC roles, and Cloudflare DNS records (Datadog monitors and RUM
were removed in #1223). (A legacy DynamoDB table is still declared but is NOT
the app store — removal tracked separately.)

**Rebuild:** `iac.deploy.yml` (infra) then `deploy.k8s.yml` (app). Re-seed the
admin row if the database was lost: `infra/scripts/seed-admin.py` writes to
Postgres `grug_kv` (needs `GRUG_DATABASE_URL`); without it the allowlist gate
no-ops every PR. GitHub does not automatically retry failed webhooks. The
`grug-poller` replays failed App deliveries every 15 minutes, so recovery after
the rollout depends on that CronJob being healthy.

**KMS caveat:** OAuth tokens are envelope-encrypted under the CMK DEK; if the
CMK is destroyed + recreated, old encrypted tokens become unrecoverable and
users re-sign-in to re-encrypt. Zero impact for the admin-only user base.

## Observability

Datadog has been off on the hosted instance since 2026-10-05 (`GRUG_DATADOG_ENABLED`
is off by default in `services/_shared/datadog_switch.py`), and Pulumi-managed
Datadog monitors and RUM were retired in #1223. Active operational inspection
uses Kubernetes, Postgres, AWS SQS, and GitHub issues directly:

- **Pod status & logs:** `kubectl -n grug get pods -o wide`,
  `kubectl -n grug describe pod <pod>`, and
  `kubectl -n grug logs deploy/grug-webhook --tail=200` (also `deploy/grug-api`,
  `deploy/grug-consumer`, and `-l app=grug-poller`).
- **Queue depth & DLQs:** `aws sqs get-queue-attributes --attribute-names ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible --queue-url <url>` and `aws sqs receive-message --queue-url <dlq-url>`.
- **Database state:** query Postgres `grug_kv` via `GRUG_DATABASE_URL` (e.g., `INST#`, `PUBLISH_RETRY`, `ELDER_BENCH`, `LEDGER#` rows).
- **Operator alerts:** dead LLM backends open one GitHub issue per backend per UTC day on `GRUG_OPERATOR_ALERT_REPO` (`quadseven/grug`, label `loom:factory`). A repo the App has not been able to see for 24 hours opens one there too, titled `[grug] The App can no longer see some repos (since <day>)`, with the repo's numeric id (#2362). Put the repo back under the App's repository access, or add its id to `GRUG_REPOS_OFF_ON_PURPOSE` in `k8s/poller-cronjob.yaml`; the next poller run closes the issue. The check-run reconciler skips the ids in that setting too, in every installation: no missing check is started there and no stuck one is closed. Take the id out again when the repo comes back.
- **Pulumi state + CF dashboard:** via the operator's Pulumi org + Cloudflare account.

## Kept signals (#1699)

The few metrics worth keeping once Datadog is gone. The table lives in code
as `KEPT_SIGNALS` in `services/_shared/observability.py`; a unit test pins
that no kept signal carries a per-request, per-runner, per-branch, per-PR,
per-repo or per-install tag (unbounded cardinality). Emitters go through the
vendor-neutral `MetricsBackend` seam; the default is a no-op, and DogStatsD
is one implementation, selected only while the Datadog switch is on. No
replacement backend is chosen or wired yet.

Traces and model-call spans go through `TracingBackend` in the same module,
with the same default and the same switch. `observability.py` is the only
service module that imports the vendor's tracer, and a test holds it there. A
new backend is installed with `set_metrics_backend` and `set_tracing_backend`;
the queue-depth sweep and the enforcement gauge then reach it with the Datadog
switch off.

| Name | Type | Allowed tags | Why kept | Emitted today |
|---|---|---|---|---|
| `grug.review.outcome` | count | `outcome` | Review outcomes (posted, degraded, failed): the error rate | yes |
| `grug.review.latency_ms` | gauge | `backend` | Review latency per backend | yes |
| `grug.elder.tier_served` | count | `tier`, `backend`, `model` | Which backend tier answered a review | yes |
| `grug.github_api.error` | gauge | none | Backend (GitHub) call outcome: 1 on error | yes |
| `grug.sqs.messages_visible` | gauge | `queue` | Queue depth | yes |
| `grug.sqs.stalled` | gauge | `queue` | Queue age proxy: work waiting and nothing claimed | yes |
| `grug.elder.degenerate_empty_review` | count | `backend`, `model` | A degraded review: empty model output | yes |
| `grug.review.degraded` | count | `reason` | Degraded-review reasons, one closed set | yes |

`model` is the configured model list (small and fixed), not free text.
Webhook up is kept too, as an outside check of `/livez` and not as a metric:
it is the one signal that shows GitHub's deliveries arrive. Still open: that
check and the backend that receives these (operator decisions).

## Service tags

Manifests retain `service:` tags (`grug-api` / `grug-webhook` / `grug-consumer`
/ `grug-poller`), `env:prod`, and `version:<image-sha>` for optional opt-in
when `GRUG_DATADOG_ENABLED` is set truthy (`services/_shared/datadog_switch.py`);
Datadog shipping is off by default.

## Architecture decisions

### Sync-vs-async route handlers

`receive_github_webhook` is **`async def`** (it `await request.body()` so HMAC
verifies the raw wire bytes; a sync `def` with `Body(...)` lets Pydantic
JSON-decode before bytes-validation and 422 before HMAC runs — see the comment
in `main.py`). Because it is `async def`, its sync I/O does NOT get Starlette's
`run_in_threadpool` offload — it would run directly on the event loop.

**On k8s this is a live concern, not a free invariant.** Under Lambda there was
one invocation per warm container, so the loop had no peer coroutines to starve.
A uvicorn pod serves **concurrent** requests on one loop, so a slow sync call in
the async handler delays peers, stretching their ACK toward GitHub's ~10s
timeout. So the ACK-path sync calls are offloaded with
`await asyncio.to_thread(...)` (#371): the SSM secret fetch and `dispatch` (its
remaining sync httpx/store work) run in a worker thread — the same offload
`cf_auth.py`'s middleware uses. The heavy Elder review is offloaded before ACK onto
the durable SQS review queue (`grug-rerun-jobs.fifo`, consumed by `grug-consumer`
when `GRUG_ELDER_DURABLE_QUEUE=1`; see `#elder-async-offload`), while the legacy
in-process worker is compatibility-only when `GRUG_ELDER_DURABLE_QUEUE` is absent
or false. Any NEW sync I/O added to this handler must be wrapped
the same way (or moved to `httpx.AsyncClient` + `aioboto3`). (Originally #68;
re-opened by the k8s move, fixed in #371.)

### Shared modules (services/_shared/)

The cross-service modules (adapters, ports, personas, github_app_auth,
observability, clients, ...) live ONCE in `services/_shared/`, a PYTHONPATH
root both images and both test suites add after the service dir (#77,
ADR-0014 - supersedes the ADR-0001 mirror discipline and its drift-lint).
Import paths are unchanged (`from adapters.install_store import ...`). Edit
the shared copy; NEVER create a same-relpath file under `services/api/` or
`services/webhook/` - it would silently shadow the shared module for that
service (guarded by `tests/test_shared_no_shadowing.py` + the
mirror-discipline attester). Per-service files (main.py, rerun.py, dispatcher/consumer, auth/,
crypto/, sast_benchmark/, spark_cave/) stay in their service tree.

<a id="roles-anywhere-credential-path-grug-poller-tracer-388"></a>

## Roles Anywhere credential path (fleet-wide, #388/#389)

EVERY grug workload (api, webhook, consumer, poller) runs on cert-derived
short-lived AWS creds (ADR-0008; #388 tracer -> #389 rollout): the
cert-manager Certificate `grug-pki` (CN=grug, 6h/renew-4h, Secret
`grug-pki-tls`) + `aws_signing_helper` (baked into BOTH images) via SDK
`credential_process` (`AWS_CONFIG_FILE=/etc/grug-aws/config`, ARNs seeded
from SSM `/infra/roles-anywhere/...` at deploy). Each service proves the
identity at BOOT (`aws_identity.prove_roles_anywhere_identity` - asserts
the ra-grug session, fails the pod loud) and the poller re-proves every
15m tick. Check `kubectl -n grug get jobs -l app=grug-poller` and
`kubectl -n grug logs -l app=grug-poller` to verify credential health.
The #389 retirement REMOVED the static key, the reserve Secret, and the
#386 rotator - this is the ONLY credential path.

- **Rollback / recovery (post-retirement)**: the static key, its
  reserve Secret, and the #386 rotator NO LONGER EXIST - Roles Anywhere
  is the only credential path. If the cert path breaks fleet-wide:
  1. Fastest: fix the cert path (Certificate Ready? ClusterIssuer? the
     intermediate in the tls.crt bundle? RA outage?). All three Deployments
     (`grug-api`, `grug-webhook`, `grug-consumer`, each at 2 replicas) roll
     with `RollingUpdate` (`maxUnavailable: 0`, `maxSurge: 1`), so existing
     ready pods keep serving while a broken rollout stalls.
  2. Full fallback: revert the retirement PR (restores the Pulumi
     user/AccessKey/SSM params + deploy seed), run the pulumi-up, then
     redeploy and flip the affected workload (envFrom the reseeded
     Secret + drop AWS_CONFIG_FILE). The PR #504 drill proved the flip
     mechanics both ways while the reserve existed.
- **Cutover blast radius**: `grug-api`, `grug-webhook`, and `grug-consumer`
  all run 2 replicas with `RollingUpdate` (`maxUnavailable: 0`, `maxSurge: 1`)
  — a fleet-broken cert path blocks the new surge pod while old pods keep
  serving or consuming until fixed or rolled back.
- **"Untrusted certificate. Insufficient certificate"** from Roles
  Anywhere = the leaf lost the `digital signature` usage (the
  private-tracker gotcha). Check `kubectl -n grug get certificate
  grug-pki -o yaml` usages; `test_pki_manifests.py` pins them in CI.
- **Deploy failed AFTER the seed step** (ARN lookup/sed/apply): the
  cluster is in the split-secret half-state - grug-secrets is keyless,
  manifests still old. Running pods keep their baked env; do NOT
  restart api/webhook/consumer pods, just fix and re-run deploy.k8s
  (the seed is delete-then-create idempotent).
- **The 15m canary**: every poller tick starts with an UNGUARDED
  `sts get-caller-identity` (`roles_anywhere_identity_proven` in
  `kubectl -n grug logs -l app=grug-poller`, with the assumed-role ARN). A
  broken/expired cert or a bypassed chain crashes the Job, which shows as
  `Failed` in `kubectl -n grug get jobs -l app=grug-poller`. No news from this
  log line = the cert path is dead, not idle.
- **Cert not issuing**: `kubectl get clusterissuer pki-intermediate` must
  be READY (shared PKI, infrastructure repo); then describe the
  Certificate for cert-manager events.

## Elder (code-reviewer) persona — end-to-end verification

Elder ships in advisory mode by default. After a deploy that changes
`dispatcher.py` / `dispatch.py` / `llm_client.py`, verify on a real PR.

**Prerequisites:** SSM `/infra/llm/{poolside,openrouter}_api_key` loaded and
readable by the Elder workloads; `code_reviewer_enabled=True` and
`code_reviewer_blocking=False` on the test repo's RepoConfig (defaults).
Production manifests must show `GRUG_ELDER_DURABLE_QUEUE=1` and
`GRUG_ELDER_SETTLE_SECONDS=5` on `grug-webhook` (`k8s/webhook-deployment.yaml`),
plus `GRUG_REVIEW_BACKEND_PRIORITY=subscription`, `GRUG_REVIEW_DEPTH=tiered`
(or `deep` only during a deliberate dual-arm rollback), and
`GRUG_OPENROUTER_REVIEW_MODEL=nvidia/nemotron-3-ultra-550b-a55b:free`
on `grug-webhook`, `grug-consumer`, and `grug-poller`
(`k8s/webhook-deployment.yaml`, `k8s/consumer-deployment.yaml`,
`k8s/poller-cronjob.yaml`), and `GRUG_DISABLED_BACKENDS=openrouter,poolside,free-pool` on
those three and on `grug-api` (`k8s/api-deployment.yaml`; parity with live
manifests is enforced in CI by `infra/scripts/attest_ops_docs_sync.py`).

**Steps:** open a small PR on a Grug-installed repo and leave its head unchanged
for at least the settle window. Verify via `kubectl -n grug logs` (1) webhook
log `elder_review_enqueued`, (2) consumer log `elder_review_settling`, (3)
consumer log `llm_tiered_escalation` with `escalate=false` for ordinary small
PRs (reasoner only when escalate is true), and (4) the Elder check-run
(`neutral` in advisory mode) plus any inline `(file, line)` findings. The
consumer's `code_reviewer_dispatched` / `elder_review_durable_done` logs must
carry the stable head and final result. Inference starts only after the quiet
window (Swift Hunt shortens it for tiny PRs).

**Failure-mode checks (via `kubectl -n grug logs deploy/grug-webhook` / `deploy/grug-consumer`):**
no check-run -> grep `code_review_fetch_or_parse_failed|code_review_check_run_publish_failed|code_review_degraded_publish_failed`;
neutral+"skipped" -> grep `code_review_llm_degraded` (which backend kind);
findings but no inline review -> grep `code_review_review_publish_failed`
(independent surface; the line carries `status`, `body` (GitHub's error text)
and `permanent`. `permanent:true` is a deterministic 4xx - typically a 422
for a comment outside the diff - and the job completes with
`result:review_rejected` instead of redriving (#770); `permanent:false` is a
5xx/transport/429 and redrives as `publish_failed`); webhook 500 -> grep
`tpm_dispatch_unhandled|code_review_dispatch_unhandled` (last-resort guards,
empty in steady state).

**Auto-pause checks (grug#1188):** a push that got no Elder check while
others did -> grep `elder_autopause_held_push` in `deploy/grug-webhook` logs
(the PR is paused; the note on the PR names `/grug resume` and `/grug review`).
A pause that should have engaged but did not -> grep
`elder_autopause_gate_failed` (store error, failed open to review) or
`elder_autopause_note_failed` (note did not post, pause lifted again). Set
`GRUG_ELDER_AUTOPAUSE_PUSHES=0` on `grug-webhook` to turn auto-pause off;
`GRUG_ELDER_AUTOPAUSE_WINDOW_MINUTES` sets the window (defaults 5 pushes / 10
minutes).

**Security-suite checks (SAST/SCA/secret/IaC):** the four candidate sources
are best-effort - a detector failure returns `()` and never breaks the core
review, which also means a silently-broken detector looks like "no findings."
Verify after deploys that touch them: open a test PR adding a known-bad line
(e.g. a fake `AKIA...` key, or `privileged: true` in a YAML) and confirm the
finding posts. Engine issues surface in consumer logs as
`sast_semgrep_binary_missing` or `sast_semgrep_failed`; the judge failing
CLOSED (all candidates suppressed) shows `findings_count` drop to zero with
`judge_verdicts_unparseable`. Recall/precision baseline lives at
`services/webhook/sast_benchmark/baseline.json` (re-record via the
`benchmark.sast` workflow, record mode).

**Guard planted-corpus measurement:** Run `python guard_sast_counts.py --image-digest sha256:<full deployed consumer image digest> --output /tmp/guard-sast.json` as the command of a one-off Job pinned to that same consumer image digest. Give the Job the consumer's normal judge configuration and service identity; collect its JSON from stdout or the output file. The image includes the planted Python, YAML, and Swift fixtures from `services/webhook/sast_planted_corpus.py`. This command uses Guard's scanner and exploitability judge, checks `paths.scanned` for every planted file, and exits without a report if the scan or any judge batch is incomplete. Record the image digest, per-language `planted`, `candidates`, and `guard_findings` counts, and all `swift_paths_scanned` in the recorded-measurements list below. Use a Job, not an exec into the running consumer pod. The packaged way to run it is `scripts/measure_guard_sast.py`, from any environment holding the k8s-prod binding (the same one `deploy.k8s.yml` runs under): it reads the consumer's pinned image ref from the live Deployment, renders the one-off Job from the Deployment's OWN pod template pinned to that digest — service account, envFrom, volumes, and securityContext inherited verbatim, so there is no second env copy in this repo to drift — applies it, waits, collects the JSON report from the Job logs, prints it, and deletes the Job. No kubectl exec; the only writes are one Job create and its deletion (on failure the Job is left for evidence and `ttlSecondsAfterFinished` cleans it within an hour). Pass `--output FILE` to keep the report for comparison. The workflow `report.guard-sast.yml` runs exactly that under the k8s-prod environment, on a manual dispatch from main, and puts the report in its log and job summary.

Recorded measurements (compare a rule change by running `scripts/measure_guard_sast.py --output <new-report>.json` again and diffing the new report against the previous one; every report carries its `opengrep_version`, and counts are only comparable within one engine version):

- 2026-12-12, scan gate only (pre-judge, source mode from a repo checkout — NOT the deployed image): opengrep `1.27.1` (the Dockerfile-pinned engine build) over all 11 planted fixtures through `scan_candidates` — python 2/2 planted files produced candidates, yaml 3/3, swift 6/6; every planted path appeared in `paths.scanned`, all six Swift paths (`Sources/AuthService.swift`, `Sources/Cache.swift`, `Sources/Files.swift`, `Sources/Hasher.swift`, `Sources/Runner.swift`, `Sources/Session.swift`); zero `sast_opengrep_files_not_scanned` / `sast_opengrep_files_unscanned` lines. Reproduce from `services/webhook` with the pinned engine on PATH: `python guard_sast_counts.py --scan-only`. The engine-backed `test_scan_gate_through_the_real_engine_matches_the_recorded_numbers` pins these numbers and fails when a rule, runner or engine change moves them, pointing here.
- Deployed-image judge-gated counts: none recorded yet. Judge-gated counts recorded from a repo-side fallback (same harness and corpus; the judge carried by the shipped #2064 Cave fallback pointed at an operator-supplied endpoint, a deviation its report names) exist on the ticket — but a run ON the deployed digest itself is still pending: one-off Jobs pinned to consumer digest `sha256:ae70192913015b1ed4eb266533e07580c9564c799001e24eae337f642ed5ca08` (2026-12-08, no exec) completed the scan gate — every planted file reached `paths.scanned` — but the exploitability judge refused every batch (`judge_backend_failed`: the SaaS pick is switched off in production, #2047). A refused judge is not a zero, so no counts are recorded from those runs. Once a judge backend is usable (or the fallback endpoint is supplied to an in-cluster run), run `scripts/measure_guard_sast.py` and record its report's digest, per-language `planted`/`candidates`/`guard_findings`, and `swift_paths_scanned` here.

**Guard planted-corpus measurement — recorded run (2026-12-12, #1704).** The
deployed consumer image was `grug-webhook@sha256:4825a207714ed45e6e60ddd0a584ee875018c39949202e11e81df33a8cd58c63`
(build commit `8b2ab25f`). Neither execution venue the procedure requires was
reachable from the measuring pod — one-off Jobs (`kubectl auth can-i create
jobs.batch -n grug` → no) and a workflow pinned to the digest (the pushing
identity holds no `workflows` permission, so the workflow file could not even
be pushed) — and the registry plus the in-cluster `spark-gateway` are not
routable from it. `scripts/guard_sast_planted_local.py` stood in: the same
`guard_sast_counts.measure` (same corpus, `scan_candidates`, judge prompt,
redaction and parsing) on a tree whose `services/` is byte-identical to build
commit `8b2ab25f` (`git diff 8b2ab25f HEAD -- services/` empty), the
Dockerfile-pinned opengrep `1.27.1`, Python `3.13` (the image base is
`python:3.13-slim`), and the judge env the consumer had
then (`openrouter:paid`, `poolside` and `free-pool` switched off). The merged
script verifies that reconstruction itself before it runs — the engine's
reported `--version` and the binary's sha256 against the `services/Dockerfile`
pins, and the interpreter's major.minor against the image base — and refuses
to run otherwise; the recorded run predates that in-script check, and its
report JSON carries the engine's `opengrep_version` for comparison.
The deployed SaaS refusal fired exactly as in production
(`judge_backend_failed backend=poolside kind=BackendDisabledError`, before any
network request) and the shipped #2064 Cave fallback carried the
11-candidate batch — pointed, for this run only, at an operator-supplied
OpenAI-compatible endpoint (`glm-5.3-flash`) because the gateway was
unreachable; the report JSON names that judge-route deviation. Result: python
2 planted / 2 candidates / 2 guard findings; yaml 3 / 3 / 3; swift 6 / 6 / 6;
all six planted `Sources/*.swift` paths in `paths.scanned`; zero
`sast_opengrep_files_not_scanned` lines; two consecutive runs produced
byte-identical reports. A later rule change re-running this baseline should
use the in-cluster procedure first and fall back to the script only if the
venue is still unreachable.

### Elder async offload + self-recovery

<a id="deploy-rollback"></a>
## Deploy rollback (#499, ADR-0017)

Two paths, both re-applying the `grug-last-good` ConfigMap anchor (the
digest pair that was running before the last deploy) - no rebuild:

- **Automatic**: every deploy anchors, applies, then runs a synthetic
  (health probes, a signed ping through the full auth stack, 60s
  zero-restart soak). If the APPLY or the SYNTHETIC fails, the deploy
  rolls itself back, annotates
  `grug.dev/image-source=rollback-last-good`, emits `grug.deploy.rollback`,
  and fails the run. The bad merge is STILL ON MAIN - revert or fix
  forward, then let the next deploy re-prove itself.
- **Contract**: auto-rollback restores the previous digests AND the
  pre-seed grug-secrets snapshot (with forced pod restarts); k8s/
  manifest regressions are NOT undone (the step warns when the merge
  touched k8s/) - revert + redeploy for those. The manual path is
  image-only (no snapshot exists in a later run).
- **Manual one-click**: Actions -> deploy.rollback -> Run workflow (main).
  Re-applies the release that was running BEFORE the latest deploy - use
  it when the current release is bad, INCLUDING a bad release that
  passed the synthetic. NOTE a "drill" genuinely reverts one release
  (not a no-op): roll forward afterwards with Actions -> deploy.k8s ->
  Run workflow.

Verify state after either path: `kubectl -n grug get deploy -o
jsonpath='{range .items[*]}{.metadata.name}: {.metadata.annotations.grug\.dev/image-source}{"\n"}{end}'`
and check the anchor with `kubectl -n grug get configmap grug-last-good -o yaml`.

<a id="elder-async-offload"></a>

**Queue-depth inspection (#379):** when `GRUG_DATADOG_ENABLED` is truthy, the
consumer polls SQS attributes for all six grug queues (defined in
`infra/pulumi/__main__.py` and probed in `services/webhook/consumer.py`) every
300s as configured in `k8s/consumer-deployment.yaml` (#2259) and feeds the kept
`grug.sqs.messages_visible` and `grug.sqs.stalled` signals (Datadog monitors
were retired in #1223). The switch is unset in the consumer manifest and in
the deploy workflow's secret seed, so the hosted deployment currently emits
no queue gauges and makes no telemetry probes. Inspect queue depth and DLQs
directly with AWS CLI:

```bash
aws sqs get-queue-attributes --queue-url <queue-url> \
  --attribute-names ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible
aws sqs receive-message --queue-url <dlq-url>
```

Check `kubectl -n grug logs deploy/grug-consumer | grep queue_depth_probe_failed`
for botocore error `code` values (`AccessDenied` means the `ra-grug` IAM grant
regressed) and `kubectl -n grug get pods -l app=grug-consumer` (or with
`--field-selector status.phase!=Running` to surface evicted/unhealthy replicas)
if queues are not draining.

Off the webhook ACK path (#272, k8s mechanics #368): the sync handler ACKs
GitHub in under 10 seconds after writing a snapshot-scoped `kind=review`
message to `grug-rerun-jobs.fifo`. Snapshot identity covers base SHA, head SHA,
title, and body; FIFO ordering is per PR. The webhook stamps a 5-second settle
duration (`GRUG_ELDER_SETTLE_SECONDS=5` in `k8s/webhook-deployment.yaml`). The
consumer fetches the current PR
and leases that snapshot, waits, then fetches it again. If code, base, or
intent changed, the consumer enqueues the freshly fetched eligible snapshot,
releases the stale lease, and publishes nothing from stale input. A stable
snapshot continues through tiered inference (`GRUG_REVIEW_DEPTH=tiered`)
against the immutable base/head compare. The dispatcher checks the full
snapshot and open/non-draft eligibility before inference and again before
publication. Review messages renew both their SQS visibility and ownership-token
database leases every 120 seconds. A dead worker's expired lease is reclaimable;
a completed snapshot leaves a 30-day tombstone. Model, freshness-check, or
publication failures release the owned lease and raise so SQS redrives the
message. Four bounded workers per pod (`GRUG_RERUN_WORKERS=4` across
`replicas: 2` in `k8s/consumer-deployment.yaml`, 8 total; parity enforced in CI
by `infra/scripts/attest_ops_docs_sync.py`) consume separate per-PR FIFO groups,
so one large review cannot globally block unrelated reviews or `/grug ask`.
Repeated failures reach the rerun DLQ.

- **Elder async-offload failures (`elder_enqueue_failed`):** inspect
  `kubectl -n grug logs deploy/grug-webhook | grep elder_enqueue_failed`. If
  the durable message was not accepted, check the webhook's
  `GRUG_RERUN_QUEUE_URL`, Roles Anywhere session, and SQS grant. There is no
  synchronous fallback because preserving the GitHub ACK budget is the stronger
  contract. The request returns 5xx so GitHub records a failed delivery; GitHub
  does not retry it automatically. Confirm the 15-minute delivery replay poller
  is healthy (`kubectl -n grug get jobs -l app=grug-poller`).
  `elder_job_unhandled` now indicates only the local-thread compatibility path
  (`GRUG_ELDER_DURABLE_QUEUE` absent/false).
- Review never appears, no enqueue failure -> follow the snapshot through
  `elder_review_enqueued`, `elder_review_settling`, then one of
  `elder_review_durable_done`, `elder_review_stale_snapshot_cancelled`, or
  `elder_review_duplicate_snapshot_skipped` in `kubectl -n grug logs`. A
  consumer exception leaves the message for visibility redrive; persistent
  failures land in the rerun DLQ (inspect with `aws sqs get-queue-attributes` /
  `receive-message`). A diff fetch GitHub answers with 406 and error code
  `too_large` (the PR is past its diff size limit) is not retried: it completes
  with a `diff_too_large` check telling the author to split the PR (#1047) —
  concluding `failure` in `BLOCK` mode (failing closed so a required check
  cannot pass unreviewed) and `neutral` only in `WARN` mode. Other 4xx on the
  diff fetch still redrive.
- `consumer_review_deadline_near` names a review, with `repo` and `pr`, that has
  used 90% of `GRUG_REVIEW_JOB_TIMEOUT_S` and still runs. It comes once per
  delivery and changes nothing; the next step is the line below.
- `consumer_review_deadline_exceeded` means an Elder worker exceeded
  `GRUG_REVIEW_JOB_TIMEOUT_S`. The review then has 180 seconds
  (`REVIEW_CANCEL_GRACE_S`) to stop or to finish publishing; a pod restart
  follows only if it does neither. Before restarting, the watchdog spends up to
  20 seconds closing pending Elder checks for the expired jobs with a
  `review_timeout` summary. The SQS messages remain eligible for redelivery.
  Look for `elder_review_timeout_publish_failed` or
  `consumer_review_timeout_publish_budget_exceeded` if a check stays pending.
- `elder_review_snapshot_claim_busy` or `elder_rerun_claim_busy`, followed by
  `consumer_job_not_due`, means a delivery met the claim of a review that still
  runs or was killed. The message is hidden for `hide_s`, until the claim has
  expired (at most 1200 seconds after its last renewal), and spends one
  delivery. Later jobs in the same queue group wait behind it.
- A Python file over 512 KiB is not parsed for complexity, criteria coverage or
  the docstring and test offers, and the review names it with the reason. The
  log has `code_review_complexity_not_measured` and
  `code_review_criteria_not_judged` with path and size. Its enclosing
  signatures are read by one parse at a time per pod; after 30 seconds of
  waiting, `giant_source_parse_not_run` is logged and the prompt says that the
  scope is unknown.
- `consumer_memory` comes every five minutes. `blocks` or `c_used_mib` rising
  at quiet points means the process keeps something; only `c_free_mib` high
  means the C allocator keeps freed memory. A figure that could not be read is
  null and named in `failed`.
- `elder_cohorts_resumed` counts the cohorts a private review reused from an
  earlier pass and those left to review (#2342). The automatic re-runs of one
  review keep their cohorts when the linked ticket is edited in between, and
  `reused_by_job` counts those that read the earlier text; a
  push, an edited title or description and a command read the ticket again.
  `elder_cohort_store_unavailable` means the database refused, and that pass
  reviewed every cohort.
- **Elder fallback failed:** the cave fallback is LIVE
  (ADR-0005, #310/#316/#313). A one-cloud failure is visible as a provisional
  partial review and is retried rather than marked complete.
  `code_review_llm_degraded` with `kind=all_failed` in
  `kubectl -n grug logs deploy/grug-consumer` means no cloud pass produced a
  usable response and the Cave path is needed. Check API credit/key/timeout
  health and open `GRUG_OPERATOR_ALERT_REPO` issues before treating repeated
  cloud failure as normal. If the backstop also fails (Cave answered degraded,
  fallback enqueue failed, queue URL missing, or a big diff couldn't spill to
  S3), investigate the `grug-cave-connector` pod, the egress relay, the Cave
  host, and the cave DLQs via `aws sqs`. Re-run the errored Activity row from
  the dashboard once the Cave recovers.

### Elder prompt A/B experiment (#191)

<a id="elder-prompt-experiment"></a>
Two arms remain: **v1** (precision) and **v2** (recall). Production runs
`GRUG_REVIEW_DEPTH=tiered`, while in `fast` mode `select_prompt_variant` reads
`/grug/elder-prompt-experiment` (`off` | `split` | `all_v2`) and records
`variant_id` (on the LLMObs span only if `GRUG_DATADOG_ENABLED` is truthy).

**Check cell balance before a fast-mode experiment** - bucket the allowlisted
installs by `(primary backend, variant)`. The install IDs live in Postgres
`grug_kv` (not DynamoDB); query the `INST#...:META` rows and bucket each id as
`b=(id%2==0?poolside:openrouter)`, `v=((id//2)%2==1?v2:v1)`. Aim for all four
cells before trusting a fast-mode result. Deep-mode samples are dual-backend v2
and must not be mixed into that comparison.

**Flip the arm** (no redeploy; `ignore_changes=["value"]` keeps Pulumi off it):
```bash
aws ssm put-parameter --name /grug/elder-prompt-experiment --region us-east-1 \
  --type String --overwrite --value split   # or: all_v2 | off
```
The mode is `lru_cache`d per pod, so a flip takes effect on the next pod
recycle. In a deliberate fast-mode experiment, restart both review-capable
deployments (`kubectl -n grug rollout restart deploy/grug-webhook
deploy/grug-consumer`) before trusting the split. A garbage value logs
`prompt_experiment_mode_unrecognized` and degrades to `off`.

**Historical arm-up record (2026-06-10, #276):** the population was one install
(`poolside x v2`; other cells empty), so the notebook comparison was temporal:
[DD notebook #14750419](https://app.datadoghq.com/notebook/14750419). That record
predates the deep dual-backend default and is not evidence about the current
ensemble. Cave-fallback reviews still carry no `variant_id`; exclude them from
any prompt-arm analysis.

### Elder feedback learning

Each posted Elder inline comment stores the redacted finding, reviewed SHA, PR
author, and all model-origin span IDs for 30 days. On new records the poller
checks each reactor through GitHub's collaborator-permission endpoint and
trusts only users with `write` or `admin` access. A changed verdict:

1. submits `human_verdict` to every model span that produced the finding;
2. upserts a stable `grug-elder` row in the repository ledger; and
3. recomputes the bounded practice and few-shot caches used by later reviews.

A thumbs-up becomes positive practice/few-shot evidence. A thumbs-down records a
false positive and removes it from positive examples, but never creates a
suppression (ADR-0026): a rule that quiets Elder comes only from a reasoned reply
by a person who did not write the PR, and it lapses after 90 days unless
re-affirmed. Reactions by Apps or by users without write access do not annotate
or train.
Legacy records without capture metadata remain observable under the old DD-only
behavior and never auto-train.

Inspect `reaction_poll_cycle`, `reaction_submit_or_persist_failed`, and the
repo's `LEDGER#<owner/repo>` rows when feedback is not appearing. The ledger
write and cache refresh happen before `last_verdict` advances, so a transient
store failure retries the idempotent learning update on the next poll.

### Escape ledger sweep

Capture the last 90 days of merged correction candidates before the offline
sweep. The capture fetches merged fix, revert, hotfix and regression PRs plus
explicitly linked originating PRs, including origins older than 90 days. It
reports candidates with no explicit origin link and origins whose review scope
has not been supplied. Do not turn unknown review coverage into empty arrays:
that would classify an unverified PR as `not-reviewed`.

```bash
cd services/webhook
PYTHONPATH=../_shared python3 -m escape_capture --repo quadseven/grug \
  --output snapshot.json
```

The capture does not infer which files Elder read from the PR's file list.
After reviewing the actual review evidence, provide a JSON object keyed by
originating PR number. Each value has `reviews` and `findings` arrays as
described below; use two empty arrays only when no review is confirmed. Re-run
the capture with `--review-evidence evidence.json` to include those records.
Some reverts are planned rollbacks rather than escaped defects. Record those
as a JSON object mapping correcting PR numbers to concrete reasons and pass
`--excluded-corrections exclusions.json`; they remain visible in the snapshot
but the sweep does not create escape rows for them.
A candidate with no explicit origin link needs adjudication: read the
correction and the earlier diffs, then either exclude it with a reason (above)
or name its origin. Record origins as a JSON object keyed by correcting PR
number, each value `{"origin": <pull number>, "reason": "<why this PR
introduced the defect>"}`, and pass `--adjudicated-origins adjudicated.json`.
The capture fetches each named origin, even one older than 90 days, and the
sweep traces it with link `adjudicated`, which the ledger row's evidence
records. An adjudication on a correction that already has an explicit link,
one without a reason, or one naming an unmerged PR is refused. The capture
report's `unadjudicated_candidates` lists what is left; the 90-day
classification is complete when that list is empty.
Keep the snapshot and preview with the source evidence. The sweep reads local
files and writes new ledger rows to stdout.

```bash
cd services/webhook
PYTHONPATH=../_shared python3 -m escape_sweep snapshot.json \
  --ledger ../../logs/review-ledger.jsonl > escape-rows.jsonl
```

The snapshot is a JSON object with `repo`, `as_of`, `pulls`, and
`review_evidence`. Use offset-aware ISO timestamps. Each pull contains
`number`, `merged_at`, and `files`, with optional `title`, `body`, and
`commit_messages`. Include the originating PRs even if they predate the
90-day window. An optional `commit_pulls` object maps referenced commit
SHAs to pull numbers.

Key `review_evidence` by originating pull number. Each entry has
`reviews` containing `source` (`elder` or `deterministic-lane`) and
`seen_paths`, and `findings` containing `path`, `finding_class`, `verdict`,
and `reviewer`. Use two empty arrays only when the evidence confirms no
review took place. Omit the entry when evidence is incomplete. The sweep
reports those correcting PRs on stderr. Review the rows before adding them
to the ledger. Repeat with the updated ledger to skip recorded corrections.

For a retrospective cohort report, run this from `services/webhook`:

```bash
PYTHONPATH=../_shared python3 -m escape_weekly snapshot.json \
  ../../logs/review-ledger.jsonl escape-rows.jsonl
```
It groups origin PRs by their UTC merge week and reports accepted escaped PRs
per 100 merged PRs, separately for agent and human authors. A PR with multiple
fixes counts once. Unknown authors appear separately. This is a preliminary
observed rate until the unlinked correction candidates and missing review
evidence in the capture report have been adjudicated. Recent cohorts have less
time to exhibit a fix, so compare only cohorts with equal follow-up windows.

When a correction changes several files, adjudicate the actual defect path
before classifying review coverage. An optional `defect_paths` snapshot object
maps the correcting PR number to a nonempty array of changed paths that carried
the defect. The sweep rejects paths the origin and correction did not both
change. Review of another shared file does not count as seeing the defect.

#### Escaped-origin replay set

`elder_eval/escape_replay.ndjson` holds the traced originating PRs, each pinned
to its reviewed head, and `elder_eval/escape_controls.ndjson` holds one clean
control per origin: merged within ten days of it, passed by Elder with no
marking, and with no later captured correction on its source files. That is
evidence of no known escape, not proof. Both files are `.ndjson` so Elder
reads them in review; it skips `.jsonl` as bulk data. Scoring matches the finding class, not
the exact defect. Run it with the thermal pacing described below:

```bash
python -m elder_eval --jsonl elder_eval/escape_replay.ndjson \
  --clean-controls-jsonl elder_eval/escape_controls.ndjson --backend cave
```

### Elder replay eval, run locally (grug#916)

`make elder-eval` replays the committed ledger corpus and scores catch
rate vs noise. Two things about running it by hand have cost real
debugging time; both are prerequisites, not optional polish.

**1. `GITHUB_TOKEN` is mandatory.** Each case costs several GitHub API
requests, not one: an anchored case (#545) pays base-sha +
fix-commit-parent + compare on top of the diff fetch, and the corpus
names this repo under its PRE-RENAME owner, so every one of those pays a
301 that also spends quota. Measured on the committed corpus:

```
18 cases -> 96 GitHub API requests (47 of them redirects)
anonymous budget: 60/hr
```

An anonymous run therefore does not fail cleanly - it scores the prefix
of the corpus that fits, 403s the rest, and prints a catch rate over
whatever survived. That is how grug#916's "10 of 18 errored, catch 0.19"
was produced and briefly read as a backend quality signal; the 10
errored cases never reached a backend at all. The CLI now refuses to
start without a token (`--allow-anonymous` to override deliberately):

```bash
export GITHUB_TOKEN="$(gh auth token)"
```

**2. `--production` needs the Cave gateway, which is in-cluster only.**
`GRUG_CAVE_GATEWAY_URL` is `http://spark-gateway.spark-gateway.svc:8080`
- not resolvable from a laptop. Port-forward it and point the eval at
the local end:

```bash
kubectl port-forward -n spark-gateway svc/spark-gateway 18080:8080 &
export GRUG_CAVE_GATEWAY_URL=http://127.0.0.1:18080
export GRUG_CAVE_REVIEW_MODEL='qwen3-coder-next:q8_0'
export GRUG_CAVE_REASONER_MODEL='spark:warm-any'
export GRUG_CAVE_JUDGE_MODEL='spark:warm-any'
# match whatever the live deployment runs:
#   kubectl get deploy grug-consumer -n grug -o yaml | grep GRUG_CAVE
make elder-eval ARGS="--production"
```

**3. Read the `backend(s) that actually answered` line before trusting a
`--production` number.** With `GRUG_REVIEW_BACKEND_PRIORITY=subscription` the
chain degrades WITHOUT erroring: a tier-1 timeout is caught and control
falls through to the Cave arms, so the case still scores and the report
still says "production". A run whose attribution line names only `cave`
measured Cave, whatever the priority env said - the report now flags
that case explicitly rather than leaving it to be inferred.

Note the instrument's own resolution. `sast_benchmark.runner._post`
records two identical runs of the same 18 cases against the same model
scoring **0.30 and 0.17** (2026-08-15) at `temperature=0`, and
`compare_to_baseline` carries a 0.10 catch tolerance for that reason. A
single run's overall catch is not separable from sampling noise at this
corpus size; only differences well outside that band mean anything.

### Free Go model as the confirming second opinion (grug#1601)

By default a short "no findings" answer is a low-confidence review (neutral
check) unless a second, different, non-free model also answers empty. A free
model's empty answer confirms nothing, because one answered empty on a
33k-token diff where the paid primary found faults.

A narrow relaxation exists, off unless `GRUG_OPENCODE_GO_FREE_CONFIRM=1`. A free
Go model's empty answer then counts as the second opinion only when a paid or
ranked model also answers empty on the same cohort. The cohort must fit within
`GRUG_OPENCODE_GO_FREE_CONFIRM_MAX_TOKENS` (default 10000, about four characters
to a token). The free model must qualify in
`services/_shared/opencode_go_free_eval.json` (a false-empty rate of 5 percent
or less on at least 20 defect cases, computed from the counts). The report must
be no more than `GRUG_OPENCODE_GO_FREE_CONFIRM_MAX_AGE_DAYS` old (default 60).
The `llm_cloud_empty_consensus` log carries `relaxed: true` when this rule
confirms the review.

To re-measure, from `services/webhook` with `PYTHONPATH=../_shared` and the
OpenCode Go key in `GRUG_BENCH_OPENCODE_GO_KEY`:

```bash
python -m elder_eval.free_confirm --state /tmp/free-confirm-state.json   --budget 500 --out ../_shared/opencode_go_free_eval.json
```

A run takes 30 to 60 minutes and resumes from `--state` until it finishes. It
asks each free model about 48 small invented diffs (half with one planted
defect) and honors the provider's pacing; a provider that asks for a pause of
hours leaves the remaining cases as errors, which are never counted as empty
answers.

### Review latency harness (#648)

Short Ollama smokes do not model long-context review prefill. The
`review_latency` package replays Elder-shaped prompts (real
`_build_messages` path) at concurrency 1/2/4/8 and reports p50/p95
complete wall-clock (and TTFT when streaming works).

Pure unit tests ship in `make webhook-test`. Live runs are **manual /
on-demand only** (never per-PR CI):

```bash
# From a host that can reach the Cave OpenAI-compatible endpoint.
# Do not commit private URLs or keys.
cd services/webhook
export GRUG_BENCH_CAVE_URL='https://<your-cave-chat-completions-url>'
export GRUG_BENCH_CAVE_MODEL='qwen3-coder-next:q8_0'   # or reasoner model
# optional second arm:
# export GRUG_BENCH_REASONER_URL=...
# export GRUG_BENCH_REASONER_MODEL=...

# Ship each trial as an LLMObs span + parse_ok/complete_s evaluations
# (ml_app=grug-elder-bakeoff by default; agentless, no local DD agent):
export GRUG_BENCH_LLMOBS=1
# Datadog is off since 2026-10-05 and /grug/dd-api-key is deleted.
# To use LLMObs again, mint a key and export it here:
# export DD_API_KEY=<a live Datadog API key>
# optional: export DD_LLMOBS_ML_APP=grug-elder-bakeoff

make -C ../.. review-latency
# or:
PYTHONPATH=../_shared uv run --with httpx --with ddtrace python -m review_latency \
  --levels 1,2,4,8 --json /tmp/latency-trials.json
```

Inspect bakeoff results in the local JSON report (`/tmp/latency-trials.json`).
Datadog LLMObs export is off by default and only used if you explicitly set
`GRUG_BENCH_LLMOBS=1` with a live `DD_API_KEY`.

Compare a candidate runtime (e.g. vLLM) by pointing `GRUG_BENCH_CAVE_URL`
at that server with the same model id and re-running; keep the fixture
set identical. Decision rule for #649: only cut over if p95 complete at
C=4/8 improves without a parse-fail regression. That cutover now goes
through the optional vLLM deep arm below (grug#1191).

### Thermal pacing for Elder eval runs on the cave backend (grug#989)

A review-sized call heats a local GPU host by several degrees on its own, and
sustained load has cut power to them. `python -m elder_eval` therefore
refuses the `cave` backend unless `GRUG_BENCH_THERMAL_URLS` names each host's
thermal guard status URL (comma-separated; each answers JSON with
`hottest_c`). The thresholds live in `elder_eval/thermal.py`:

- Each case starts only when every host reads `START_AT_C` (65 C) or below.
  The eval polls every 15 seconds and stops after 10 minutes without cooling.
- A host above `ABORT_ABOVE_C` (82 C), a guard that cannot be read, or a hot
  reading after the last case stops the run with exit code 4. Nothing is
  recorded.
- Cloud backends are not paced. `--production` is paced when the variable
  is set.

```bash
export GRUG_BENCH_THERMAL_URLS='http://<host-a>:11439/status,http://<host-b>:11439/status'
make elder-eval ARGS="--backend cave --record"
```

Messages name a guard by its position in the list, never by URL, so the
private addresses stay out of logs.

### Optional vLLM deep arm: shadow, eval gate, serve (grug#1191)

The deep (reasoner) pass can use a dedicated vLLM server. One env var,
`GRUG_DEEP_ARM_MODE`, set the same on `grug-webhook` and `grug-consumer`,
controls it (a test keeps the two equal):

| Mode | What publishes | What the vLLM arm does |
|---|---|---|
| `off` (default) | the deep pass as before | nothing |
| `shadow` | the deep pass as before | replays the same prompt on one background worker; logs `deep_shadow_compared` only |
| `serve` | the vLLM arm, in place of the Cave reasoner call | answers; when it is not resident or fails, the Cave reasoner answers (`deep_vllm_failed_falling_back`) |

`GRUG_DEEP_SHADOW_URL` is the server's base URL (no `/v1` suffix) and
`GRUG_DEEP_SHADOW_MODEL` the id it serves (`--served-model-name`). Point
the URL at vLLM itself, never at the spark-gateway: a gateway can fail
over to a cold Ollama load, which is the failure this arm must not repeat.
The real host and model belong in the operator's private ops notes and
the deployment's env, not in this file.

**Order of work.** Each step needs the one before it.

1. Latency baseline. Run the review latency harness above against the
   current reasoner and the vLLM server with the same fixtures, and keep
   the result. Shadow traffic starts only after this.
2. Shadow. Set `GRUG_DEEP_ARM_MODE=shadow` plus the URL and model. Read
   `deep_shadow_compared` (production vs shadow counts, `overlap`,
   `shadow_latency_ms`, `shadow_kind`). `deep_shadow_skipped_busy` means a
   review finished while the previous shadow call was still running; that
   review is not shadowed, by design, so a slow host never builds a queue.
3. Eval gate. Record the candidate as its own baseline entry, then commit
   the refreshed `baseline.json`:

   ```bash
   export GRUG_BENCH_DEEP_SHADOW_URL='https://<your-vllm-host>/v1/chat/completions'
   export GRUG_BENCH_DEEP_SHADOW_MODEL='<served-model-name>'
   make elder-eval ARGS="--backend deep-shadow --record"
   ```

   `elder_eval.gate.deep_cutover_regressions` passes only when the
   `deep-shadow` entry measured that exact model, scored at least as many
   cases as the `cave` entry with none errored, and is no worse on overall
   catch or noise. Both entries come from the same bench mode.
4. Serve. Set `GRUG_DEEP_ARM_MODE=serve` in `k8s/*-deployment.yaml`. CI
   (`test_a_committed_serve_mode_has_passed_the_eval_gate`) refuses the
   change until step 3 passes for the model in `GRUG_DEEP_SHADOW_MODEL`. A
   live `kubectl set env` skips that check, so do not cut over that way.

**Always hot.** Before every call the arm reads `GET <url>/v1/models`
(cached 60s) and goes ahead only when the configured id is listed with
`owned_by: "vllm"`. vLLM loads its one model when the process starts, so a
listed model is resident. An Ollama-style front lists models it would load
on demand and is refused (`deep_vllm_not_resident`). To check by hand:

```bash
curl -s <url>/v1/models | jq '.data[] | {id, owned_by}'
```

A fresh `deep_vllm_not_resident` or `deep_vllm_probe_failed` in the pod
logs means the arm is being skipped, not cold-loaded. Look at the server.

**Running the server.** Pin the image by digest, never by tag, and record
the digest in the private ops notes next to the host:

```bash
docker run -d --restart unless-stopped --gpus all --ipc host -p 8000:8000 \
  -e TORCH_CUDA_ARCH_LIST='<sm of the GPU, e.g. 12.1 for GB10, 9.0 for H100>' \
  -e VLLM_ATTENTION_BACKEND=FLASHINFER \
  -v <model-cache>:/root/.cache/huggingface \
  vllm/vllm-openai@sha256:<digest> \
  --model <hf-model-id> --served-model-name <served-model-name> \
  --max-model-len <fits the largest cohort prompt> \
  --gpu-memory-utilization <0.85-0.92; leave room for the KV cache> \
  --enable-prefix-caching --enable-chunked-prefill
```

- `TORCH_CUDA_ARCH_LIST`: the GPU's SM version, used for kernels that
  are compiled when the server starts. Check that the image's release
  notes cover that SM before you pin its digest. A digest that does not
  cover it can fail at load or run slow fallback kernels.
- `VLLM_ATTENTION_BACKEND=FLASHINFER`: FlashInfer attention, set
  explicitly so an image bump that changes vLLM's default backend shows up
  as a diff in the ops notes, not as a quiet change in latency. If the
  image cannot run it on that SM, expect a startup failure. That is the
  failure you want, because it shows before any review reaches the arm.
- `--enable-prefix-caching` and `--enable-chunked-prefill`: Elder prompts
  share a long system prefix, and cohorts are long prefills. These two
  flags are the continuous-batching gain this arm exists to measure.
- `--restart unless-stopped`, no idle timeout, no scale-to-zero: the model
  must stay loaded. Anything that unloads it on idle breaks the always-hot
  rule, and the probe above will then skip the arm.
- No `--api-key` is assumed. If the server is reachable from outside the
  cluster network, put it behind a network policy instead.

**Rollback** is one change from either mode:

```bash
kubectl -n grug set env deploy/grug-webhook deploy/grug-consumer GRUG_DEEP_ARM_MODE=off
```

Then commit `GRUG_DEEP_ARM_MODE: "off"` in both manifests so the next
deploy does not undo it. The current reasoner (spark-gateway,
`GRUG_CAVE_REASONER_MODEL`) is never removed by this arm, so `off` always
has something to go back to. Leave the existing Ollama install on its
host as the gateway's rollback target. Nothing here uninstalls it.

### Rollback

Production default is **tiered** (ADR-0019): single coder arm unless
escalation fires. Rollbacks:

```bash
# Max-recall dual-arm (old production default)
kubectl -n grug set env deploy/grug-webhook deploy/grug-consumer \
  GRUG_REVIEW_DEPTH=deep

# Coder-only with reasoner only if coder fails (no sample deep)
kubectl -n grug set env deploy/grug-webhook deploy/grug-consumer \
  GRUG_REVIEW_DEPTH=fast

kubectl -n grug rollout status deploy/grug-webhook
kubectl -n grug rollout status deploy/grug-consumer
```

These do not change the judge, Teller, or `/grug ask` model. Live overrides
are temporary unless the manifests in `k8s/*-deployment.yaml` match.

If the durable queue path itself is the fault, remove
`GRUG_ELDER_DURABLE_QUEUE` from the webhook deployment to use the compatibility
thread path while repairing SQS; this gives up pod-restart durability and the
quiet/stale-head gate. Disable Elder entirely per repo by flipping
`code_reviewer_enabled=False` in Postgres `grug_kv` or through the admin
dashboard. A global SSM kill switch is not implemented.

## Node-outage drill (#702, resiliency epic #699)

Executed live 2026-07-18: full `kubectl drain` of the mac-air worker (the
node that historically hosted every grug pod). Repeat this drill after any
change to the scheduling posture (replicas, spread constraints, PDBs) - merged
manifests are a claim, the drill is the proof.

Datadog downtime is no longer required because Datadog monitors were retired in
#1223 (`infra/pulumi/__main__.py` manages no Datadog resources).

Procedure (abort = `kubectl uncordon <node>` immediately and file what was
found):

1. Snapshot placement: `kubectl get pods -A -o wide --field-selector
   spec.nodeName=<node>` - note every NON-grug workload that will evict,
   and preflight ALL scheduling constraints for landing spots BEFORE
   draining, not just nodeSelectors: pod (anti-)affinity, tolerations,
   and PVC node-affinity (`kubectl get pvc -A` + describe the PVs of any
   local-path claims - both 2026-07-18 Pending findings were PVC pins a
   nodeSelector-only check missed).
2. `kubectl cordon <node>` then `kubectl drain <node> --ignore-daemonsets
   --delete-emptydir-data --timeout=300s`.
3. During the drain, verify live:
   `curl -fsS -m 10 https://webhook.grug.lol/readyz` and
   `curl -fsS -m 10 https://api.grug.lol/readyz` both exit 0 (-f makes curl
   fail on non-2xx, so the check cannot silently pass on an error page);
   a real PR review
   completing end-to-end (open a throwaway test PR if no organic traffic,
   pattern: PR #705); plus every other product the node hosted (e.g.
   a `curl` of each hosted product's public URL and
   `kubectl logs -n home deploy/homey-thermostat -f --tail=5` streaming
   NEW reconcile decisions - a live follow proves the controller is
   deciding now, where a --since snapshot could show only pre-eviction
   lines; Ctrl-C after a couple of fresh entries).
4. `kubectl uncordon <node>`, then WAIT until recovery is real before
   closing the drill - a one-shot listing can pass while pods are
   still Pending:
   `until [ "$(kubectl get pods -A --no-headers | grep -vE 'Running|Completed' | wc -l)" = "0" ]; do sleep 10; done`
   (pre-existing Error pods from old cronjobs count here; subtract them
   or clean them up first), and file findings.

Observed 2026-07-18 (the numbers to beat next time):

- grug: zero impact - webhook/api/consumer pairs already spanned zones;
  both endpoints served 200s throughout (~0.15-0.6s).
- Every main-vlan home workload rescheduled to the other main-vlan node
  and was Running within ~1 minute; the thermostat resumed live Nest
  reconciliation immediately. The private app's pods landed on OCI and stayed
  serving.
- Three pods sat Pending for the whole outage window (the drill's real
  findings): grugthink and owntone are pinned by node-bound local-path
  PVCs (grug#603), and wispr cascades from owntone via a
  required pod-affinity. All three recovered on uncordon without help.
- kubectl client-side throttling slowed this ~17-pod drain's eviction
  ECHOES (the "Waited before sending request" lines) by a few seconds
  each; the evictions themselves proceeded and the whole drain finished
  well inside the 300s timeout. Don't abort on those lines alone - the
  real stall signals are the drain exceeding its --timeout, or an
  eviction blocked >5 min on a PDB (`kubectl get pdb -A` shows 0 allowed
  disruptions that never recover), per the #702 abort criteria.

## Enforcement gap

The `grug-poller` CronJob checks whether each installed repo is provably gated
by the DoR check (`observability.emit_enforcement_metric`). Datadog monitors
for this signal were retired in #1223; inspect poller logs and Postgres
`grug_kv` repo configs directly.

### What the states mean

`grug.enforcement.state` encodes the enforcement state:

| Value | `enforcement_type` | Meaning |
|---|---|---|
| 1.0 | `grug_managed` | A Grug-created ruleset requires the check |
| 1.0 | `opted_out` | Deliberately not gated. Healthy, decided |
| 0.5 | `external` | A non-Grug ruleset or legacy branch protection requires it |
| 0.0 | `none` | **Nothing requires the check. PRs can merge ungated** |
| -1.0 | `error` | Detection FAILED. Enforcement is UNKNOWN, not absent |
| -2.0 | `permission_denied` | GitHub 403'd the check (not a rate limit). The App grant lacks administration access on this installation. Enforcement is UNKNOWN, not absent |

### Triage

**1. Find which repo, and which case it is.**

Inspect the latest `grug-poller` Job logs and the repo's config row in Postgres
`grug_kv`:

```bash
kubectl -n grug logs -l app=grug-poller --tail=200 | grep -E 'enforcement|permission_denied'
```

**2a. If `none` (0.0)** - the repo really is ungated. Decide which it should be:

- **Should be gated:** add it to the Pulumi stack that owns your GitHub
  repository config and `pulumi up`. Repo config is Pulumi-owned; do NOT use the dashboard Fix
  button or the `ensure_enforcement` API on a Pulumi-managed repo, because a
  Grug-created ruleset then lives outside Pulumi and drifts.
- **Should NOT be gated:** set an opt-out on the repo config in Postgres
  `grug_kv` (or via the API) - `tpm_enabled=false` (skips the persona entirely)
  or `force_disable_enforcement` (stops self-healing re-creating a deleted
  ruleset). Either makes it report `opted_out` (1.0) on the next poll cycle.

**2b. If `error` (-1.0)** - detection itself is broken, usually auth or a
GitHub rate limit. Check `enforcement_emit_repo_failed` in
`kubectl -n grug logs -l app=grug-poller`. This is not an enforcement gap; it
means you cannot currently tell.

**2c. If `permission_denied` (-2.0)** - GitHub refused the read with a 403 that
is not a rate limit. The installation has not granted the App the
`administration` permission its manifest requests (compare `GET /app` with
`GET /app/installations/{id}`). Grug cannot fix this itself: only the
installation owner can approve the pending permission in GitHub's App settings.
Ask them to approve it; the repo reports its real state on the next poll cycle.
This is not evidence the repo is ungated.

## Elder review canary

The `grug-poller` CronJob runs a review-quality canary once per UTC hour (the
tick whose minute is below 15). It sends two fixed diffs through the real
`review_diff` chain, the same one production reviews use: a planted SQL
injection (string-concatenated query) and the same file with the
parameterized query. Nothing is posted to GitHub and no installation token is
fetched. `GRUG_ELDER_CANARY=off` disables it; `GRUG_ELDER_CANARY_TIMEOUT_S`
(default 240) bounds it.

Each run emits `grug.elder.canary` for both cases, tagged `case:planted|clean`,
`outcome:<verdict>`, plus `backend` and `model` when a backend answered. The
value is 1.0 for `caught` (planted) and `pass` (clean), 0.0 for `missed`,
`false_positive` and `error`. Every run also logs `elder_canary_result` with
`case`, `outcome`, `backend`, `model`, `findings_count` and `elapsed_s`.

| Outcome | Meaning |
|---|---|
| `caught` | A high or critical SQL/injection finding landed within 2 lines of the planted query |
| `missed` | The chain answered but did not flag the planted query |
| `pass` | The clean diff drew no high or critical finding |
| `false_positive` | The clean diff drew a high or critical finding |
| `error` | The review failed, was partial, raised or hit the timeout |

A `missed` streak means Elder is approving real injection bugs: the answering
model degraded or a fallback tier with weaker recall is carrying the chain. An
`error` streak means the chain is down or too slow for the canary window, so
production reviews are likely degraded too.

First steps:

1. Read the `elder_canary_result` logs for the failing case and note `backend`,
   `model` and `elapsed_s`.
2. Check whether that backend or model changed recently: search for
   `llm_model_benched` and `llm_backend_unusable` logs.
3. Check the provider's status page and the key or credit state (see "LLM
   backend unusable").
4. Run the same fixture against the answering model by hand before changing
   the chain. A single `missed` among `caught` runs is model variance, not an
   outage.

### Elder advisory during an outage (ADR-0027)

In BLOCK mode a degraded Elder review fails closed (ADR-0023). If the review
backends stay down, the check turns advisory by itself: conclusion `neutral`,
title `Elder advisory: review backends down`, a summary that names the failed
backends and since when. It is not an `Elder clear`, and nothing was reviewed.

- Trigger: consecutive backend-outage results across the install for
  `GRUG_ELDER_OUTAGE_MINUTES` (default 20). The first results still fail closed.
- It restores itself: the next completed review ends the streak, and the next
  degraded one blocks again. Push or comment `/grug improve` to re-review.
- Switch off with `GRUG_ELDER_OUTAGE_ADVISORY=0` (ADR-0023 exactly). The streak
  is the `outage` kind in `shared_benches` (`grug_kv`, pk `ELDER_BENCH`); a
  stuck one ends by itself after `GRUG_ELDER_OUTAGE_GAP_MINUTES` (60).
- Find advisories: check runs titled `Elder advisory: review backends down`.
  After the outage, re-run any PR that merged on one.

- Private and public work keep separate streaks (ADR-0030). The private one is
  the key `elder-private`.

## Private repositories (ADR-0030)

Reviews of private repositories run on self-hosted models only. A repository
whose visibility is unknown counts as private.

- `private_code_refused_outside_address` in the logs means a caller sent
  private work towards an address off the short list, and the bar stopped it.
  Expect none. Each one is a caller to fix; nothing was sent.
- A public repository treated as private still gets its review, from the
  self-hosted models. Look for a caller that does not pass `repo_private`.
- Tracing of model calls, the lookup of file names in the log service and the
  weekly dependency watch stay off for private work until a later change covers
  them. The switches are `GRUG_DATADOG_ENABLED` for the first two and a
  repository's `dep_watch_enabled` for the third.
- The deep arm's address (`GRUG_DEEP_SHADOW_URL`) must be a self-hosted machine;
  the short list takes it from the setting as it is.
- Before rolling an Elder image back, add `opencode-go` and `subscription` to
  `GRUG_DISABLED_BACKENDS` on the Elder workloads. All reviews, public ones too,
  then run on self-hosted models whatever the image.

## Elder fast lane (ADR-0029)

- A low-risk PR (docs only, tests only, or at most 50 changed lines across at
  most 5 files, with no sensitive path) takes the fast lane: one Tier-1 pass,
  no deep pass, no subscription-lane call, and an advisory check that passes
  with findings posted as comments. Every Elder summary has a `Review lane:`
  line naming the lane and the rule.
- Each review logs `elder_review_lane` (lane, reason, changed lines, files).
  A skipped subscription call logs `elder_subscription_skipped_fast_lane`.
- Switch off for one repo with `elder_fast_lane: false` in its `.grug.yaml`.
  Switch off for the deployment with `GRUG_ELDER_FAST_LANE=0` on webhook and
  consumer; every review then names `the fast lane is off on this deployment`.

## Grug could not review (`elder_could_not_review`)

An author reads "Grug could not review this pass ... an operator has been
alerted" only after the retries ran out. That sentence is the same on the
board verdict, the board body, the check title and the check summary
(grug#818); `elder_could_not_review` is the ERROR log the alert reads, logged
before any of them is written. Its `reason` is the degraded reason and its
`surface` is the writer: `dispatch` (no model produced a usable review),
`fetch_or_parse` (GitHub would not serve the diff) or `fail_open` (the
durable lane closed the check).

How far the retries go first:

- Every model failed, unparseable output, a failed diff fetch
  (`RETRIED_DEGRADATIONS`), and a GitHub refusal while re-checking freshness:
  the check stays pending in both WARN and BLOCK mode while the review queue
  still has a re-run scheduled. The terminal check is published on delivery
  `ALL_FAILED_AUTO_RERUN_DELIVERIES` (4), the last-but-one of the review
  queue's `maxReceiveCount` (5), so one delivery is left for a consumer killed
  mid-publish. A test fails if the two numbers drift apart.
- A billing or key problem on one backend (401/402/403/404) logs
  `llm_backend_unusable`, pages on its own once it lasts (below), and falls
  through to the next backend; it
  reaches the author only if every backend failed and every retry did too.

To act: read `reason`, fix the backend or GitHub side, then comment
`/grug improve` on each PR the log names.

## LLM backend unusable

Grug logs `llm_backend_unusable` each time a review backend answers 401, 402,
403 or 404. That is not overload. One such answer can still be a passing fault
at the provider, so the GitHub alert issue on `GRUG_OPERATOR_ALERT_REPO` waits
for three of them over at least three hours with no good answer in between
(see "How an operator hears about it").

One exception does NOT fire it. grug's OpenRouter key runs only on the free
tier, which refuses sometimes and not others (operator decision 2026-09-23:
the limit stays as it is). An OpenRouter 402 or 403 whose error message names
a limit or credits (for example `Key limit exceeded (total limit)`), and any
429 from any backend, log `llm_backend_rate_limited` instead. Nothing pages on
that token: the caller falls through to the next backend, and the learn
classifier defers its job (below). A 401 is never reclassified, so a revoked
or invalid key still pages.

| Status | Meaning | Fix |
|---|---|---|
| 401 / 403 | API key wrong or revoked | Rotate the key in SSM, then `kubectl -n grug rollout restart deploy/grug-api deploy/grug-webhook deploy/grug-consumer` |
| 402 | Unpaid / out of credits | Top up the account |
| 404 | Endpoint or model name gone | Check the vendor changed neither |

### Switching a backend off, and the provider breaker

When a provider will stay dead for a while (an allowance or credit nobody
will refill), switch it off instead of letting every review walk it. The
manifests' `GRUG_DISABLED_BACKENDS` lists the backends grug never calls, as
comma-separated names (`opencode-go`, `openrouter`, `poolside`), each
optionally narrowed to one pool (`openrouter:free`, `openrouter:paid`). The
review chain, the overload fallback, the judge and Teller / ask / learn all
skip a listed backend. To re-enable one, delete its entry from that line and
let the deploy roll it out. The deployed value is
`GRUG_DISABLED_BACKENDS=openrouter,poolside,free-pool` on all four workloads
(`k8s/webhook-deployment.yaml`, `k8s/consumer-deployment.yaml`,
`k8s/poller-cronjob.yaml`, `k8s/api-deployment.yaml`; parity with live manifests
is enforced in CI by `infra/scripts/attest_ops_docs_sync.py`, and OpenCode Go is
back on after grug#1575 / grug#1225). The free cloud tier (`openrouter:free`) is
switched off for all repositories. The pre-PR review on `grug-api` has no other
model in its pod and answers degraded. An entry that names no known backend or pool logs
`grug_disabled_backends_unknown_entry` and disables nothing.

With `GRUG_OPENCODE_GO_FREE_DISCOVERY` enabled, Elder tries live-listed free
Go models before configured paid Go models. A nonempty catalog excludes
unlisted models. If the catalog is empty or unavailable, Elder keeps the
configured Go models in order, skipping names that end in `-free`.
`opencode_go_review_served` logs the model that served a review.

Paid OpenCode Go calls follow the account's usage meter
(`https://opencode.ai/inference/go/v1/usage`), the same meter and pace line
the fleet's other agents on the key read, so they share one budget. Paid Go
runs while the weekly and monthly windows are both under the even line: the
elapsed share of the window, never below 5 points so a fresh window works,
with no lead over the fleet's own agents (capped at 90% until the final day).
Until 2026-12-13 the line carried a 25-point lead, so Grug kept spending after
the fleet's leads had stopped. Each pod
reads the meter at most every 5 minutes and logs `opencode_go_pace_read`; an
unreadable meter logs `opencode_go_pace_unreadable` and counts as at the line.
At or over the line, paid Go still runs for `GRUG_OPENCODE_GO_DAILY_FLOOR`
calls per UTC day across every pod. Each call reserves its slot in `grug_kv`
atomically before the request, so concurrent reviews never pass the floor. A
call that cannot have been billed (no connection, no key, a 4xx or 429
refusal) gives its slot back; a timeout or a 5xx keeps it, since the provider
may have billed it. Past the floor grug logs `opencode_go_paced`, holds
paid Go for 5 minutes, and the review moves to the next tier. With the shipped
switches (`openrouter,poolside,free-pool` off) that next tier is the Cave
(`test_past_the_even_line_and_the_floor_the_review_goes_to_the_cave_not_another_cloud_tier`).
The shipped floor of 480 calls a day costs about 2 points of the month a day at
the measured rate of 1 point per 228 served reviews (the Go plan allowance
quadrupled on 2026-12-14, so a point buys four times the reviews it did),
against an even line that
rises about 3.3 points a day. Free Go models
are never gated. Unset means no gate; a value that is not a number leaves only
the meter.

Without the switch, the provider breaker limits the waste. A 401, a 402, or a
refusal whose body says a limit is spent (`total limit`, credits,
`free-models-per-day`, a monthly usage limit) stops calls to that provider in
that pod for its Retry-After, else an hour, and logs
`llm_provider_circuit_open`. A 401 covers the whole key; the others only the
free or paid pool that answered. A 429 trips it only when its body names a
daily or monthly allowance; a plain 429 (including Poolside's short-lived
`usage limit exceeded`) or a 5xx never does.

### Why it matters even though reviews still work

Production sets `GRUG_REVIEW_BACKEND_PRIORITY=subscription` across `k8s/webhook-deployment.yaml`, `k8s/consumer-deployment.yaml`, and `k8s/poller-cronjob.yaml`: public-repo reviews try the subscription lane first, then enabled cloud tiers (OpenCode Go), falling back to the self-hosted Cave Spark models (`nemotron-3.5-super-vl`); private repos run on self-hosted Cave models only (ADR-0030). All four workloads also set `GRUG_DISABLED_BACKENDS=openrouter,poolside,free-pool` (with `GRUG_OPENROUTER_REVIEW_MODEL=nvidia/nemotron-3-ultra-550b-a55b:free` retained for when OpenRouter is re-enabled).

So a dead active backend tier does not fail reviews on its own while another tier can answer — it removes redundancy silently. The next outage on the remaining tier then goes straight to "Grug could not review this", and the only person told is the PR author, who cannot pay an invoice or rotate a key.

**Historical note (2026-07-14 / 2026-07-27–08-03):** when the Cave was Elder's primary path with OpenRouter and Poolside as a bounded single-shot overload valve behind it, OpenRouter returned `http_402` four times and Poolside `http_404` three times while both halves of the valve were down at once. Nothing alerted because the only log token was `llm_backend_http_failed`, which also fired for ordinary 429s.

### How an operator hears about it

Grug opens one issue per backend per UTC day on the repo named by
`GRUG_OPERATOR_ALERT_REPO` (set in `k8s/`), titled
`[grug] LLM backend unusable: <backend> (<day>)` and labelled
`loom:factory` (grug#818). It opens the issue only when the backend has given
at least three unusable answers, the last at least three hours after the
first, with no 2xx from any of its models in between (grug#2301). The streak
is one row in Postgres, so every pod adds to it and a rollout does not reset
it. A 429, a 5xx or a timeout neither adds to the streak nor ends it. A free
route that answered 404 for over an hour on 2026-12-22 and then recovered is
why. A dead backend raises about three hours after its first refused call. One
dead model on a backend whose other models answer does not raise; look for
`llm_model_benched`.

Later events that day refresh the same issue, at most once an hour per pod.
The issue holds the backend name, the status code and the streak only; the
provider's error text stays in the log. The first good answer after an alert
closes every open alert issue for that backend and logs
`operator_alert_closed`. A failed write or close logs `operator_alert_failed`
and is tried again on a later answer. Unset the variable to turn the alert
off.

One more issue uses the same streak and the same close: `[grug] The
self-hosted review model is on no list (<day>)` (grug#2350). It means the
model behind the self-hosted path was swapped, and the new name is in neither
`GRUG_CAVE_TRUSTED_EMPTY_MODELS` (one empty answer counts) nor
`GRUG_CAVE_SECOND_LOOK_MODELS` (an empty answer counts only when a second,
different question is empty too, in the code-only security pass, for at most
`_SECOND_LOOK_MAX_LINES` changed lines; a larger change stays unfinished, with
`too_many_lines` in the `two_looks` row). Until then
no clean private pull request on a sensitive path is approved. Read the name
in the consumer log under `llm_cave_model_not_listed`, measure how often the
model answers empty on a planted fault, and only then add it to a list in
`k8s/consumer-deployment.yaml` and `k8s/webhook-deployment.yaml`.

### Triage

Check the open GitHub alert issues in `GRUG_OPERATOR_ALERT_REPO`
(`quadseven/grug`, label `loom:factory`) and search pod logs directly:

```bash
kubectl -n grug logs deploy/grug-consumer --since=24h | grep llm_backend_unusable
kubectl -n grug logs deploy/grug-webhook --since=24h | grep llm_backend_unusable
```

The log carries `backend`, `status` and `failure_class:config_or_billing`.

Note that the review backends are **not** interchangeable: each tier serves different models (for example, `GRUG_OPENROUTER_REVIEW_MODEL=nvidia/nemotron-3-ultra-550b-a55b:free` when OpenRouter is enabled, OpenCode Go's `deepseek-v4.1-flash`, and the self-hosted Cave `nemotron-3.5-super-vl`). With `GRUG_DISABLED_BACKENDS=openrouter,poolside,free-pool` active on all four workloads, OpenRouter and Poolside are currently skipped while live reviews run under `GRUG_REVIEW_BACKEND_PRIORITY=subscription`.

### Check the other personas too

`judge_findings` uses the in-cluster Cave judge (`GRUG_CAVE_JUDGE_MODEL=nemotron-3.5-super-vl`), with cloud fallback skipped while `GRUG_DISABLED_BACKENDS=openrouter,poolside,free-pool` is set. `summarize_pr` and `answer_pr_question` skip disabled backends as well, so losing an active cloud backend (such as OpenCode Go) degrades those flows directly when they rely on it.

The reply-mined learn classifier (`classify_learning`, run from the rerun
queue) does the same: primary by round robin, the other backend as failover,
then opencode Go when the deployment has its key configured. It logs through
the same helper as the review path. The job's outcome depends on how every
backend failed:

| Every backend... | Outcome |
|---|---|
| refused, and at least one was rate limited (429 or the free-tier body), 5xx or unreachable | `learn_deferred`: a delayed copy is re-enqueued and this message completes |
| answered 401/402/403/404 with a genuine config/billing reason | `learn_classifier_unusable`: completes, grug replies in the thread |
| answered, but nothing parsed, or answered another 4xx (400/422: a request bug waiting cannot fix) | raises for redrive toward the DLQ, as before |

A deferral never counts toward the rerun DLQ: FIFO queues have no
per-message delay, so the copy is a new message carrying `not_before`, and the
consumer hides it until then (`consumer_job_not_due`). If that hide fails
(`consumer_not_due_hide_failed`), the copy comes back early; a second early
arrival is replaced by a fresh copy (`learn_deferred_requeued`) so early
receives never reach maxReceiveCount. The wait starts at 15
minutes and doubles to a 6 hour cap. Each deferral logs
`learn_classifier_deferred` (repo, PR, comment, `defer_count`, the backend
statuses). After 7 days of deferral the job completes as
`learn_defer_exhausted` with the same in-thread notice as an unusable backend,
so the reply is never dead-lettered and never silently lost; re-replying is
the replay path.

An OpenRouter 403 whose body reads `Key limit exceeded (total limit)` is the
key's own credit limit, not the model or a region block. On this deployment
that is expected and not an action item. Check it without printing the key:
`GET https://openrouter.ai/api/v1/key` returns `limit`, `limit_remaining` and
`usage`.
