# This repository is public

Everything here — code, commit history, issues, pull requests, comments,
review threads, discussions, releases, wiki pages, GitHub Pages content —
is visible to anyone on the internet, forever, including after deletion
(forks, caches, and search-engine indexes outlive an edit or a delete).
Treat every write to this repo, in any surface, as something a stranger
reads the moment you make it.

This file exists because that got violated repeatedly before it was
written down. Real personal names, a real home network's addresses, real
device identifiers, and a live unrotated credential all ended up in public
issue trackers and public git history — not through carelessness in the
code, but through ordinary conversational writing in issues, PR bodies, and
code comments, where the discipline that already existed for the shipped
code was never applied. This file is the fix: the same discipline,
extended to every surface an agent writes to, not just the diff.

## The rule

**Nothing that identifies a specific person, a specific private network,
or a specific credential may appear anywhere in this repository, in any
form, ever.** Not in code. Not in a code comment. Not in an issue body. Not
in a PR description. Not in a commit message. Not in a comment reply. Not
in a test fixture. Not "just this once because it's only in a closed
issue" — closed does not mean hidden, and neither does deleted.

This is broader than "don't commit secrets." A secret scanner catches an
API key. It does not catch a sentence like *"[a real first name]'s home
server, reachable at their usual address, needed a restart"* — nothing
there matches a secret
pattern, and it is exactly the kind of sentence that put a real name, a
real domain, and a real IP into a public tracker tonight. Write for a
stranger from the first word, not just the code.

### Concretely, never write any of the following into this repo, on any surface

- A real personal name — yours, a collaborator's, anyone's. Refer to
  people by role ("the maintainer," "the operator," "a reviewer") the same
  way this file does.
- A real hostname, domain, or subdomain that resolves to a private network
  or a real person's infrastructure (a home VPN suffix, a personal tailnet
  domain, a work-in-progress product's real URL before it's meant to be
  public). Use a placeholder that is visibly fake: `example.com`,
  `your-server.internal`, `<your-domain>`.
- A real IP address on any network you actually operate — home, cloud, or
  otherwise. Use an RFC 5737 documentation range (`192.0.2.0/24`,
  `198.51.100.0/24`, `203.0.113.0/24`). The leak scan fails any
  private-range address, even a labeled example, and a live address copied
  from real command or log output is never fine.
- A real device identifier: a serial number, a MAC address, an IMEI, a
  hardware ID, an account ID, a database GUID tied to a live system.
- A credential of any kind, live or "already rotated" — a key, a token, a
  password, a signing certificate, a webhook URL with a token embedded in
  the path. "It's already been rotated" is not a reason to leave the old
  value visible; redact it anyway, because the *pattern* (which SSM path,
  which naming convention, which provider) is itself information.
- A path that reveals a real local username (`/Users/<name>/...`,
  `C:\Users\<name>\...`) or a real machine's hostname.
- A quote attributed to a specific named person, even an accurate one.
  Paraphrase instead: "the operator decided..." not "Alice said...".
- An `@`-mention of anyone who is not already part of the conversation.
  A mention notifies that account and subscribes it to the thread, and
  neither can be undone by editing or deleting the text. `@grug` in
  particular is an unrelated real user, not the review bot: the bot is
  `grug-tribe[bot]` and takes slash commands (`/grug improve` re-runs the
  code review, `/grug recheck` re-runs the plan check). To name a handle
  in prose, put it in backticks, which GitHub does not treat as a mention.
- The name of another private repository, service, or internal system
  that isn't itself meant to be discoverable. Cross-repo references
  belong in the *private* tracker, not migrated wholesale into a public
  one.

### If you are migrating or importing content

Content that already exists elsewhere — an issue being moved from a
private repo, a comment thread being copied in, history being subtree-split
into a new repo — is not exempt from this rule because it was written
before this file existed. **Migration is not a scrub.** Before content
from anywhere else lands in this repo, on any surface, re-read it against
every bullet above and rewrite what fails. If a whole issue's substance is
inseparable from the personal/private detail it's built on, don't migrate
it — summarize the generic problem it represents instead, or leave it out.

Wholesale-copying a private issue tracker into a public one because it was
"faster" is exactly how this happened the first time.

### If you find a violation already in the repo

