# grug

A GitHub App that reviews every pull request: plan, code and security.

Grug checks that a PR says why it exists, what done looks like and how big
it is, reviews the code with an LLM, and scans it for security problems. It
answers with check runs and inline review comments, not a pile of chat
comments. It is for teams and agent fleets that want every PR held to the
same bar before merge. You ship. Grug guard.

## What it does

Each part of the review is a persona with its own check run, named
`Grug - <Persona>`. On a PR you see:

| Check | What it looks at | When it fails |
|---|---|---|
| `Grug - Chief` | The PR body, read as a Hunt Plan (see Contributing). Runs at once, no LLM. | An operator hold is pending, a required section is missing or empty, the PR is `Size: XL`, a linked ticket has no epic, a ticket the PR delivers (`Refs #N`) has a box not named under `## Ticket evidence`, or a ticket behind a closing keyword has a box quoted there without an `Evidence:` line. |
| `Grug - Elder` | The code. An LLM review with whole-file and cross-file context, posted as inline findings plus a findings table in the check summary. A finding reported on several lines of a file gets one thread that names every line. On re-review an outdated anchor requires a change to the flagged line on the reviewed head before it is marked addressed. An unanswered author or App resolve on unchanged code withholds approval. When a recheck window remains incomplete, Elder skips later windows for that chunk and keeps the original low-confidence result. | It finds a real problem. A degraded review (model outage, unreadable answer) ends `neutral`, never a block, on a repo where Elder only warns. Where Elder blocks, it fails closed, except that a sustained backend outage (20 minutes by default) publishes a neutral `Elder advisory: review backends down` until the backends return (ADR-0027). |
| `Grug - Guard` | Security: SAST, secrets on added lines, dependency CVEs, and Terraform, Kubernetes and Dockerfile misconfigs. An LLM judge drops the noise first. On private repositories, repositories with unknown visibility, and `engine:private` PRs (ADR-0030), Guard skips dependency CVE lookups and reports unchecked dependencies in the Guard check summary. | Advisory by default: findings post as `neutral` until the repo turns on Guard blocking. In either mode Elder's approval waits while a secret finding has no verdict from the judge; a later Guard run with the verdict ends the wait. |

Also on by default:

- **Teller** (`Grug - Teller`) is enabled on repositories by default, but
  requires per-PR opt-in via `/grug walkthrough` (queues immediately) or
  manually adding the `grug:walkthrough` label (runs on the next push or
  reopen) to write a walkthrough into its check run and the PR's board comment.
  On private repositories (ADR-0030), a self-hosted model writes the summary.
  When it gives none, Teller publishes a degraded file-stats-only walkthrough
  without an AI summary or per-file blurbs.
- **Haunt** comments once when a PR closes over an unresolved critical
  finding.

Opt-in per repo: **Smasher** (mutation testing), **Totem** (release notes
and semver after merge), **Drum** (scheduled project-health nudges) and
**Drum Nudge** (scheduled suggested-fix nudges on unanswered review threads).

Talk to Grug by commenting on the PR with a slash command. Use no at-sign:
the bot is `grug-tribe[bot]`, and the at-sign handle belongs to someone else.

| Command | What it does |
|---|---|
| `/grug improve` | Elder reviews the PR again and re-posts its findings. When Elder is idle on an exact unchanged approved head with an unchanged title and description, unchanged review-thread state and no open carried threads, this fast-path posts `+1` directly without queueing, adding `grug:reviewing`, or adding an `eyes` reaction (and posts no new formal review). Otherwise, Grug queues the review and the `eyes` reaction flips to `+1` once Elder posts a verdict, or `-1` when the review degraded or was not run. |
| `/grug recheck` | Chief re-runs the Hunt Plan checks. |
| `/grug ask <question>` | Answers a question about the diff as a reply. A placeholder reply goes up first and turns into the answer in place; the eyes reaction on the question flips to +1 (answered) or -1 (no answer). On private repositories (ADR-0030) a self-hosted model answers; without an answer it resolves to the tired-rock fallback with a -1 reaction. |
| `/grug fix` | Applies every unresolved suggested fix as one commit. |
| `/grug review` | One Elder review of the whole PR diff now, on an unchanged approved head too, and even while Elder is paused. Needs a write role on the repo or an allowed App. |
| `/grug resume` | Lifts the auto-pause (five pushes in ten minutes) and reviews what changed. |

`/grug review`, `/grug resume` and `/grug test-gaps` (Smasher) also end
with +1 on the command for a verdict, or -1 when none was posted.

