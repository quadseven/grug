# HITL prerequisites

Before `pulumi up` succeeds, you (the operator) must complete these manual steps. They're one-time, not redone on every deploy.

## 1. Register the GitHub App

URL: <https://github.com/settings/apps/new>

| Field | Value |
|---|---|
| GitHub App name | `Grug` |
| Homepage URL | `https://<your-domain>` |
| Webhook URL | `https://webhook.<your-domain>/webhook/github` *(provisional — first `pulumi up` provisions the DNS; until then any placeholder URL works)* |
| Webhook secret | Generated below in step 2 |
| Repository permissions — Pull requests | **Read & write** |
| Repository permissions — Issues | **Read & write** |
| Repository permissions — Contents | **Read & write** *(read code, resolve fixed review threads, and push autofix commits)* |
| Repository permissions — Metadata | **Read** *(default, required)* |
| Repository permissions — Checks | **Read & write** |
| Repository permissions — Administration | **Read & write** *(optional — required only for enforcement rulesets; without it Grug still reviews)* |
| Subscribe to events | `pull_request`, `pull_request_review`, `issue_comment`, `pull_request_review_comment`, `issues`, `sub_issues` (shown as "Sub issues"), `check_run`, `check_suite`, `repository_ruleset` *(`pull_request_review_comment` feeds reply-mined learnings, #670 / ADR-0020 - without it grug never sees a maintainer's reply to a finding. `issues` feeds Chief's issue-time DoR advisory - **without it that surface is inert no matter what the repo flag says**, because GitHub never delivers the event and the handler is never reached. `sub_issues` lets that advisory clear its `epic` line the moment a ticket is linked to an epic, grug#1035; without it the line only refreshes on the ticket's next edit. The same `sub_issues` event, and an `issues.edited` that changed the ticket body, also re-run Grug - Chief on up to 5 open PRs whose body names the ticket, so a red `which epic` row clears without a `/grug recheck`, grug#1319. That re-run needs only Chief enabled for the repo, not `issue_dor_enabled`. `check_run` handles per-check re-runs from GitHub's "Re-run" button and withdraws Elder's approval when a required CI check turns red. `check_suite` handles suite-level "Re-run all checks" requests. `repository_ruleset` triggers enforcement ruleset self-healing when a Grug-managed ruleset is deleted. Automatic lifecycle events `installation` and `installation_repositories` are delivered by GitHub without a UI checkbox.)* |
| Where can this app be installed? | **Any account** |

See [docs/app-permissions.md](app-permissions.md) for the canonical permission reference and purpose-scoped token details. If you update `Contents` or `Administration` on an existing GitHub App, each existing installation must accept the updated permission grants in GitHub before installation tokens receive them.

After creating:
1. Note the **App ID** (numeric, top of the App settings page)
2. Generate a **private key** at the bottom of the App settings → download `.pem`
3. Under **OAuth credentials** section, note the **Client ID** + click "Generate a new client secret" → save the secret
4. Under **General → Identifying and authorizing users**, set the OAuth callback URL to `https://api.<your-domain>/api/v1/auth/github/callback`

## 2. Generate the webhook secret

```bash
openssl rand -hex 32
```

Copy the output. You'll paste this into both:
- The GitHub App's **Webhook secret** field (step 1)
- SSM SecureString in step 3

## 3. Pre-load SSM SecureString parameters

Run from your laptop with AWS CLI authenticated to your grug AWS account (`<your-aws-account-id>`, region `us-east-1`):

```bash
# App ID — from step 1
aws ssm put-parameter --region us-east-1 \
  --name /grug/github-app-id \
  --type SecureString \
  --value "<numeric App ID>"

# App private key (PEM contents) — from step 1, the downloaded .pem
aws ssm put-parameter --region us-east-1 \
  --name /grug/github-app-private-key \
  --type SecureString \
  --value "$(cat ~/Downloads/grug.YYYY-MM-DD.private-key.pem)"

# Webhook secret — from step 2
aws ssm put-parameter --region us-east-1 \
  --name /grug/github-app-webhook-secret \
  --type SecureString \
  --value "<the openssl rand -hex 32 output>"

# LLM backend keys live at the SHARED cross-project path
# `/infra/llm/<provider>_api_key` (NOT a grug-specific copy) so each key is
# minted/rotated once across all projects. If they already exist (other
# projects use them too), skip these — grug's Pulumi just reads them.
#
# OpenRouter API key — for Elder persona LLM calls (PRD #181). Mint at
# https://openrouter.ai/settings/keys. Read by the Elder-running workloads
# (webhook + consumer + poller), loaded from SSM at startup.
aws ssm put-parameter --region us-east-1 \
  --name /infra/llm/openrouter_api_key \
  --type SecureString \
  --value "sk-or-v1-..."

# Poolside API key - the second independent Elder review pass in deep mode.
# In fast mode installation_id % 2 still selects the primary. Mint at
# https://poolside.ai/. Read by the Elder-running workloads (webhook +
# consumer + poller).
aws ssm put-parameter --region us-east-1 \
  --name /infra/llm/poolside_api_key \
  --type SecureString \
  --value "<poolside-api-key>"
```

Verify:

```bash
aws ssm get-parameters-by-path --region us-east-1 --path /grug --recursive --query 'Parameters[].Name'
# Includes: ["/grug/github-app-id", "/grug/github-app-private-key", "/grug/github-app-webhook-secret"]
aws ssm get-parameters-by-path --region us-east-1 --path /infra/llm --recursive --query 'Parameters[].Name'
# Expected (shared): ["/infra/llm/openrouter_api_key", "/infra/llm/poolside_api_key"]
```

The Pulumi stack generates `/grug/session-signing-secret` as a SecureString
for the dashboard session cookie and OAuth CSRF state. Apply the AWS stack
before rolling out the API. If you previously seeded this parameter by hand,
plan its adoption or a key rotation before updating the stack.

## 3b. The leak-guard deny-list is NOT seeded here (grug#921, grug#1057)

**This repo requires no deny-list parameter of its own.** Nothing to do in this
section; it is kept because the deny-list is still load-bearing and an operator
needs to know where it lives.

`scripts/check_private_leaks.py` has two layers. Layer 1 is the generic SHAPES
committed in that file. Layer 2 is the specific terms that have no shape -
people, products, host codenames - and it is fetched at run time. **The literal
terms cannot live in this repo: this repo is public, and a file listing them
would BE the leak it prevents.**

CI (`guard.private-leaks.yml`) reads the fleet's shared list,
`/infra/leak-scan/deny-list`, through the role in the `LEAK_SCAN_ROLE_ARN` repo
secret, whose entire policy is "read that one parameter". That list is seeded
and maintained in the operator's private infrastructure repo, not here - adding
a term is a `put-parameter --overwrite` there, not a code change or a deploy in
this repo. If the list CI reads is missing, unreadable, or holds no terms, the
guard **fails the job** - it never degrades to layer 1 and reports green. That
downgrade is exactly what shipped for months.

Format, for whoever edits the shared list: one term per line. Blank lines and
`#` comments ignored. Matching is case-insensitive and anchored on word-ish
boundaries, so a short first name does not fire on ordinary prose - and a line
containing spaces is matched as a whole phrase, so a full name stays one term.

The per-repo predecessor (a `/grug/`-scoped parameter read through a
`grug-gha-leak-guard` role) is retired under grug#1057: two copies of one list
meant a term added to either was missing from the other. The role is no
longer declared in `infra/pulumi`; the next `pulumi up` deletes it. Deleting
the old `/grug/`-scoped parameter itself is a one-off operator step.

## 4. Reserve the OIDC role for GitHub Actions deploy

This is created by Pulumi (component `oidc_role.py`), so you don't preload it. But ensure your AWS account has the GitHub OIDC provider registered. Check:

```bash
aws iam list-open-id-connect-providers --region us-east-1
# Should include: arn:aws:iam::<your-aws-account-id>:oidc-provider/token.actions.githubusercontent.com
```

If missing (a prior deploy in the account may have created it), Pulumi will create it.

## 5. Cloudflare API token for Pulumi

Pulumi's `cloudflare` provider, the worker-deploy script, AND the
Pages-bootstrap script all read the same token from
SSM `/grug/cloudflare-api-token`. Create one at <https://dash.cloudflare.com/profile/api-tokens>
with these permissions (combine into a single token — adding a
permission to an existing token is faster than rotating):

| Scope | Permission | Why |
|---|---|---|
| Zone | Zone:DNS:Edit (<your-domain>) | DNS records for `webhook.<your-domain>` + `api.<your-domain>` |
| Zone | Zone:Cache Purge | `web.deploy.yml` purges edge cache after each Pages deploy |
| Account | Workers Scripts:Edit | `infra/cloudflare/deploy.sh` PUTs the host-rewrite Workers |
| Account | Workers Routes:Edit | same script binds `webhook.<your-domain>/*` + `api.<your-domain>/*` to the workers |
| Account | Workers Secrets:Edit | `infra/cloudflare/deploy.sh` PUTs the `GRUG_CF_SECRET` Worker binding |
| Account | Cloudflare Pages:Edit | `infra/cloudflare/pages-bootstrap.sh` creates the `grug-web` project + binds apex `<your-domain>`; `web.deploy.yml` calls `wrangler pages deploy` |
| Account | Account Settings:Read | required by `wrangler` and Pages bootstrap API calls |
| User | User Memberships:Read | required by `wrangler` and Pages bootstrap API calls |

Save under SSM SecureString:

```bash
aws ssm put-parameter --region us-east-1 \
  --name /grug/cloudflare-api-token --type SecureString --value "<token>"
aws ssm put-parameter --region us-east-1 \
  --name /grug/cloudflare-account-id --type String --value "<account-id>"
aws ssm put-parameter --region us-east-1 \
  --name /grug/cloudflare-zone-id --type String --value "<zone-id-for-your-domain>"
```

After token is in SSM, run `infra/cloudflare/pages-bootstrap.sh` ONCE
to create the Pages project + apex domain binding (idempotent — safe
to re-run if you forget). After that, the `web.deploy.yml` workflow
handles every subsequent build/deploy via `wrangler pages deploy`.

## 6. Datadog alert routing (retired)

Nothing to pre-load. The Pulumi program used to build Datadog monitors
and a Datadog Webhook integration from `/infra/discord/monitoring-alerts`
and read the shared Datadog API and App keys. Datadog is off, and the
program manages nothing in Datadog since #1223, so neither the keys nor
the Discord webhook URL are needed for `pulumi up`. Replacement alerting
is tracked in epic #1129.

## When done

Configure your Pulumi stack and run `pulumi up` (or `make pulumi-up` for the `dev` stack), then continue with deployment setup in [docs/SELF_HOST.md](SELF_HOST.md).

## Recovery / rotation

- **App private key compromised:** generate a new one in GH UI, `aws ssm put-parameter --overwrite ...`, then `kubectl -n grug rollout restart deploy/grug-api deploy/grug-webhook deploy/grug-consumer` (pods read the SSM value at startup)
- **Webhook secret compromised:** generate new `openssl rand -hex 32`, update both GH App + SSM (`--overwrite`), then rollout-restart the pods to pick it up
- **OAuth client secret compromised:** rotate in GH App UI, update SSM, rollout-restart the pods