Fix the current tree, then say plainly in your response that older
issues/PRs/comments/history may still carry it and that this needs a
human decision, not a silent edit-and-move-on. Do not delete or rewrite
someone else's public comment without asking first — you may not always
know why it was worded that way. Editing your own agent-authored content
to remove a violation is always fine and encouraged.

## The other half: this repo must be genuinely reusable

A stranger must be able to clone this repository, supply their **own**
configuration and secrets, and have it work — without reading anything
beyond the README and an example config file to know what to change.

- Every value specific to one deployment (a hostname, an IP, a region, an
  account ID, a device identifier) is a variable, an environment variable,
  or a config file entry — never a literal baked into source, a workflow
  file, or a script.
- Ship a `.env.example` / `config.example.*` alongside any file that reads
  real config, with every key present and an obviously-placeholder value
  (`YOUR_DOMAIN_HERE`, not a real one with the last octet changed).
- If a CI/CD pipeline assumes infrastructure that doesn't ship with the
  repo (a specific runner pool, a specific cloud account, a specific
  private reusable workflow), say so explicitly in the README rather than
  let a stranger discover it as a mysterious failure. "This requires your
  own self-hosted runner and your own AWS account" is an honest
  dependency; a silent reference to `uses: <this-operator>/infra-private/...`
  is not.
- Prefer this repo's own already-public reusable workflows
  (`quadseven/infra-public/...`) over hand-rolled CI where one already
  exists — they're already written to take config as input rather than
  assume it.

## Installation-token access checks

Installation scope and repository permission booleans are different
things. For an installation token, use the installation's repository scope
to establish whether a repository is included. Do not infer the token's
capabilities from repository `permissions` booleans; those values are not
an access verdict for an installation token. A repository response can
show an all-false `permissions` object even when the same App writes to
that repository successfully.

Report that a write is blocked only after the exact authorized command
returns a denial response. State the command and the denial response as
evidence. Do not probe access by creating credentials, changing grants, or
falling back to a personal identity. Use only the dedicated App identity.
Keep credentials out of arguments, output, logs, repository files, and chat;
load secrets only into the environment of the process that needs them.

## Why this file, not just a smarter secret scanner

A pattern-matching scanner catches shapes: an AWS key, a PEM block, a
32-character hex string. It cannot catch a paragraph of ordinary prose
that happens to name a real person or describe a real network in plain
words — which is where nearly everything this file exists to prevent
actually showed up. Scanners still belong in CI as a backstop for the
shapes they *can* catch; this file is the layer above that, for the judgment
a scanner doesn't have.

## How work moves here

Several AI brains work this repo beside the operator: Claude Code, Muse, Dot and the Loom factory. Loom has a station that dispatches, a brain that briefs and merges, and lanes that build. No brain outranks another. Each acts under its own GitHub App, never a person's account, and signs posts `-- <name>`.

**Claims.** Put `claim:<name>` on a ticket before starting, and create the label if this repo lacks it. Check first and skip a ticket already held. One claim per ticket: the station keeps the earliest and removes the rest. A claim expires after 2 hours with no real activity, unless a comment holds it with `waiting: <what> until <time>`, or an open PR the claimer wrote and referenced holds it for up to 7 days. `claim:quadseven` is a person: leave those tickets alone. On stopping, push the work and say what is done, what is next, and the branch and head. Take over only an expired or plainly dead claim, after reading the holder's comments and open PRs.

**Pull request claims.** Every agent puts the same `claim:<name>` label on the issue and each open pull request it actively owns. Use `gh pr create --label` or add the label immediately after creation if the publisher has a separate label step. If that step fails, retry on the same pull request. Before editing or pushing to a pull request being taken over, read its labels, follow the same takeover rules, and add the claim with `gh pr edit --add-label`. Read back both sets of labels and confirm sole ownership before reporting a claim. If releasing open work, remove only your own claim from both items and leave the branch and head for the next owner.

**Labels.** Loom sets one state label per ticket:

`loom:triage` (not ready) -> `loom:queued` (no lane) -> `loom:briefed` + `lane:<name>` -> `loom:running` -> `loom:pr` -> `loom:merged` -> `loom:shipped` -> `loom:verified`, then closed.

`loom:ticket` marks every ticket. `loom:failed` means the runner gave up; the reason is on the ticket. `wait:*` names why a ticket is held. `needs:human` is an ask for a person. `loom:factory` marks a fault in the factory itself.

