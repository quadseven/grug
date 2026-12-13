# Self-host Grug

Grug is AGPL-3.0 — you can deploy your own instance against your own AWS
account. The hosted SaaS at https://grug.lol is the convenience path; this
doc covers running it yourself.

## What you'll need

- AWS account with an IAM user that has admin or PowerUser access (used
  once for Pulumi bootstrap; Pulumi-provisioned OIDC role takes over after)
- Cloudflare account (for proxied DNS + Workers + Pages)
- Pulumi Cloud account (free tier OK; alternative is self-managed S3
  backend — see `infra/pulumi/__main__.py` + `docs/NETWORK-TOPOLOGY.md` for the layout)
- No Datadog account is needed: the Pulumi program manages nothing in
  Datadog (#1223). The runtime Datadog paths stay off unless
  `GRUG_DATADOG_ENABLED` is set.
- A registered GitHub App (you create this once via UI)
- Python 3.13, uv, Docker, gh CLI
- Linux with Landlock ABI 3 or later and seccomp for the reviewer image. The
  runtime seccomp profile must allow the `landlock_*` syscalls. Analyzer runs
  are skipped if the launcher cannot install its restrictions. Keep
  credentials out of the image's analyzer runtime and rule directories.
  Deploy from the reviewer image to load the launcher. Source test runs
  without the launcher exercise the engines directly.

## One-time setup

### 1. Register your GitHub App

GitHub Apps are personal — you can't share ours. Walk through
`docs/HITL_PREREQUISITES.md` step-by-step. The output of this section is:

- App ID
- Client ID + Client Secret
- Webhook secret
- Private key file (`.pem`)
- App slug (the name in the App's URL, `github.com/apps/<slug>`)

Set `GRUG_BOT_SLUG=<slug>` in the env of every Deployment and CronJob.
Grug compares comment authors against this slug (GraphQL `<slug>`, REST
`<slug>[bot]`) to find its own review threads, so thread resolution,
"Fixed in" replies, carry-forward and Sentinel only see the App's own
comments when it matches. The autofix commit author is `<slug>[bot]` too.
Unset or blank means `grug-tribe`, the hosted App.

### 2. Pre-load secrets into AWS SSM

Run from a shell with AWS creds for the target account:

```bash
aws ssm put-parameter --name /grug/github-app-id --value "<your_app_id>" --type SecureString
aws ssm put-parameter --name /grug/github-app-client-id --value "<your_client_id>" --type SecureString
aws ssm put-parameter --name /grug/github-app-client-secret --value "<your_client_secret>" --type SecureString
aws ssm put-parameter --name /grug/github-app-webhook-secret --value "<your_webhook_secret>" --type SecureString
aws ssm put-parameter --name /grug/github-app-private-key --value "$(cat path/to/key.pem)" --type SecureString

# LLM backend keys (shared cross-project paths read by Pulumi and Elder workloads)
aws ssm put-parameter --name /infra/llm/openrouter_api_key --value "<your_openrouter_key>" --type SecureString
aws ssm put-parameter --name /infra/llm/poolside_api_key --value "<your_poolside_key>" --type SecureString

# Cloudflare
aws ssm put-parameter --name /grug/cloudflare-api-token --value "<your_cf_token>" --type SecureString
aws ssm put-parameter --name /grug/cloudflare-zone-id --value "<your_zone_id>" --type String
aws ssm put-parameter --name /grug/cloudflare-account-id --value "<your_account_id>" --type String

# Pulumi access token
aws ssm put-parameter --name /shared/pulumi-access-token --value "<pulumi_token>" --type SecureString
```

CF token needs: `Zone:DNS:Edit`, `Workers Scripts:Edit`, `Workers Routes:Edit`,
`Workers Secrets:Edit`, `Zone:Cache Purge`, `Account Settings:Read`,
`User Memberships:Read`, and **Account → Cloudflare Pages:Edit** (this last one
is easy to miss).

### 3. Configure your Pulumi stack

```bash
cd infra/pulumi
pulumi login                    # if using Pulumi Cloud
pulumi stack init dev
pulumi config set env dev
pulumi config set domain <your-domain>   # e.g. grug.example.com
```

### Deployment values you set

Every value below is read by the workflow, script or manifest named beside
it; a deploy path that reads a name not listed here is a bug in this document. Names only; never commit a
value. GitHub Actions has three places for them: repository variables
(`Settings > Secrets and variables > Actions > Variables`), repository or
environment secrets, and the two environments the deploy jobs run in
(`k8s-prod` for `deploy.k8s.yml`, `grugthink.deploy.yml` and
`deploy.rollback.yml`; `k8s-preview` for `preview.yml`). Create both
environments before the first run.

Repository variables:

| Name | Required | Read by | What it is for |
| --- | --- | --- | --- |
| `GRUG_AWS_REGION` | no | all deploy workflows, `scripts/deploy_config.sh` | AWS region. Falls back to `aws:region` in `infra/pulumi/Pulumi.prod.yaml` (the hosted stack file; edit it or set the variable). |
| `GRUG_DOMAIN` | no | all deploy workflows, `infra/cloudflare/*.sh`, Makefile `smoke`, api pods | Public apex domain. Falls back to `grug:domain` in the same stack file. It becomes the smoke URLs, the Worker routes, the SPA's `VITE_API_BASE`, and the api pods' `GRUG_DOMAIN` (OAuth return URL and CORS origin). |
| `GRUG_ALLOWED_APP_BOT_LOGINS` | no | `deploy.k8s.yml` | Comma separated App bot logins allowed to run Elder re-run commands and `/grug recheck`. Written to the `grug-webhook-config` ConfigMap each deploy. Unset on a fresh cluster means empty, which turns the feature off. |
| `DEPLOY_REGISTRY_HOST` | yes | `deploy.k8s.yml`, `preview.yml`, `grugthink.deploy.yml`, `check.image-build.yml` | Hostname of the image registry the deploy pushes to and pulls from. |
| `K8S_API_PROXY` | no | `deploy.k8s.yml`, `preview.yml`, `grugthink.deploy.yml`, `deploy.rollback.yml` | Tailnet hostname of a cluster API proxy. When set and reachable the kubeconfig points at it. Empty uses the endpoint in the kubeconfig. |
| `GRUG_DATADOG_ENABLED` | no | `web.deploy.yml` | `true` turns the web app's RUM on. Off by default. |

Secrets:

| Name | Scope | Read by | What it is for |
| --- | --- | --- | --- |
| `AWS_ACCOUNT_ID` | repository | all deploy workflows | AWS account holding the `grug-gha-deploy` role (assumed over OIDC) and the `grug-deploy-tailscale` role. |
| `KUBECONFIG_B64` | `k8s-prod`, `k8s-preview` | `deploy.k8s.yml`, `preview.yml`, `grugthink.deploy.yml`, `deploy.rollback.yml` | Base64 kubeconfig of the deploy identity. |
| `REGISTRY_USERNAME`, `REGISTRY_PASSWORD` | `k8s-prod`, `k8s-preview` | `deploy.k8s.yml`, `preview.yml`, `grugthink.deploy.yml` | Registry credentials for push and for the in-cluster pull secret. |
| `TS_AUTHKEY` | `k8s-prod`, `k8s-preview` | the `join-tailnet` action | Tailscale auth key (`tag:ci`), the fallback. The action first reads `/infra/tailscale/ci_grug_deploy_authkey` from the parameter store with the `grug-deploy-tailscale` role, so a self-hoster may skip the role and keep only this secret. |
| `PULUMI_BACKEND_URL` | repository | `iac.deploy.yml` | Pulumi backend login URL. |

Parameter store entries the deploy reads (account and region above):

- `infra/pulumi/__main__.py` reads `/infra/llm/openrouter_api_key` and
  `/infra/llm/poolside_api_key` (along with metadata for the five GitHub App
  entries from step 2) and provisions `/grug/cf-shared-secret` and
  `/grug/session-signing-secret`.
- `deploy.k8s.yml` seeds the cluster Secrets from `/grug/database-url` (step 4)
  and `/grug/kms-cmk-arn` (the stack output `kms_cmk_arn` of the Pulumi
  program; store it in this parameter after step 5), reads
  `/grug/github-app-webhook-secret` for its signed ping, and renders the Roles
  Anywhere trio `/infra/roles-anywhere/trust_anchor_arn`,
  `/infra/roles-anywhere/grug/profile_arn` and
  `/infra/roles-anywhere/grug/role_arn` into the AWS config ConfigMap. Those
  ARNs carry the account id, so the repository only holds placeholders.
- `infra/cloudflare/deploy.sh` reads `/grug/cloudflare-api-token`,
  `/grug/cloudflare-account-id`, `/grug/cloudflare-zone-id`,
  `/grug/cf-shared-secret` (provisioned by Pulumi for the `GRUG_CF_SECRET`
  Worker binding), and the upstream hosts `/grug/webhook-upstream-host` and
  `/grug/api-upstream-host`.
- `web.deploy.yml` reads `/grug/cloudflare-api-token`,
  `/grug/cloudflare-account-id`, and `/grug/cloudflare-zone-id` (for the
  post-deploy cache purge), plus `/grug/dd-rum-application-id` and
  `/grug/dd-rum-client-token` only when `GRUG_DATADOG_ENABLED` is `true`.
- `preview.yml` reads `/grug/database-url`.
- The other GitHub App entries from step 2 (app id, client id, client secret,
  private key) are read by the running pods, not by the workflows.

Order of first-time setup:

1. Register the GitHub App (step 1) and load its SSM entries plus the shared
   LLM keys and Cloudflare parameters (step 2).
2. Edit `infra/pulumi/Pulumi.prod.yaml` or set `GRUG_AWS_REGION` and
   `GRUG_DOMAIN` (step 3), and set the Pulumi backend secret.
3. Provision Postgres and store `/grug/database-url` in SSM (step 4).
4. Run `iac.deploy.yml` (or `pulumi up`) to create the AWS side (step 5),
   then store the Pulumi stack output `kms_cmk_arn` in SSM as
   `/grug/kms-cmk-arn` before running `deploy.k8s.yml`. It creates the
   `grug-gha-deploy` role, so the first run needs bootstrap credentials as
   described in step 5, and `AWS_ACCOUNT_ID` must be set before any later run.
5. Create the `k8s-prod` and `k8s-preview` environments with their secrets,
   and set `DEPLOY_REGISTRY_HOST` (and optionally `K8S_API_PROXY`).
6. Deploy the Cloudflare Workers with `infra/cloudflare/deploy.sh`, bootstrap
   the Cloudflare Pages project once with `infra/cloudflare/pages-bootstrap.sh`
   before the first `web.deploy.yml` run, then run `deploy.k8s.yml` (step 6)
   and `web.deploy.yml`.
7. Point the App's webhook at your domain (step 7) and seed the admin (step 8).
8. Optionally set `GRUG_ALLOWED_APP_BOT_LOGINS` and run `deploy.k8s.yml` again.

Where the hosted deployment is still named, on purpose: the hosted stack file
`infra/pulumi/Pulumi.prod.yaml` (it is the hosted instance's configuration and
the fallback above); the product's public pages and legal text under
`web/public/` and the README (the hosted service is the product's address);
the documentation under `docs/` that describes the hosted topology; image URLs
for the persona portraits and the default `GRUG_DOMAIN` in the api code (both
only matter when the environment does not set them; the deploy sets
`GRUG_DOMAIN`); and the dummy `us-east-1` that four offline CI lanes pass to
boto3 so it can import. `scripts/tests/test_deploy_config.py` fails if the
hosted domain, region, tailnet name or an account id appears anywhere else in
the workflows, composite actions, manifests, deploy scripts or the Makefile.

### 4. Provision the Postgres store

Grug stores everything in a single Postgres table `grug_kv` (the #354
store swap retired DynamoDB). Create a database on any Postgres you run
(the hosted instance uses CloudNativePG on Kubernetes), create the
`grug_kv` table, and put the connection string in SSM:

```bash
aws ssm put-parameter --name /grug/database-url \
  --value "postgresql://user:pass@host:5432/grug" --type SecureString
```

Schema (`pk`, `sk`, `data jsonb`, `gsi1pk`, `gsi1sk`, `ttl`) and the lazy
pool live in `services/_shared/adapters/pg_base.py`.

### 5. Deploy the AWS infra (Pulumi)

```bash
pulumi up --stack dev --yes
```

Creates the AWS-side infra (no Lambda, no ECR — those retired at #354):
- Dashboard session signing key in SSM (`/grug/session-signing-secret`)
- KMS CMK `alias/grug-tokens` (OAuth-token envelope encryption)
- 3 SQS FIFO queues (`grug-rerun-jobs`, `grug-cave-jobs`, `grug-cave-results`) + DLQs
- S3 cave-diff bucket (`grug-cave-diffs*`)
- IAM OIDC role for GitHub Actions (pods hold NO IAM users since #389 -
  they authenticate via the Roles Anywhere tenant role; see the
  infrastructure-side pki stack)
- the legacy `grug-main` DynamoDB table (unused — kept in state pending a separate removal)

### 6. Deploy the app to Kubernetes

The services run as pods, not Lambdas. The reference deploy is
`.github/workflows/deploy.k8s.yml`: it builds the arm64 images, pushes
them to your registry, seeds the in-cluster Secrets from SSM/SQS/S3, and
`kubectl apply -k k8s/`. You need:
- a Kubernetes cluster (arm64 nodes) + an image registry
- a Cloudflare tunnel routing `api`/`webhook.<your-domain>` to the
  in-cluster Services on `:8080`, with the `*-host-rewrite` Workers
  deployed via `infra/cloudflare/deploy.sh` (sets `X-Grug-CF-Secret` +
  the `/grug/{api,webhook}-upstream-host` upstream)

See [`docs/RUNBOOK.md`](RUNBOOK.md) and
[`docs/NETWORK-TOPOLOGY.md`](NETWORK-TOPOLOGY.md) for the full deploy and
topology details.

### 7. Configure your GitHub App webhook URL

Go back to your App settings on GitHub:
- Webhook URL = `https://webhook.<your-domain>/webhook/github`
- Webhook secret = the value you put into SSM above

### 8. Bootstrap the admin USER# row in Postgres

```bash
GRUG_DATABASE_URL="postgresql://<user>:<pass>@<host>:5432/grug" \
GRUG_ADMIN_USER_ID=<your_gh_user_id> \
GRUG_ADMIN_LOGIN=<your_gh_login> \
GRUG_ADMIN_INSTALL_ID=<install_id_after_first_install> \
make seed-admin
```

## Day-2 ops

- **Tear-down + rebuild round-trip:** `pulumi destroy && pulumi up`
  reproduces the AWS infra from code alone; the app redeploys by
  re-running `deploy.k8s.yml` (rebuilds the images + re-applies `k8s/`).
  See RUNBOOK.md "Tear-down + rebuild". The Postgres `grug_kv` data is
  the only state that must be backed up/restored separately.
- **Allowlist new users:** sign in to your hosted dashboard
  (`https://<your-domain>/dashboard`) as admin, navigate to /admin,
  toggle the user.
- **Per-repo persona toggles:** install on the target repo via the
  GitHub App's install URL, then toggle in the dashboard.
- **Monitors + alerts:** none are provisioned today. The Datadog
  monitors, dashboard and RUM app were removed from the Pulumi program
  (#1223); the replacement signals are tracked in epic #1129.

## Differences from the hosted SaaS

The hosted instance at grug.lol carries:
- Pre-allowlisted admin (the operator + collaborators)
- Pre-configured DD alert routing (a Discord webhook)
- A node-local Datadog agent on the cluster for APM/logs (DD_AGENT_HOST
  per pod); the app images are instrumented with `ddtrace`

For self-hosters:
- You set your own admin via the seed-admin make target
- You control your own DD alert routing (or remove DD entirely)
- You run your own cluster's Datadog agent (or drop `DD_*` from the manifests)

### Datadog switch (`GRUG_DATADOG_ENABLED`)

Every runtime Datadog integration is OFF unless `GRUG_DATADOG_ENABLED` is
truthy (`1`, `true`, `yes`, `on`). Off is the default, and it covers ddtrace
APM (the `python -m datadog_switch` launcher only prepends `ddtrace-run` when
on), LLM Observability, the DogStatsD gauges and counts, the consumer's
queue-depth sweep, Omen and the Warder SLO gate (Datadog HTTP API), the
review-latency bench export, and grugthink's ddtrace + LLMObs. With it off,
grug makes no call to Datadog or to a node agent and logs nothing about
either. To turn Datadog back on, set `GRUG_DATADOG_ENABLED=true` in the
env of each Deployment and CronJob that should report.
For the web app's RUM, set the repository Actions variable
`GRUG_DATADOG_ENABLED=true` (read by `web.deploy.yml`).
The Pulumi `datadog` resources are not behind this switch (#1208).

## Smasher Trial (mutation testing) — enablement + preconditions (#469)

The Smasher persona runs diff-scoped MUTATION TESTING: it launches a
locked-down Kubernetes Job that checks out the PR at its head SHA, mutates the
added lines, and runs the repo's own test suite per mutant. A mutant the tests
still pass on ("survived") is an executable proof of a coverage gap.

Because the Job executes PR-author-controlled code (the repo's tests + the code
under test), Smasher is OFF by default and gated behind a TWO-KEY enable, and it
has a hard cluster precondition:

1. **Policy-enforcing CNI is REQUIRED.** The Trial runs as TWO pods: a prep pod
   (fetch + wheel-install, egress DNS+443) and a network-jailed test pod
   (author code, `default-deny-egress`). That egress split is only ENFORCED by a
   policy-capable CNI (Calico, Cilium, ...). On a non-policy CNI (e.g. flannel)
   the policies are inert and the test pod could reach the cluster network. The
   CNI-independent isolation is credential-denial (the test pod has NO token / NO
   secrets) plus the fact that the test pod needs no network (deps are vendored
   on the shared volume), but the hard network jail needs the policy CNI. DO NOT
   enable Smasher on a flannel-only cluster.
2. **Affirm the CNI (fail-closed egress gate)** — after installing a policy CNI,
   set the SSM String `/grug/smasher-network-policy-enforced` to `true`. This is
   a SEPARATE machine-checked gate from the enable switch: Smasher refuses to run
   author code while it is false, so a config mistake can't run pytest with
   unrestricted egress on flannel. (The `grug-trial` namespace also enforces the
   `restricted` Pod Security Standard at the apiserver, CNI-independently, so a
   compromised launcher token still cannot create a privileged/hostPath Job.)
3. **Global master switch** — set the SSM String `/grug/smasher-enabled` to
   `true`. Absent/false keeps Smasher globally off regardless of per-repo config.
4. **Per-repo opt-in** — enable `smasher_enabled` on the repo (config API).
   Default OFF.
5. **Trust framing** — only enable Smasher on repos whose PR authors you trust
   at the level of "may run code in the sandbox." The sandbox bounds credential
   theft and resource use, not intent.

RBAC: applying `k8s/smasher-rbac.yaml` + `k8s/smasher-trial-namespace.yaml`
creates the `grug-smasher-launcher` ServiceAccount and its permissions, which
live ENTIRELY in a dedicated, secret-free `grug-trial` namespace (Jobs + Pods +
the per-Job token Secret + the shared workspace PVC) with none in `grug`. Trial
Jobs run in `grug-trial`,
so the launcher's `create jobs` grant cannot be used to borrow a privileged
ServiceAccount and reach `grug-secrets`. See
`docs/adr/0013-smasher-trial-sandbox.md` for the full boundary design.

## Guard hygiene-watch: dead-reference patterns (#778)

The `guard/hygiene_watch.py` weekly pass has a fourth rule category,
`dead-ref`, that flags references to decommissioned infrastructure (old
cluster paths, retired hostnames, ...) left behind in `.github/` YAML on
the default branch. Unlike the other three categories it ships with
**no patterns** - a concrete list would be one operator's private
infrastructure names published in a PUBLIC repo, and meaningless for
every other install anyway. You supply your own list per repo.

Patterns are NOT a dashboard toggle (that's tracked separately, #768) -
set them directly through the store, using the same `set_repo_config`
the API uses, from a Python shell with `GRUG_DATABASE_URL` set to your
instance's Postgres:

```bash
cd services/_shared
GRUG_DATABASE_URL="<your grug_kv connection string>" python3 -c '
from adapters.pg_install_store import set_repo_config
set_repo_config(
    install_id=<your_install_id>,
    repo_id=<the_repo_id>,
    repo_full_name="<owner>/<repo>",
    updated_by_user_id="<your_gh_user_id>",
    guard_hygiene_watch_enabled=True,
    guard_hygiene_dead_ref_patterns=["old-cluster.internal", "/mnt/legacy-nfs"],
)
'
```

`guard_hygiene_dead_ref_patterns` must be a list of non-empty strings; a
non-list value or an empty string in the list raises `ValueError`. Each
pattern is matched as a plain substring against the non-comment portion
of every scanned line (same semantics as the other three rules) - no
regex, so a literal path or hostname is all you need.

While `guard_hygiene_watch_enabled` is on and this list is empty, the
category is UNCONFIGURED rather than clean: every poller tick logs
`hygiene_watch_dead_ref_unconfigured` for the repo, and if a report gets
filed for the other three categories, its body says the `dead-ref` rows
are absent because nothing was checked, not because nothing was found.

## Compliance with AGPL-3.0

If you modify Grug and offer the modified version as a network
service, you must publish your source. See
https://www.gnu.org/licenses/agpl-3.0.html for the full text.

## Getting help

- File issues at https://github.com/quadseven/grug/issues
- Hosted SaaS questions: https://grug.lol