The full command reference — including `test-gaps`, `learnings`,
`accept-removal`, `walkthrough`, `docstrings`, `tests`, authorization gates,
and PR label triggers — is in [`docs/COMMANDS.md`](docs/COMMANDS.md).

## Quick start

Hosted, at [grug.lol](https://grug.lol):

1. Sign in with GitHub.
2. Install the `grug-tribe` GitHub App on the repos you want reviewed.
3. Turn personas on or off per repo in the dashboard.
4. Open a PR. Chief, Elder and Guard post their checks on it.

The hosted instance is allowlist-gated: open an issue on this repo to ask
for access.

To make Grug gate merges, add `Grug - Elder` (and `Grug - Chief` if you
want the Hunt Plan enforced) as required status checks on the branch.

To run your own Grug instead (it is AGPL-3.0), follow
[`docs/SELF_HOST.md`](docs/SELF_HOST.md). The checked-in `infra/pulumi/`,
`k8s/`, and `.github/workflows/` files target the hosted `quadseven/grug`
fleet and require completing the fork customization checklist in
[`docs/SELF_HOST.md`](docs/SELF_HOST.md); Configuration below summarizes what
you must bring.

## How it works

```mermaid
flowchart TB
    gh["GitHub"]
    browser["Browser"]

    subgraph cf["Cloudflare"]
        pages["web SPA<br/>Cloudflare Pages"]
        tunnel["Worker + tunnel"]
    end

    subgraph k8s["Kubernetes"]
        webhook["grug-webhook<br/>HMAC verify, Chief inline,<br/>SQS enqueue for async personas"]
        api["grug-api<br/>OAuth, /me, /installations"]
        consumer["grug-consumer<br/>Elder, Guard, Teller, Smasher<br/>from SQS"]
        poller["grug-poller<br/>CronJob, every 15 min"]
    end

    subgraph aws["AWS"]
        sqs[("SQS")]
        keys["KMS + SSM"]
    end

    pg[("Postgres<br/>CNPG")]
    llm["LLM backends"]

    gh -- "webhook" --> tunnel
    browser --> pages
    pages -- "API calls" --> tunnel
    tunnel --> webhook
    tunnel --> api
    webhook -- "Elder, Guard, Teller, Smasher jobs" --> sqs
    sqs --> consumer
    consumer --> llm
    k8s -- "state" --> pg
    k8s -. "tokens, secrets" .-> keys
    k8s -- "check runs, comments" --> gh
```

| Part | What it does | Code |
|---|---|---|
| web | Landing page and dashboard (React + Vite) on Cloudflare Pages | [`web/`](web/) |
| grug-webhook | Checks GitHub's signature, runs Chief inline, and queues Elder, Guard, Teller, and Smasher onto SQS | [`services/webhook/`](services/webhook/) |
| grug-consumer | Waits for a PR to settle, then runs Elder, Guard, Teller, and Smasher jobs from SQS, plus reruns and `/grug ask`. When Elder schedules another pass after a degraded review, asks the queue to deliver it again after 30 seconds. A private review keeps each finished cohort for a day, so the next pass reviews only what is left or changed (ADR-0021) | [`services/webhook/consumer.py`](services/webhook/consumer.py) |
| grug-poller | Reconciles missing and stuck checks across Chief, Elder, Guard, Teller, and Smasher, and polls reactions on Grug's comments | [`services/webhook/poller_handler.py`](services/webhook/poller_handler.py) |
| grug-api | GitHub sign-in, the dashboard's reads and writes, admin | [`services/api/`](services/api/) |
| Personas | Chief, Elder, Guard and the rest, shared by both services | [`services/_shared/personas/`](services/_shared/personas/) |
| Deploy | Kubernetes manifests, and Pulumi for the AWS side | [`k8s/`](k8s/), [`infra/pulumi/`](infra/pulumi/) |

Postgres holds installs, repo settings, review history and learnings. KMS
encrypts users' OAuth tokens, and pods read the App key and LLM keys from
SSM at runtime. [`docs/NETWORK-TOPOLOGY.md`](docs/NETWORK-TOPOLOGY.md) has
the request flows and trust boundaries.

## Run and test locally

You need Python 3.13 and [uv](https://docs.astral.sh/uv/); the web app also
needs Node 24. CI (`check.python.yml`) runs these four targets against a
Postgres service container:

```bash
docker run -d -p 5432:5432 -e POSTGRES_PASSWORD=test \
  -e POSTGRES_DB=grug_test postgres:18-alpine
export GRUG_TEST_DATABASE_URL="postgresql://postgres:test@localhost/grug_test"

make webhook-test
make scripts-test
make api-test
make pg-test
```

Without `GRUG_TEST_DATABASE_URL` the store tests skip, and without
`opengrep` or `semgrep` on your PATH the SAST rule tests skip; CI has both.
`make test` runs the first three targets in one go. All three targets are
hermetic with respect to AWS configuration (they pin fake AWS test defaults
automatically and clear ambient AWS profiles, so no `AWS_DEFAULT_REGION` or
AWS credentials are needed locally). `scripts-test` ends with
`make review-lint`, Elder's own lint rules on the lines you added.

The web app, as `check.web.yml` runs it:

```bash
cd web
npm ci
npm test
npm run build
npm run dev        # local server on port 5173
```

## Configuration

**Per repo**, an optional `.grug.yaml` at the repo root tunes Elder. On PRs
targeting the default branch, Elder reads it from the PR's base commit; on PRs
targeting any other branch, it reads from the default branch head (falling back
to the default branch name or an empty ref if lookup fails), so author-writable
steering files never load and a PR cannot loosen its own review.

| Key | Effect |
|---|---|
| `ignore` | Path globs Elder never reviews |
| `corpus` | Path globs marking a labeled defect corpus: Elder reads them as data, drops findings anchored on them, counts them as reviewed, and names them in the check summary |
| `path_instructions` | Extra review instructions for files matching a path |
| `min_inline_severity` | Findings below this level (default `medium`, security findings excepted) get no inline comment and need no answer: the summary lists them, and the one board comment gives each with its message, up to 1500 characters and 20 notes, and says how many more the summary holds. `low` posts every finding inline |
| `skip_prs` | Skip Elder and Teller for PRs matching `authors`, `labels` or `title_patterns` |
| `security_review_paths` | Path globs that replace the default sensitive-path list for the code-only security pass (an empty list turns the pass off for the repo) |
| `elder_blocking_cap` | Max blocking model findings per PR that post inline (default `5`; `0` for no cap); requires `GRUG_COMMENT_BUDGET` on the deployment |
| `elder_drip_feed` | Hold new below-critical model findings on unchanged lines in later review rounds (default `true`); requires `GRUG_COMMENT_BUDGET` on the deployment |
| `elder_fast_lane` | Let a low-risk PR (docs only, tests only, or a small diff off sensitive paths, judged from the diff alone) take Elder's fast review lane (default `true`); `false` puts every PR in the full lane. Each Elder summary names the lane and why (ADR-0029) |
| `elder_mute_min_labeled`, `elder_mute_below_precision`, `elder_mute_locked_classes` | A finding class with enough labeled history (default 20) and a fixed-rate below the threshold (default 0.2) stops posting inline and shows on the board and summary as muted; high and critical findings, locked classes, and security or SAST findings never mute, even below high severity |

```yaml
ignore:
  - vendor/**
  - "*.lock"
path_instructions:
  - path: "k8s/**"
    instructions: Check every container sets resource requests and limits.
min_inline_severity: high
```

[`docs/REPO_CONFIG.md`](docs/REPO_CONFIG.md) has the details. Which
personas run, and whether Elder and Guard block, is set per repo in the
dashboard.

**Self-hosting**: the checked-in `infra/pulumi/`, `k8s/`, and
`.github/workflows/` files target the hosted `quadseven/grug` fleet and
require fork edits before deploying to your own account and cluster (complete
the [fork customization checklist](docs/SELF_HOST.md#fork-customization-checklist)
in [`docs/SELF_HOST.md`](docs/SELF_HOST.md)). You supply:

| Setting | Where | What it does |
|---|---|---|
| GitHub App ID, private key, webhook secret, OAuth client ID and secret | SSM under `/grug/` | Your own App; [`docs/HITL_PREREQUISITES.md`](docs/HITL_PREREQUISITES.md) registers it |
| Database URL | SSM `/grug/database-url` | Your Postgres for the `grug_kv` table |
| Domain, AWS region, Cloudflare zone and token | Pulumi stack config (`Pulumi.prod.yaml` for `iac.deploy.yml`, or `Pulumi.dev.yaml` from [`Pulumi.dev.yaml.example`](infra/pulumi/Pulumi.dev.yaml.example) for local `make pulumi-*`) | Provisions SQS, KMS, S3 and IAM |
| LLM API keys | SSM, named by the `*_SSM` env vars in [`k8s/`](k8s/) and read by `infra/pulumi/__main__.py` | Elder's cloud model backends (public repositories) |
| Private inference gateway & Cave models | `GRUG_CAVE_GATEWAY_URL` and `GRUG_CAVE_*_MODEL` env vars in `k8s/webhook-deployment.yaml` and `k8s/consumer-deployment.yaml` | Required for private repositories (ADR-0030): a self-hosted inference gateway serving `/private/v1/chat/completions` without redirects (or a configured deep arm via `GRUG_DEEP_ARM_MODE` + `GRUG_DEEP_SHADOW_URL` + `GRUG_DEEP_SHADOW_MODEL`) and matching Cave model overrides; also required for secret-finding judgment, `/grug docstrings`, and `/grug tests` |
| `GRUG_APP_FOOTER_AUTHORS` | Env of the webhook, consumer, and poller | Comma-separated GitHub App bot logins whose Loom footer supplies Elder's author family, for example `example-lane[bot]`. Logins match exactly, ignoring case. Other Apps can use `GRUG_APP_AUTHOR_FAMILIES` with semicolon-separated `login:family` pairs. |
| `GRUG_DATADOG_ENABLED` | Env of each Deployment and CronJob (services), and a repository Actions variable read by `web.deploy.yml` (web RUM) | Off unless truthy; see [`docs/SELF_HOST.md`](docs/SELF_HOST.md). Datadog has been off on the hosted instance since 2026-10-05. |

Not in this repo: an AWS account, a Cloudflare account with a tunnel, a
Kubernetes cluster with arm64 nodes, `cert-manager` (`pki-intermediate`
`ClusterIssuer` for Roles Anywhere) and an image registry, and a Postgres
server. [`docs/SELF_HOST.md`](docs/SELF_HOST.md) walks through each step and
lists every required fork edit.

## Status

Open work is tracked in the goal
[#1143, "the review bot makes lane PRs better and never slower"](https://github.com/quadseven/grug/issues/1143).

## Contributing

Changes land through a pull request; direct pushes to `main` are refused.
The branch rules require `grug python tests`, `Grug - Chief` and
`Grug - Elder`, and a PR merges only once Elder passes on its head commit.
Read [`AGENTS.md`](AGENTS.md) first: this repository is public.

Grug reviews its own repo, so fill in the Hunt Plan from the
[PR template](.github/pull_request_template.md). Chief applies the same checks to App-authored and human-authored pull requests. Agent attribution and lane footers never exempt the plan:

| Check | Passes when | Blocks? |
|---|---|---|
| `why` | `## Why` (or `## Summary`) has at least 5 words | yes |
| `acceptance` | `## Acceptance criteria` (or `## Test plan`) has 3+ non-empty bullets | yes |
| `estimate` | The body says `Size: XS`, `S`, `M` or `L` (XL must be split) | yes |
| `scope-fence` | `## Out of scope` is not empty | yes |
| `linked-issue-completeness` | Every box of each closing-keyword ticket is ticked, met by a merged PR on that ticket, or quoted `- [x]` with an `Evidence:` line under `## Ticket evidence` | yes |
| `linked-issue-epic` | Every ticket the body names is an epic or belongs to one | yes |
| `ticket-evidence` | Every unticked box of each `Refs` or closing-keyword ticket is named under `## Ticket evidence`: ticked with an `Evidence:` line, or in a plain `After the merge:` or `Deferred:` line; behind a closing keyword, only `Evidence:` counts | yes |
| `open-box` | The body holds no unticked checkbox. What only a later reading can prove is a plain `After the merge:` line, and stays an unticked box on the ticket | advisory; blocks where `tpm_open_box_blocking` is set for the repository, or `GRUG_OPEN_BOX_BLOCKING_OWNERS` names its owner |
| `operator-hold` | Every step under `## Operator steps before merge` is checked and no unchecked box says to hold the merge | yes |
| `issue-link` | The body links a ticket, e.g. `Refs #N` or `Part of #N` | advisory |
| `loom-footer` | A PR naming a Loom ticket carries the Loom audit footer | advisory |
| `in-scope` | Every changed file traces to the linked ticket's scope | advisory; blocks where `tpm_in_scope_blocking` is set for the repository |
| `plan` | Optional `## Plan` section; absent or empty is a skipped pass and never fails a PR | advisory |
| `hard-wrapped-body` | PR body prose paragraphs and list items are written one paragraph per line rather than hard-wrapped (included only when wrapped prose is found) | advisory |

Text inside HTML comments does not count, so an unfilled template fails.
Write `Refs #N` rather than a closing keyword: a ticket closes once its
boxes are ticked, not when the PR merges. A pending operator hold blocks regardless of the author or the footer.

Run the same checks before you open the PR. It exits 0 when Chief would
pass and 1 when it would hold the PR:

```bash
make chief-check REPO=owner/name BODY=pr.md   # a body you are about to post
make chief-check REPO=owner/name PR=123       # an open PR
```

`scripts/chief_check.py --skeleton-ticket N` writes a ticket's unticked
boxes verbatim, each in both forms Chief takes; keep one and fill it. `--token-env NAME`
uses an App installation token from that environment variable instead of
an interactive login, and `--create-pr --title T --head B` posts the pull
request only after the real evaluator fully passes; a failed or skipped
ticket read creates nothing.

## Tools

- `make pulumi-preview`: read-only diff of the AWS infra.
- `make smoke`: checks the public endpoints answer.
- `make elder-eval` and `make sast-benchmark`: score review quality on a
  committed corpus. These call real models.
- [`scripts/shepherd.py`](scripts/shepherd.py): read-only operator report.
  `python3 scripts/shepherd.py pr-queue --repo OWNER/NAME` lists open PRs
  by readiness across CI and the four bot comment surfaces. The wait
  starts when Shepherd first observes a clean, green head. For bot review
  bodies and issue comments, cite the permalink in a reply on the PR to
  record acknowledgment.
- `python3 scripts/shepherd.py pr-deploy` traces a merged PR through its
  registry manifest, the current Kubernetes image pin and rollout, and
  the signals named in the PR's acceptance criteria.

```bash
python3 scripts/shepherd.py pr-deploy --repo example-org/example-repo \
  --pr 123 --image registry.example.com/example-service \
  --namespace production --deployment example-service --container app \
  --query-command /path/to/your-query-adapter \
  --baseline metric=your.known_live.metric
```

Use read access to GitHub, the registry (Docker Buildx), and the target
Kubernetes context. Run it for each artifact-producing PR and workload.
Repeat `--pr` to check multiple PRs against the same workload. The registry
must tag the published image with the merge SHA, as the Grug deploy does.
A different live digest leaves the PR unfinished against the current
deployment. For acceptance checks, provide a read-only adapter and a
baseline from the same service and data source as the target. Shepherd
uses the rollout completion time as the start of the query window.
Exit codes for the report are 0 complete, 1 unfinished, and 2 unverified.

- [`scripts/shepherd_verify.py`](scripts/shepherd_verify.py): after a
  deploy, checks a PR's acceptance bullets that name a `Metric`,
  `Log event`, `Endpoint` or `GET` signal.

```bash
python3 scripts/shepherd_verify.py --pr 123 --repo example-org/example-repo \
  --since-epoch "$DEPLOY_FINISHED_UNIX" \
  --query-command /path/to/your-query-adapter \
  --baseline metric=your.known_live.metric
```

The adapter gets `source signal start_epoch end_epoch criterion` and prints
one count. Each source needs a baseline known to emit in the window; a
target is `missing` only when two checks 30 seconds apart both see the
baseline live. Exit codes: 0 observed, 1 missing, 2 unverifiable.

## Troubleshooting

If Grug silently skips a PR, refuses a `/grug` command, blocks a merge with
`diff_too_large`, defers a rerun on low GitHub API budget, or pauses after
rapid pushes, see [`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md) for
exact symptoms, causes, and recovery steps.

## Docs

| Doc | What is in it |
|---|---|
| [`CONTEXT.md`](CONTEXT.md) | Glossary: every term in the code |
| [`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md) | Common PR and slash-command errors, causes, and recovery steps |
| [`docs/RUNBOOK.md`](docs/RUNBOOK.md) | Operations: first deploy, secret rotation, tear-down and rebuild |
| [`docs/SELF_HOST.md`](docs/SELF_HOST.md) | Running your own Grug |
| [`docs/HITL_PREREQUISITES.md`](docs/HITL_PREREQUISITES.md) | Registering the GitHub App |
| [`docs/NETWORK-TOPOLOGY.md`](docs/NETWORK-TOPOLOGY.md) | Request flows, placement, trust boundaries |
| [`docs/COMMANDS.md`](docs/COMMANDS.md) | Slash commands, authorization gates, and PR label triggers |
| [`docs/REPO_CONFIG.md`](docs/REPO_CONFIG.md) | `.grug.yaml` reference |
| [`docs/adr/`](docs/adr/) | Architecture decision records |

## License

[AGPL-3.0](LICENSE). If you run a modified Grug as a network service,
[`docs/SELF_HOST.md`](docs/SELF_HOST.md) explains what you owe its users.
Grug not lawyer. Grug just guard.