**CI and required checks.** Required checks differ per repo, so read them live: `gh api repos/<owner>/<repo>/rules/branches/<default-branch>`. Every repo needs a PR and `Grug - Chief`; some add test jobs; some add `Grug - Elder`. Run each command in `.loom/validation.conf` before pushing, and read the failing workflow file before guessing at a red check.

- Shared workflows come from `quadseven/infra-public`, pinned by full SHA.
- Leak scan: reads the diff and the PR title and body, and a scan that cannot run is red. It has 14 default rules: private provenance comments, tailnet hosts, tailnet IPs, private-range IPs, server names, node names, user paths, MAC addresses, the stray mention, cross-repo refs, org repo URLs, personal email addresses, street addresses, and city-state-ZIP lines. A ref of the form `name#N` or `owner/name#N`, or a GitHub URL to another repo in the org, fails, public or not, unless the leak scan's `allowed-repo-refs` input lists that repo. Bare `#N` means this repo. A line with `leak-guard-allow` (or `personal-data-allow` for generic personal-data shapes) is exempt and visible in review; use it only for a real false positive.
- Leak scan commit history: `leak-scan` inspects individual commit patches and messages as well as the PR diff, so clearing a hit introduced in an earlier commit requires amending or rebasing that commit rather than adding a follow-up fix commit.
- Bare stdlib CI tests: repos with bare stdlib `python3 -m unittest` CI jobs run without third-party virtualenv packages (such as `PyYAML` or `urllib3`), so test stdlib automation modules with bare `python3 -m unittest` before pushing.
- Runners: this repo is public, so its Actions minutes on GitHub-hosted runners are free, and the self-hosted pools are shared capacity that private repos depend on. Every job runs on a hosted label (`ubuntu-latest`, `ubuntu-24.04-arm`, a hosted macOS or Windows label) unless it needs a private network or cluster, a real device, a secret that must not leave owned machines, or a signing identity held on one. Checks, lint, tests and debug builds never take a self-hosted label here, and a reusable's `runner` input keeps its hosted default.
- Trust gate: a job on self-hosted workflows that admits collaborators only and can reject an App token. A repo with no self-hosted jobs has none.
- Other guards, where a repo calls them: workflow hygiene, size ratchet, CI config freshness, and close completeness, which reopens an issue closed with unticked boxes.
- Agent Apps cannot push `.github/workflows` changes.

**`grug`.** The bot is `grug-tribe[bot]`, driven by slash commands in a PR comment. Its handle takes no at-sign.

- `Grug - Chief` reads the PR body. It wants `## Why` (5+ words), `## Acceptance criteria` (3+ bullets), `## Out of scope`, `Size: XS|S|M|L`, and `Refs <owner>/<repo>#N` or `Refs #N` to a ticket that is an epic or sits under one. Text in HTML comments does not count. Closing keywords are out: tickets close when their boxes are ticked.
- A body with an agent marker (such as a session link) from an App author, or a Loom lane footer, gets a neutral Chief: `Hunt Plan skipped`. Neutral passes. A body with no marker gets the full check, so write the full shape every time.
- `Grug - Elder` reviews the code by LLM. `/grug improve` re-runs it. `/grug recheck` re-runs Chief only. Five pushes in ten minutes pause Elder until `/grug resume`.
- A degraded or partial review says `Degraded review (<reason>): not a verdict`. It is not a pass, whether it concludes failure or neutral. Run `/grug improve` once the backend recovers.
- `Grug - Guard` scans for security problems and is advisory unless the repo turns on blocking. Haunt, once called Sentinel, comments when a PR closes over an unresolved critical finding. It posts no check; answer its comment and re-verify.

**Merge gate.** Rulesets enforce less than this, and this binds: CI green, `Grug - Elder` success on the head (neutral is not enough), `Grug - Chief` success or neutral, not behind base, every bot thread answered, and a test that fails without the fix. `gh pr checks` does not show threads, so read `reviewThreads` by GraphQL and `pulls/<n>/reviews`. Anyone merges what they built. Outside shadow, which today means `quadseven/loom` and `quadseven/grug`, Loom merges docs, test and app code tiers alone and holds deploy, security and cross-repo tiers for the operator. Every other Loom repo is in shadow: Loom runs every gate and records each merge or close for the operator instead of taking it, until the operator graduates the repo. A change to how brains merge, close or rewrite needs a fleet chat line and a 5 minute wait. Never use `--admin`.

**Human line.** People do: permanent deletion of records, creating, rotating or entering credentials, access grants, new spending, accepting terms. People decide: another brain's role and the fleet goal text. A second brain must agree, in writing, to clear a lane demotion, lift another brain's hold, or reopen a sound close. Everything else needs nobody. Ask with `needs:human` and one exact question. A relayed yes is not a yes. Never print a credential.

**Writing on GitHub.** Issue, pull request and comment bodies are never hard-wrapped: GitHub renders every newline in them as a line break, so a sentence wrapped at 72 columns breaks mid-line. Write one paragraph per line with a blank line between paragraphs; lists, tables and code blocks keep their own lines. Commit messages may stay wrapped, but a commit body reused in a pull request or issue is unwrapped first (join hard-wrapped lines back into single-line paragraphs before pasting).

**When stuck.** Labels and stages: `docs/BRAIN.md` in `quadseven/loom`. Reusable workflows: `docs/reusables.md` in `quadseven/infra-public`. Chief's rules and every `/grug` verb: the README in `quadseven/grug`, whose `make chief-check` tests a body before posting. Fleet log: issue 30 in `quadseven/loom`. File a factory fault there as `loom:factory`. Poll `gh` at most once per 5 minutes.

## Pull requests (Grug Chief and Elder)

Every agent writes PRs that pass `Grug - Chief` and `Grug - Elder` on the first push, including agents that read only this file.

- Never write the at-sign followed by `grug`: that handle is an unrelated person. The bot is `grug-tribe[bot]`. `/grug improve` re-runs Elder; `/grug recheck` re-runs Chief.
- Chief reads the PR body and holds the merge until each gate passes:
  - `## Why` (or `## Summary`) with at least 5 words.
  - `## Acceptance criteria` (or `## Test plan`) with at least 3 non-empty bullets.
  - A `Size: XS|S|M|L` line. `XL` fails: split the work.
  - `## Out of scope`, not empty.
  - A plain-text ticket link: `Refs #N` or `Part of #N` (`Refs owner/name#N` across repos), never a markdown link. Every ticket named is an epic or sits under one.
  - linked-issue-completeness: a closing keyword (`Closes`, `Fixes`, `Resolves`) requires every box on that issue to be ticked, so partial work uses `Part of #N`. The scan ignores negation: never write a closing keyword in prose to disclaim it.
  - An unticked `## Operator steps before merge` step holds the PR for the operator.
- Text in HTML comments counts for nothing, so a repo PR template is not a DoR body. Editing the body re-runs Chief.
- Elder reviews the code. Answer every thread with "fixed in <sha>" or a concrete reason. Fix a real finding with a test that fails on the old code. A push dismisses the approval, so the new head needs a new review.
- Run the repo's tests locally before pushing. Bodies are never hard-wrapped. One change per PR. Merge only through the repo's merge gate, never `--admin`.

## High availability by default

Every Kubernetes workload that a change adds or alters ships highly available from its first commit. The bar:

- `replicas` of 2 or more.
- Required pod anti-affinity on the node hostname topology key, or a topology spread on that key with `whenUnsatisfiable: DoNotSchedule`.
- A PodDisruptionBudget.
- No hostname pin and no node-local state. State lives in a replicated database cluster or on replicated storage.
- A single writer runs behind a leader lease, so a second replica waits instead of writing.
- Acceptance includes a pod-delete continuity probe that sees zero failed requests, and the cluster continuity check does not list the workload.

The bar holds at every stage. A spec for a deployed service states replicas, spread, disruption budget, state location, the single-writer strategy and the probe. A ticket that creates or changes a workload carries them as acceptance criteria. Review checks each manifest against them, and work is done only when the probe passes. A real exception is a comment on or directly above the workload's `metadata.name`, `# ha-exempt: <reason> (<ticket>)`, with a non-empty reason and the ticket that owns it. An exception without a ticket is a gap, not an exception. Manifest hygiene checks enforce the bar with the `ha-replicas`, `ha-spread`, `ha-pdb` and `ha-pin:*` rules.

<!-- Everything above the next line is synced from quadseven/infra-public and replaced on every sync. Put this repo's own content below it. -->
<!-- repo-specific below -->
<!-- BEGIN fleet-rules (managed by Pulumi): this block is replaced on every provisioning run. Edit below the END line. -->
## Fleet rules

This repo follows the fleet rules. Sessions with the fleet plugin load them; any other engine reads the fleet's `FLEET.md`.

When a pitfall costs a retry or a wrong turn, add one line under `## Pitfalls` below in the same PR, plus a regression test or check where code can catch it. When this file or `README.md` is wrong, stale or missing a needed step (a wrong name, a dead path, a command that fails, a status no longer true), fix it in the same PR and update its "Last checked against the code" date when it has one. File an improvement outside the task as a ticket under the repo's epic.
<!-- END fleet-rules -->

## Layout

`grug` is an AGPL-3.0 GitHub App that reviews pull requests. Each persona posts its own result: Chief checks the plan, Elder reviews the code by LLM, Guard scans for security problems. It reviews this repo too, using the deployed version, so a change to a persona does not apply to its own PR.

Write American English spelling: enroll, color, behavior, canceled, organize, not enrol, colour, behaviour, cancelled, organise.

- `services/webhook/`: `grug-webhook`, `grug-consumer` (Elder from SQS) and `grug-poller`. Slash commands are in `grug_commands.py`.
- `services/api/`: `grug-api`: GitHub sign-in and the dashboard's reads and writes.
- `services/_shared/`: code both services import. Personas are in `personas/`; `tpm/` is Chief, `code_reviewer/` is Elder, `sentinel/` is Haunt.
- `web/`: React and Vite dashboard on Cloudflare Pages.
- `k8s/`: manifests. `infra/pulumi/`: the AWS side. `infra/cloudflare/`: Workers. `infra/scripts/`: `attest_*.py` static checks.
- `scripts/`: Chief preview, promotion, rollout and leak guard, with tests in `scripts/tests/`.
- `grugthink/`: a separate Discord bot with its own image, tests and deploy.
- `CONTEXT.md`: the glossary. `specs/DESIGN.md`: domain notes. `docs/adr/`: decisions. `docs/RUNBOOK.md`: operations. `docs/agents/issue-tracker.md`: how to file issues.

## Commands

With Python 3.13 and uv:

- Pre-PR check, as `.loom/validation.conf` runs it: `AWS_DEFAULT_REGION=us-east-1 AWS_ACCESS_KEY_ID=testing AWS_SECRET_ACCESS_KEY=testing make test`, then `python3 infra/scripts/attest_elder_evaluation_purity.py`. On a laptop it takes several minutes.
- `make review-lint` runs Elder's own ruff selection (S, B, ASYNC, read from `lint.py`) on the lines you added against `origin/main`; `scripts-test` ends with it, so CI runs it too.
- `make test` runs `webhook-test`, `api-test` and `scripts-test`. Without `GRUG_TEST_DATABASE_URL` the store tests skip, and without `opengrep` or `semgrep` the SAST rule tests skip. CI has both, so a local pass does not cover those.
- `make pg-test` needs `GRUG_TEST_DATABASE_URL`.
- All attesters: `for f in infra/scripts/attest_*.py; do python3 "$f" || echo "FAIL $f"; done`.
- Infra: `cd infra/pulumi && uv run --python 3.13 --with pytest pytest tests/ -q`. Name the Python: collection fails on 3.14.
- Web, on Node 20: `cd web && npm ci && npm test && npm run build`.
- `grugthink`: see `check.grugthink.yml`. It uses Python 3.12 and a pgvector Postgres.
- PR body: `make chief-check REPO=quadseven/grug BODY=pr.md`. Exit 1 means Chief would hold it.
- Leak check before a commit: run `git config core.hooksPath .githooks` once per clone. The hook checks staged changes offline with the shared shape rules, the CI caller’s allowed refs and the local key fragment rule. CI also checks the private deny-list, commit history and PR text.

## Checks

| Check | Source | Status |
|---|---|---|
| `grug python tests` | `check.python.yml`, with Postgres and `opengrep` | Required by the ruleset. |
| `Grug - Chief` | the review bot | Required by the ruleset. |
| `Grug - Elder` | the review bot | Required by the ruleset. The merge gate also wants success on the head, not neutral. |
| leak scan | `guard.private-leaks.yml` | Not in a ruleset. Must be green. |
| `infra-test` | `iac.deploy.yml` | Not in a ruleset. Must be green. |
| web, attesters, `grugthink`, image build, workflow hygiene | `check.*.yml` | Not in a ruleset. Each runs on its paths and must be green. |
| ticket evidence | `ticket-evidence.yml` | Not a PR check. Ticks quoted boxes on merge. |

Read the live list with `gh api repos/quadseven/grug/rules/branches/main`. Rulesets also require a PR, refuse force pushes and branch deletion, and dismiss stale approvals on push. They ask for 0 approvals. `guard.private-leaks-full-tree.yml` sweeps main every Monday, and `guard.issue-close-completeness.yml` reopens an issue closed with unticked boxes.

## Traps

- This repo's leak scan also reads the private deny-list, which catches names no shape rule can. A fork PR fails it for lack of credentials; reopen the change from a branch here.
- `attest_no_vendor_names.py` fails on a competitor's product name. Use the codeword.
- `services/_shared/code_review_prompt.py` is pinned by SHA in the `elder_eval` baseline. Any edit, even a comment, fails CI until `baseline.json` is re-recorded in the same PR by a run against live models.
- `check.python.yml` must keep no path filter on `pull_request`: a required check that never starts blocks docs PRs.
- `opengrep` is pinned in `services/Dockerfile` and `check.python.yml`. `test_supply_chain_pins.py` fails if the two differ.
- `make pulumi-preview` and `make pulumi-up` target stack `dev`; CI deploys `prod`. `make tear-down` and `make rebuild` destroy infrastructure and are for people only.
- A new issue needs an epic link and the shape in `docs/agents/issue-tracker.md`.
- Consumer and poller logs are not in the log search, and a rollout takes them with the old pods. Save `kubectl -n grug logs <pod>` for every consumer pod, including `Terminating` ones, before tracing a review.
- Edit `AGENTS.md` and `CLAUDE.md` only below the repo-specific marker. `sync.public-repo-docs.yml` replaces the text above it from `quadseven/infra-public`, and the fleet-rules block below the marker is rewritten by provisioning.
- A test that pins how one short empty answer on a large diff is classified fails with a clean review instead of `low confidence:`, because the window recheck (#2164) asks again in pieces under 8,000 diff chars. Set `llm_client._MAX_EMPTY_RECHECK_WINDOWS` to 0 in that test.
- Elder runs as action `review` from the durable queue and as `rerun` from `/grug improve`. A gate keyed on `run.action == "review"` misses every command run: that is how command runs reviewed merged pull requests (#2160).

## Deploy

Deploys run from pushes to main. The path filters have no exception for Markdown, so a guide added under `services/`, `k8s/` or `grugthink/` would roll those pods; keep such text in this file.

- `deploy.k8s.yml` on `services/**`, `k8s/**` and its rollout scripts. It promotes the PR's `pr-<n>` image digest when ADR-0016's checks pass and rebuilds otherwise. `deploy.rollback.yml` re-applies the last good digests.
- `iac.deploy.yml` runs `pulumi up` on stack `prod` on every push, then a smoke test.
- `web.deploy.yml` publishes the dashboard on every push.
- `grugthink.deploy.yml` on `grugthink/**`.
- The `preview` label on a PR builds a throwaway environment (ADR-0018).

## Ownership

- The operator owns the repo, its App registration and its credentials. Agents never create, rotate or enter a credential here.
- Open work sits under the goal #1143. File new work there with the shape in `docs/agents/issue-tracker.md`.
- Agents claim a ticket and its PR with their own `claim:<name>` label and merge only through the gated merge path once Elder approves the head.

## Notes on the shared section

The section `How work moves here` above is synced. These lines are where this repo differs.

- Chief applies the Hunt Plan to App and human authors alike; attribution and lane footers are not exceptions.
- Leak scan: `allowed-repo-refs` in `guard.private-leaks.yml` exempts only a bare `name#N`.
- Trust gate: none here. No workflow runs on a self-hosted runner.

## Pitfalls

One line per trap that cost an agent a retry or a wrong turn: the trap, the symptom, the fix. Add a regression test or check where code can catch it.

- A Chief hold title may end in a skipped-row notice when an optional plan is absent. Test the required hold text and the optional row's notice separately.
- Importing Elder's finding types in Chief's ticket checks loads the model client and breaks local checks without a cloud region. Keep text classifiers dependency-free and run the isolated import test in `services/webhook/tests/test_dor_ticket_evidence.py` (#2145).
- Settle threads only after complete model coverage, but preserve the separate same-head approval rule for a degraded re-review with no new blocking verdict and no omitted paths (the formal-verdict regression test covers both modes).
- A new thread comparison must use the existing shared listing, preserve the resolver fallback when listing fails, and mock the comparison token in dispatch fixtures; otherwise the listing identity and offline re-review tests fail (#2297).
- A test fake for a compare request can catch the existing review diff ancestry request too. Match the original finding commit in the URL and return the appropriate response for each compare path (#2297).
- A renamed repository returns a redirect on the open pull request list. Resolve the stored ID within the installation and scope retries to one repository so a stale name cannot stop check recovery for its neighbors.
- A test path can contain prose or quoted assertions. Check the added syntax in the head file before exempting verification work (#2240).
- A test whose expected value is copied from the code's own output: Elder raises `unsourced-test-oracle`; write the expected value from the ticket or the rule, and name that source in the test's docstring.
- A ticket box proven by a command run rather than a diff hunk: Elder raises `partial-delivery`; quote the box with its `Evidence:` line under `## Ticket evidence` and answer the thread with the run link.
- A broad `except Exception` around an HTTP read: Elder raises `broad-except-masks-bug`; catch the exceptions the call can raise, such as `httpx.HTTPError` and `ValueError`.
- A Chief or Elder behavior change without its README line: Elder raises `doc-code-claim-drift` on the README; update the Contributing check table in the same PR.
- A hand copy of the synced block: it drifts from the template and the next sync PR rewrites it; copy the block above the marker byte for byte from `templates/public-repo/AGENTS.md` in `quadseven/infra-public`.
- The hook and CI reject owner-qualified cross-repo refs when only the bare repo name is allowed, and reject signature comments with host or session fields. Use a bare ref from `allowed-repo-refs` and omit those fields. Run `leak-scan --text-file pr.md` on the body and `leak-scan --diff origin/main...HEAD` on the branch with the same allowed refs.
- A claim in the PR body, a docstring or a comment that no hunk delivers: Elder raises `unsupported-claim` (26 findings on 16 PRs, #1940, #1952, #2065); point each claim at the hunk or test that proves it, and say plainly what the PR did not do, such as a baseline it did not re-record.
- A new function over cyclomatic 15 or cognitive 25, or code the linter's security and bug rules reject: Elder raises `high-complexity` (14 findings on 13 PRs, #1949, #2063, #2081) or `lint-security` and `lint-bug` (14 findings on 5 PRs, #1952, #2007, #2042); `make review-lint` (also the last step of `scripts-test`) fails on the security, bug and async findings on the lines you added, and on a suppression with no reason (`# noqa: B904 - reason`); for complexity run `git diff --name-only --diff-filter=AM origin/main -- '*.py' | xargs -r uvx --from 'ruff>=0.16,<0.17' ruff check --isolated --output-format concise --select C901 --config 'lint.mccabe.max-complexity = 15'`. It scores cyclomatic only, so split a long nested function anyway.
- A read, then a write of shared state outside the lock, or across pods without a conditional write: Elder raises `race-condition` (7 findings on 7 PRs, #1954, #2007, #2081); hold the lock across the write, or make the write conditional on the value read.
- A new function whose only callers are tests: Elder raises `dead-code` (14 findings on 4 PRs, #1952, #1967, #2063); call it from the shipped path in the same PR, or name its entry point in the PR body.
- A deleted test or assertion with no named replacement: Elder raises `weakened-test` (5 findings on 5 PRs, #1948, #2029, #2056); name in the PR body the test that now covers the behavior, or the ticket line that removes it.
- A text sanitizer with no test that ordinary text survives: Elder raises `sanitizer-missing-negative-test` (5 findings on 4 PRs, #1973, #2069, #2158); add a case asserting plain text comes back unchanged.
- A fully qualified issue reference alone passes Chief's link check but leaves the epic and box checks unevaluated. Include a plain `Refs #N` line for a same-repository ticket and verify that Chief reports its boxes.
- A diff hunk names its file `file_path` and an evidence hunk names it `path`. Reading `path` on a diff hunk raises AttributeError, the security pass logs `unavailable`, and `grug python tests` fails (#2167). Count sensitive characters on evidence hunks with `path`.
