# Troubleshooting Grug

This guide explains common pull request and slash-command errors for pull
request authors and repository owners. Every entry is organized by the symptom
you see on GitHub, why it happened, and how to resolve it.

Never use an `@` mention to invoke the bot: the GitHub App is `grug-tribe[bot]`
and responds to `/grug <command>` lines. See [`docs/COMMANDS.md`](COMMANDS.md)
for the full slash-command reference.

## Quick index by symptom

| Symptom | Section |
| --- | --- |
| No checks appear on a PR, or `/grug` comments and labels do nothing | [Silent skips](#silent-skips) |
| Adding `grug:improve` or `grug:recheck` removes the label with no refusal reply | [Label-trigger refusal suppression (`grug:improve`, `grug:recheck`)](#label-trigger-refusal-suppression-grugimprove-grugrecheck) |
| Smasher posts no check run and settles a command comment with `-1` | [Smasher global or NetworkPolicy disable silent skips](#smasher-global-or-networkpolicy-disable-silent-skips) |
| Grug replies `Grug refused /grug <verb>: <Persona> is turned off` | [Disabled persona refusals](#disabled-persona-refusals) |
| Grug replies `Grug refused /grug <verb>: the sender has no write role` or `learnings mutation` refused | [Write-permission refusals](#write-permission-refusals) |
| `/grug accept-removal` is refused or gets no reply | [`/grug accept-removal` refusals](#grug-accept-removal-refusals) |
| `/grug docstrings` or `/grug tests` refuses a fork, skips targets, or fails to commit | [`/grug docstrings` and `/grug tests` failures](#grug-docstrings-and-grug-tests-failures) |
| `Grug - Elder` ends `failure` (or `neutral`) with `diff_too_large` / HTTP 406 | [`diff_too_large` (HTTP 406)](#diff_too_large-http-406) |
| `Grug - Chief` fails on PR body sections, `Size: XL`, orphan tickets, operator steps, or ticket evidence | [Chief Hunt Plan merge blocks](#chief-hunt-plan-merge-blocks) |
| `Grug - Elder` ends with `Elder superseded - new head`, `Elder review timed out`, or a closed-PR `-1` skip | [Superseded, timed-out, and closed-PR outcomes](#superseded-timed-out-and-closed-pr-outcomes) |
| `Grug - Elder` runs in advisory `Review lane: fast` instead of blocking `full` | [Fast-lane advisory routing](#fast-lane-advisory-routing) |
| `Grug - Elder` concludes `neutral` with `Elder advisory: review backends down` in BLOCK mode | [Sustained outage advisory relaxation](#sustained-outage-advisory-relaxation) |
| Dashboard API returns `401 not authenticated`, `403 account not allowlisted`, or `403 admin role required` | [Session authentication errors](#session-authentication-errors) |
| GitHub OAuth sign-in or callback returns `400`, `429`, `502`, or `503` | [OAuth login and callback errors](#oauth-login-and-callback-errors) |
| Dashboard installation, rerun queue, or ruleset enforcement returns `403`, `502`, `503`, or `permission_denied` | [Installation and ruleset errors](#installation-and-ruleset-errors) |
| `/grug fix` refuses a fork, moved head, missing session, or skips suggestions | [`/grug fix` refusals and skipped suggestions](#grug-fix-refusals-and-skipped-suggestions) |
| `/grug ask` stays on the thinking placeholder or says `The thinking-rock is tired` | [`/grug ask` placeholder and tired-rock fallback](#grug-ask-placeholder-and-tired-rock-fallback) |
| Teller walkthrough has no AI summary or per-file blurbs on a private repository | [Summary-free Teller walkthroughs on private repositories](#summary-free-teller-walkthroughs-on-private-repositories) |
| Replying to a finding on a private repository gets a `confused` reaction | [`confused` reaction on private-repo finding replies](#confused-reaction-on-private-repo-finding-replies) |
| Grug replies `Grug's GitHub budget is spent` | [Rate-limit deferrals (<10% budget)](#rate-limit-deferrals-10-budget) |
| `/grug improve` only adds an `eyes` reaction while `/grug resume` or `/grug review` posts a queued reply | [Queued command reactions vs. replies](#queued-command-reactions-vs-replies) |
| A queued command hits the 109-minute hold cap, or Elder pauses after 5 pushes in 10 minutes | [109-minute hold cap and Elder auto-pause](#109-minute-hold-cap-and-elder-auto-pause) |

---

## Silent skips

### Non-allowlisted installation no-op

- **Symptom:** Opening or updating a pull request produces no `Grug - *` check
  runs, and posting `/grug` comments or adding `grug:improve` / `grug:recheck`
  labels receives no reaction and no reply.
- **Cause:** On an allowlist-gated deployment (including the hosted instance),
  installations that have not been allowlisted by an admin are silently skipped
  (`no_op` with reason `installer not allowlisted`). Grug makes no GitHub API
  calls, posts no check runs, and writes no comments for non-allowlisted
  installations.
- **Resolution:**
  - On the hosted instance, open an issue on this repository to request
    allowlist access for your installation.
  - On a self-hosted instance, seed or allowlist the installation in Postgres
    (see [`docs/SELF_HOST.md`](SELF_HOST.md)).

### Non-PR comments, unrecognized commands, or `.grug.yaml` skips

- **Symptom:** A comment containing `/grug` produces no reply, or Elder/Teller
  skip a PR automatically.
- **Cause:**
  - Slash commands only run on pull requests (comments on plain issues are
    ignored) and must start at the beginning of a line.
  - Repositories with a `.grug.yaml` `skip_prs` rule skip Elder and Teller for
    matching `authors`, `labels`, or `title_patterns`.
- **Resolution:** Post the `/grug <command>` on its own line on a pull request
  comment, and check `.grug.yaml` on the PR's base branch if reviews are
  skipped.

### Label-trigger refusal suppression (`grug:improve`, `grug:recheck`)

- **Symptom:** Adding the `grug:improve` or `grug:recheck` label to a pull request removes the label without starting a check run and without posting a refusal comment.
- **Cause:** Grug routes `grug:improve` and `grug:recheck` label events through the same persona-toggle and write-permission gates as `/grug improve` and `/grug recheck`, then removes the label. Because label triggers have no comment thread to answer, Grug intentionally suppresses refusal replies when the persona is disabled, when the sender lacks write permission, or when the permission lookup fails. (If GitHub refuses to remove the label, Grug skips the trigger with `command label could not be removed`.)
- **Resolution:** Post `/grug improve` or `/grug recheck` as a pull request comment instead to see the exact refusal reason, verify that the target persona (Elder or Chief) is enabled for the repository, and ensure the actor is the PR author, a write collaborator, or an allowed App bot in `GRUG_ALLOWED_APP_BOT_LOGINS`.

### Smasher global or NetworkPolicy disable silent skips

- **Symptom:** A Smasher run produces no check run and no comment reply, and any slash command comment waiting on it swaps its `eyes` reaction to `-1`.
- **Cause:** Before fetching the diff or running tests, Smasher checks two operator-level fail-closed preconditions: the global master kill switch (`disabled_global`) and operator affirmation that a policy-enforcing CNI enforces pod egress NetworkPolicies (`disabled_no_netpol_enforcement`). When either switch is off, Smasher returns silently without publishing a check run, and the consumer settles any queued command reaction to `-1`.
- **Resolution:** Expected behavior when Smasher is disabled on the deployment. On a self-hosted instance, an operator must enable Smasher globally and affirm NetworkPolicy enforcement before Smasher will run.

---

## Command refusals

### Disabled persona refusals

- **Symptom:** Grug replies:
  `Grug refused /grug <verb>: <Name> (<persona>) is turned off for this repo. Turn <Name> on in the repo settings, then comment /grug <verb> again.`
  (Bot accounts and PR label triggers receive no refusal reply.)
- **Cause:** Every slash command checks the repository toggle for the persona it
  drives:
  - **Chief** (`tpm`) gates `/grug recheck`.
  - **Elder** (`code_reviewer`) gates `/grug improve`, `/grug ask`,
    `/grug test-gaps`, `/grug resume`, `/grug review`, `/grug learnings`,
    `/grug accept-removal`, `/grug fix`, `/grug docstrings`, and `/grug tests`.
  - **Teller** (`walkthrough`) gates `/grug walkthrough`.
- **Resolution:** Enable the named persona for the repository in the Grug
  dashboard, then post `/grug <verb>` again.

### Write-permission refusals

- **Symptom:**
  - For `/grug improve`, `/grug resume`, or `/grug recheck`,
    Grug replies:
    `Grug refused /grug <verb>: the sender has no write role on this repo. Only the PR author, a write collaborator, or an allowed App bot can re-run <Chief|Elder> here. Comment /grug <verb> again.`
    or `Grug refused /grug <verb>: the permission lookup failed...`
  - For `/grug review`, Grug replies once per pull request:
    `/grug review needs a write role on this repo or an allowed App.`
    or, when the role could not be read, at most once in ten minutes:
    `Grug could not read your role on this repo. Comment /grug review again.`
  - For `/grug learnings delete <digest>` (any non-`list` mutation), Grug
    replies:
    `Grug refused /grug learnings mutation: write access to this repo is required.`
  - For other commands (`ask`, `test-gaps`, `walkthrough`, `fix`, `docstrings`,
    `tests`), unauthorized commenters are ignored (`no_op`).
- **Cause:**
  - Standard commands require the PR author or a collaborator with `write`,
    `maintain`, or `admin` permission.
  - Rerun commands (`improve`, `resume`, `recheck`) also allow a
    GitHub App bot (`Bot` account) whose login is listed in
    `GRUG_ALLOWED_APP_BOT_LOGINS`.
  - `/grug review` requires a collaborator with `write`, `maintain`, or `admin`
    permission, or such an App bot.
  - `/grug learnings delete` requires `write`, `maintain`, or `admin`
    permission on the repository; the PR-author short-circuit does not apply
    (so fork authors without write access are refused). `/grug learnings list`
    is open to any commenter.
  - A transient GitHub API error during the collaborator permission check causes
    `the permission lookup failed`.
- **Resolution:**
  - Ask the PR author or a collaborator with `write`, `maintain`, or `admin`
    access to run the command (or grant the collaborator write access).
  - For automation bots running `improve`, `resume`, `review`, or `recheck`,
    add the bot login to `GRUG_ALLOWED_APP_BOT_LOGINS` on your deployment.
  - If the reply says `the permission lookup failed`, wait briefly and post the
    command again.

### `/grug accept-removal` refusals

`/grug accept-removal <path> <head-sha>` clears a blocking
`removed-guarded-path` finding on a deletion PR, so it enforces stricter trust
and argument gates than rerun commands.

| Symptom | Cause | Resolution |
| --- | --- | --- |
| No reply at all to `/grug accept-removal` | Comment came from a `Bot`, `Organization`, `Mannequin`, a GitHub App, or an unconfirmed author (bots never answer bots to prevent loops). | Have a human repository admin or trusted operator post the command directly from their personal GitHub account. |
| `Only a repo admin or a trusted operator can accept a removal; this comment's author is <association> here.` | Commenter does not have `OWNER`, `MEMBER`, or `COLLABORATOR` repository association. | Ask a repo `OWNER`, `MEMBER`, or `COLLABORATOR` who is an admin or trusted operator to post the command. |
| `Only a repo admin, or a trusted operator on a PR they did not write, can accept a removal; your permission here is <perm>.` | Commenter is not a repo admin (`OWNER` association or `admin` permission), or is an SSM-listed trusted operator (`write`/`maintain`) who opened the PR or authored/committed a commit on the PR. | Ask a repo admin to accept the removal, or ask a different trusted operator who did not open or commit to the PR. |
| `Grug could not check this commenter's permission just now, so it recorded nothing.` | Transient GitHub permission lookup failure. | Post the command again in a new comment. |
| `Usage: /grug accept-removal <path> <head-sha>, naming one deleted file and the full 40-character SHA of the head you reviewed.` | Missing path or SHA, or a short SHA prefix instead of the full 40-character hex commit SHA. | Copy the exact `/grug accept-removal <path> <40-char-sha>` command printed in Elder's finding. |
| `The head is now <new>, not <old>, so Grug recorded nothing.` | A newer commit was pushed to the PR after the SHA named in the command. | Review the new head commit and post `/grug accept-removal <path> <current-40-char-sha>`. |
| `Grug could not read this PR's deletions to check that path, so it recorded nothing. Post the command again in a new comment.` | Transient failure reading the PR's flagged deleted guards (`flagged_unreadable`), so Grug could not verify the path. | Post the exact `/grug accept-removal <path> <40-char-sha>` command again in a new comment. |
| `<path> is not a deleted guard that Elder flags on <sha>, so Grug recorded nothing.` | Typo in the file path, or Elder does not flag that path as a deleted guard on the current head. | Check the flagged paths listed in the reply (or in Elder's finding) and re-run with the exact path. |
| `Grug could not record that acceptance, so the removal still blocks. Post the command again in a new comment.` | Transient store error while saving the acceptance (`record_failed`), so the removal still blocks. | Post the command again in a new comment once the transient error clears. |
| `Grug recorded <actor> accepting the removal of <path> on <sha>, but could not queue Elder.` | The acceptance was saved, but queueing the Elder re-review failed transiently. | Comment `/grug improve` to trigger the Elder re-review. |

When accepted, Grug reacts to the command comment with `eyes` and queues an
Elder re-review.

### `/grug docstrings` and `/grug tests` failures

Both `/grug docstrings` (`Grug docstring results:`) and `/grug tests` (`Grug test generation results:`) reply with `Changed files:` and `Skipped:` lists and commit at most once through the shared autofix commit path.

| Symptom | Cause | Resolution |
| --- | --- | --- |
| Skipped: `this PR comes from a fork, and Grug only commits to branches in this repo` | The PR head branch lives in a fork repository. `/grug tests` refuses early (`fork_pr`) and `/grug docstrings` refuses at commit time (`CommitRefused`) so Grug never writes to an unrelated branch in the base repo. | Generate or add the docstrings/tests on your fork branch and push manually, or open the PR from a branch in the base repository. |
| Skipped: `could not read PR diff: <error>` or `could not parse PR diff` | Fetching or parsing the PR diff failed (`diff_unavailable`), for example due to a transient GitHub API error, HTTP 406 diff limit, or malformed diff. | Wait briefly and re-run `/grug docstrings` or `/grug tests`, or shrink the PR diff if it exceeds GitHub's diff limit. |
| `Changed files: - (none)` with `Skipped:` entries saying `generation failed (<ExcType>)` | The model backend is not configured (`docstring model is not configured` / `test generation model is not configured`), returned an error, or produced output that could not be inserted or merged cleanly. | Retry once the model backend is healthy, or write the skipped docstrings or unit tests manually. |
| `Changed files: - (none)` with `Skipped:` entries naming a commit refusal, `commit failed (<ExcType>)`, or `commit could not be created` | Preparing the commit failed (`commit_failed`), for example because the PR head moved during generation, the branch is protected, or a GitHub API write error occurred. | Wait for pushes to settle, confirm Grug can push to the PR branch, and re-run `/grug docstrings` or `/grug tests`. |

### `/grug fix` refusals and skipped suggestions

| Symptom | Cause | Resolution |
| --- | --- | --- |
| `this PR comes from a fork, and Grug only commits to branches in this repo` | The PR head branch lives in a fork repository. Grug refuses to commit to fork PRs so it cannot accidentally update a branch of the same name in the base repo. | Apply the suggested changes manually on your fork branch and push, or open the PR from a branch in the same repository. |
| `the PR head moved since the command; comment /grug fix again` | A new commit landed on the PR branch while `/grug fix` was preparing its commit, so the suggestions were verified against an older head. | Wait for pushes to settle and comment `/grug fix` again. |
| `Grug found no review session for this PR, so there is nothing to fix.` | Elder has not recorded a review session for this PR yet. | Wait for Elder's review to complete (or run `/grug improve`), then run `/grug fix` if committable suggestions are posted. |
| `Grug found no unresolved committable suggestions on this PR.` | All existing findings are already resolved or have no committable `suggestion` block. | Address remaining prose findings manually and push a commit. |
| Skipped finding: `could not read the file at this head`, `suggestion no longer applies cleanly`, or `another suggestion targets the same line` | The file was moved/deleted, the surrounding lines changed since Elder reviewed, or two suggestions targeted the same file and line. | Apply the skipped fix manually on the current head and push. |

### `/grug ask` placeholder and tired-rock fallback

- **Symptom:** After commenting `/grug ask <question>` (or `/grug <question>`),
  Grug reacts with `eyes` and posts:
  `Grug thinking on this. This comment turns into the answer when Grug is done.`
  Later, the comment is either updated in place with the answer (`+1` reaction),
  or replaced with:
  `Grug not know. The thinking-rock is tired - try again.` (`-1` reaction).
- **Cause:**
  - Grug posts the placeholder immediately so you know your question was
    received, then fetches the diff (and review thread context, if asked inside
    a thread), calls the LLM, and patches that same placeholder comment in
    place.
  - **Private repositories (ADR-0030):** on private repositories, repositories
    with unknown visibility, and `engine:private` pull requests, `/grug ask`
    asks the self-hosted model only (see
    [ADR-0030](adr/0030-reviews-of-private-repositories-run-on-self-hosted-models-only.md)).
    While that model is busy or down there is no other one to ask, so Grug
    replaces the placeholder with the tired-rock message and a `-1` reaction.
  - Everywhere, if the diff fetch fails, the model backend errors or
    returns no answer, or patching the full answer fails (for example, an
    over-long response or transient GitHub 5xx), Grug patches the placeholder
    with the tired-rock message and swaps `eyes` for `-1` so the placeholder
    does not hang.
- **Resolution:**
  - On an installation without a self-hosted model (`GRUG_CAVE_GATEWAY_URL` is
    empty), private repositories get no answer and retrying will not succeed.
  - Otherwise, post `/grug ask <question>` again in a new comment
    once the transient issue clears, or narrow the question to a specific file
    or hunk. If the placeholder itself remains stuck without updating, the
    consumer pod could not edit the comment—check service health or re-ask in a
    new comment.

### Summary-free Teller walkthroughs on private repositories

- **Symptom:** `Grug - Teller` completes with `success` and lists the changed
  files and heuristic review effort, but omits the AI summary paragraph and
  per-file blurbs (recording `(LLM summary degraded to fallback)` in its
  verdict summary).
- **Cause:** Under
  [ADR-0030](adr/0030-reviews-of-private-repositories-run-on-self-hosted-models-only.md),
  only the self-hosted model summarizes private repositories, repositories with
  unknown visibility, and `engine:private` pull requests. When it gives no
  usable answer, or the installation has none, Teller falls back to the
  deterministic file-stats-only walkthrough instead of failing the check.
- **Resolution:** Use the changed-files table and heuristic effort estimate, or
  post `/grug walkthrough` again once the self-hosted model answers.

### `confused` reaction on private-repo finding replies

- **Symptom:** Replying to an Elder review finding on a private repository
  receives a `confused` reaction and no rule is added to `/grug learnings list`.
- **Cause:** Under
  [ADR-0030](adr/0030-reviews-of-private-repositories-run-on-self-hosted-models-only.md),
  only the self-hosted model classifies replies on private repositories,
  repositories with unknown visibility, and `engine:private` pull requests. When
  the installation has none, or the model stayed away until Grug stopped asking
  again, the reply is not classified, no learning is stored, and Grug reacts
  with `confused`.
- **Resolution:** Reply again once the self-hosted model answers. To inspect
  or remove previously stored markings, use `/grug learnings list` or
  `/grug learnings delete <digest>`.

---

## Merge blocks

### `diff_too_large` (HTTP 406)

- **Symptom:** The `Grug - Elder` check completes with title
  `Grug could not review this pass - diff over GitHub's size limit` and summary
  stating:
  `Degraded review (diff_too_large): not a verdict.` and
  `GitHub refused to serve this pull request's diff (HTTP 406): it is over the API's diff size limit.`
- **Cause:** GitHub's API refused to return the pull request diff with HTTP 406
  (`too_large`). Because Elder cannot review the code:
  - In **BLOCK** mode (`code_reviewer_blocking` enabled), `Grug - Elder`
    concludes **`failure`** (fails closed) so a required status check cannot
    pass without a real review.
  - In **WARN** mode (`code_reviewer_blocking` disabled), `Grug - Elder`
    concludes **`neutral`**.
- **Resolution:** Split the change into smaller pull requests whose diffs fit
  under GitHub's API diff limit (or remove large generated/lockfile churn from
  the PR), then push or open the smaller PRs so Elder can review them.

### Chief Hunt Plan merge blocks

`Grug - Chief` evaluates the pull request description against the Hunt Plan checklist before merge. Editing the PR body automatically re-runs Chief (or comment `/grug recheck`).

| Symptom | Cause | Resolution |
| --- | --- | --- |
| Template text or headings inside `<!-- ... -->` still fail Chief checks | Chief runs `strip_html_comments` before evaluating content sections, so placeholders and headings inside HTML comments count for nothing. | Replace the template comments with plain Markdown headings and real text outside `<!-- ... -->`. |
| `missing ## Why (or ## Summary) section` or `## Why has <n> words; need >=5` | The PR body has no `## Why` (or `## Summary`) section, or it contains fewer than **5** real content words (placeholder-only lines like `-` and `Size:` lines do not count). | Add a `## Why` (or `## Summary`) section with at least 5 words explaining the motivation. |
| `missing ## Acceptance criteria (or ## Test plan) section` or `## <section> has <n> non-empty bullets; need >=3` | Neither `## Acceptance criteria` nor `## Test plan` is present, or the matched section has fewer than **3** non-empty bullet items. | Add at least 3 concrete `- ` bullet items under `## Acceptance criteria` or `## Test plan`. |
| `no Size: XS/S/M/L/XL in body` or `Size XL -- split into multiple PRs before review` | The PR body omits a `Size:` line or declares `Size: XL`, which Chief always blocks. | Add `Size: XS`, `Size: S`, `Size: M`, or `Size: L`; if the change is `Size: XL`, split it into smaller PRs. |
| `missing ## Out of scope section` or `## Out of scope is empty - name what this does NOT touch` | The PR body omits `## Out of scope` or leaves it blank (only comments or bare `-` placeholders). | Add `## Out of scope` with at least one real word naming what the PR deliberately does not change. |
| `#<n> belong to no epic - add each as a sub-issue of an epic, or write Part of #<epic> in its body` | Chief's `linked-issue-epic` check found an orphan ticket referenced by the PR that is neither an epic nor linked under an epic. | Add the ticket as a sub-issue of an epic or add `Part of #<epic>` to the ticket's body, then run `/grug recheck`. |
| `<n> unticked box(es) in the body:` | Chief's `open-box` check found an unticked checkbox in the text, in any list or section; only an example in a code fence is none. It warns, and blocks merge where the repository's `tpm_open_box_blocking` is set or the deployment's `GRUG_OPEN_BOX_BLOCKING_OWNERS` names the owner. | Tick each box once it is proven, with its proof beside it. Write what only a later reading can prove as `- After the merge: <box>: <what is read, and what good looks like>`, and keep it as an unticked box on the ticket. |
| `## Operator steps before merge has <n> step(s) not ticked` or `unticked hold box:` | Chief's `operator-hold` check blocks merge while any `- [ ]` step remains unticked under `## Operator steps before merge` (or an explicit hold checkbox is unticked). | Have an operator complete each step and tick `- [x]` in the PR body, then re-run Chief. |
| `ticket box(es) without proof in ## Ticket evidence:` or `a closing keyword claims all of #<n>, but ## Ticket evidence leaves ...` | Chief's `ticket-evidence` check found unticked checklist boxes on a delivered `Refs #<n>` or closing-keyword ticket without matching quotes in `## Ticket evidence`. For `Refs #<n>`, each open box needs `- [x] <box>` with an `Evidence:` line, or in plain words `- After the merge: <box>: <what is read, and what good looks like>` or `- Deferred: <box>: <which slice>`; a closing keyword requires `- [x] <box>` with an `Evidence:` line for every open box. | Name every open box word for word under `## Ticket evidence` (grouped under `#<n>` when referencing multiple tickets), ticked with its `Evidence:` line or in an `After the merge:` or `Deferred:` line, or switch a partial closing keyword to `Refs #<n>`. |

---

## Elder check outcomes

### Superseded, timed-out, and closed-PR outcomes

| Symptom | Cause | Resolution |
| --- | --- | --- |
| `Grug - Elder` concludes `neutral` titled `Elder superseded - new head` (`A newer revision superseded this check. No approval was issued.`) | A newer commit was pushed to the PR while an earlier Elder check was still `in_progress`, so Grug closed the stale pending run. | No action needed on the old commit—wait for Elder's check run on the latest head SHA. |
| `Grug - Elder` titled `Elder review timed out` with `Degraded review (review_timeout): not a verdict.` (`The review worker exceeded its deadline and is restarting.`) | The review worker hit its execution deadline. Like other degraded reviews, it concludes `failure` in BLOCK mode and `neutral` in WARN mode. | Wait for the automatic retry to finish, or comment `/grug improve` if a new review does not start. |
| Queued `/grug` command swaps `eyes` to `-1` with no comment or check run on a closed or merged PR | The PR was closed or merged before the consumer processed the queued command, so Grug logged `rerun_skipped_pr_closed` and settled the reaction to `-1` instead of reviewing a closed PR. | Expected behavior for closed or merged PRs; reopen the PR and comment `/grug improve` if you still need a review. |

### Fast-lane advisory routing

- **Symptom:** The `Grug - Elder` summary begins with `Review lane: fast (...; no sensitive path). Elder is advisory on this lane: one shallow pass, and its findings post as comments to answer but do not fail this check. See ADR-0029.`
- **Cause:** When `GRUG_ELDER_FAST_LANE` is enabled on the deployment and `elder_fast_lane` is not set to `false` in `.grug.yaml` (it is on by default), Elder routes low-risk PRs with no sensitive paths to the advisory `fast` lane: docs-only (`docs_only`), tests-only (`tests_only`), or small diffs of at most **50 lines** across at most **5 files**. Touching any sensitive path (CI/workflows, deploy/infrastructure, dependency manifests, migrations, `.grug.yaml`, agent steering docs, or security/auth markers) or applying the `class:sensitive` label forces `Review lane: full`.
- **Resolution:** Expected behavior for low-risk changes—review and answer any posted findings as usual. To require a full blocking review on a specific PR, add the `class:sensitive` label and comment `/grug improve`; to disable fast-lane routing for a repository, set `elder_fast_lane: false` in `.grug.yaml` (or set `GRUG_ELDER_FAST_LANE=off` on self-hosted deployments).

### Sustained outage advisory relaxation

- **Symptom:** In BLOCK mode, `Grug - Elder` concludes `neutral` with title `Elder advisory: review backends down` and summary stating `Elder did NOT review this change.` and `not an "Elder clear"`.
- **Cause:** Under ADR-0027, when consecutive Elder backend outage results (`all_failed`, `parse_failed`, `subscription_limit_reached`, `low_confidence_review`, or `partial_review` with failed cohorts) continue for at least **20 minutes** (`GRUG_ELDER_OUTAGE_MINUTES`, default `20`; streak resets after a **60**-minute gap via `GRUG_ELDER_OUTAGE_GAP_MINUTES`, toggle via `GRUG_ELDER_OUTAGE_ADVISORY`), BLOCK-mode Elder relaxes to `neutral` so an extended backend outage does not freeze merges. Public and private repositories (ADR-0030) track separate outage streaks.
- **Resolution:** Blocking restores automatically as soon as one healthy review completes. Push a commit or comment `/grug improve` once the review backends recover to obtain a full verdict.

---

## Dashboard and API errors

### Session authentication errors

| HTTP status & detail | Cause | Resolution |
| --- | --- | --- |
| `401` `not authenticated` | The `grug_session` cookie is missing, expired, invalidated, or does not match a known user record. | Sign in again with GitHub from the Grug dashboard. |
| `403` `account not allowlisted` | You are signed in, but your account is neither allowlisted nor an `admin`. Read-only status routes (`/api/v1/me`, `GET /api/v1/installations`) still load so the dashboard can show the awaiting-allowlist state, while mutating and execution routes return `403`. | On the hosted instance, request allowlist access via an issue; on self-hosted deployments, allowlist the user in Postgres. |
| `403` `admin role required` | The requested endpoint requires `admin` role, and the signed-in user is not an admin. | Sign in with an admin account or ask a deployment administrator to perform the action. |

### OAuth login and callback errors

| HTTP status & detail | Cause | Resolution |
| --- | --- | --- |
| `429` `rate_limited` | Per-client-IP OAuth rate limit exceeded on `/auth/github/login` (`GRUG_OAUTH_LOGIN_PER_MINUTE`, default `20`/min) or `/auth/github/callback` (`GRUG_OAUTH_CALLBACK_PER_MINUTE`, default `10`/min). The response includes a `Retry-After` header. | Wait for the `Retry-After` interval to elapse before retrying sign-in. |
| `400` `invalid_state` | The `state` query parameter is empty, does not match the `grug_oauth_state` cookie, or exceeded its 10-minute TTL (`_STATE_TTL_SECONDS = 600`). | Start a fresh sign-in from the dashboard with cookies enabled, and do not reuse stale callback URLs. |
| `400` `oauth_token_exchange_failed` | GitHub's token endpoint responded without an `access_token` (for example, an expired or already-redeemed OAuth `code`). | Restart GitHub sign-in from the dashboard so a new authorization code is issued. |
| `502` `oauth_upstream_failed` | GitHub's OAuth token or `/user` endpoint returned an HTTP error, non-JSON body, or network/timeout failure. | Wait briefly for GitHub to recover and retry sign-in. |
| `502` `oauth_user_malformed` | GitHub's `/user` response omitted required `id` or `login` fields (for example, if the token was revoked mid-callback). | Retry sign-in; if the error persists, verify the GitHub App OAuth configuration. |
| `503` `session_signing_unavailable` | The dedicated session signing key (`GRUG_SESSION_SIGNING_SECRET_SSM`) could not be read from SSM (transient throttle, network, or permission error); Grug fails closed rather than falling back inconsistently across pods. | Wait briefly and retry sign-in; on self-hosted deployments, check SSM parameter access and IAM permissions. |

### Installation and ruleset errors

| HTTP status / state & detail | Cause | Resolution |
| --- | --- | --- |
| `403` `not your installation` | The signed-in user is neither the GitHub account that installed the App (`installed_by_user_id`) nor an `admin`. | Sign in with the installation owner's GitHub account, or ask a deployment admin to manage the installation. |
| `403` `installation not allowlisted` | The GitHub App installation has not been allowlisted for dashboard actions. | Request installation allowlist access (hosted) or allowlist the installation in Postgres (self-hosted). |
| `503` `allowlist check unavailable` | A transient database or store error occurred while verifying installation allowlist status (fails closed). | Retry shortly; on self-hosted deployments, check Postgres availability and logs. |
| `503` `re-run queue not available` | `POST /installations/{install_id}/rerun` or `rerun-all` found no rerun queue configured: `GRUG_RERUN_QUEUE_URL` is not set on the API service, so nothing was queued. | A retry does not help. On self-hosted deployments, set `GRUG_RERUN_QUEUE_URL` on the API service. |
| `enforcement_state: "permission_denied"` (`permission_denied`) | GitHub denied permission when detecting or applying a repository ruleset (stale cached repo indexes are invalidated automatically). | Grant the Grug GitHub App `Administration: Read and write` permission on the repository, then refresh enforcement status. |
| `502` `GitHub rejected the ruleset` (`GitHub rejected the ruleset (<status>): <detail>`) | GitHub rejected the ruleset create/update request (for example HTTP 422 validation error, duplicate ruleset name, or missing `administration:write` permission). | Read the included GitHub status and detail, resolve any conflicting ruleset or missing App permission in GitHub repository settings, and click Fix again. |
| `503` `GitHub unreachable while applying enforcement` (`GitHub unreachable while applying enforcement; please retry.`) | A transport error (DNS, timeout, or connection reset) prevented Grug from reaching GitHub while applying ruleset enforcement. | Wait briefly and click Fix again. |

---

## Queued, deferred, or paused reviews

### Rate-limit deferrals (<10% budget)

- **Symptom:** Running `/grug improve`, `/grug resume`, or `/grug review` gets
  the reply:
  `Grug's GitHub budget is spent. Elder will re-review this PR when the budget resets.`
  (If the queue send itself fails while deferring, Grug replies:
  `Grug could not queue the deferred review. Comment /grug improve again.`,
  or `/grug review` when that was the command.)
- **Cause:** Before spending billable GitHub API calls on an Elder rerun, Grug
  checks the installation's hourly GitHub core rate limit. When remaining
  requests drop below **10%** of the hourly limit (`_LOW_BUDGET_FRACTION = 0.10`),
  Grug defers the rerun job with `not_before` set to the rate-limit reset time
  rather than dropping the command or hitting HTTP 403 mid-review.
- **Resolution:**
  - If Grug replied that Elder will re-review when the budget resets, **no
    action is needed**—your command is kept and runs automatically after the
    hourly reset.
  - Only comment the command again if Grug explicitly replied that it could
    not queue the deferred review.

### Queued command reactions vs. replies

- **Symptom:** You comment `/grug improve` while an Elder review is already in
  flight on the same head commit and see an `eyes` reaction on your comment
  with no new reply comment; or you comment `/grug improve` while Elder is idle
  on an unchanged approved head and see an immediate `+1` reaction with no
  `eyes` reaction, no `grug:reviewing` label, and no queued review. By contrast,
  commenting `/grug resume` or `/grug review` while a review is in flight posts
  a reply comment saying
  `Elder is already reviewing <sha>. Grug queued this command: Elder will look again when that review ends.`
  (or `Grug queued this command. Elder will review this PR once any review already in flight ends.`).
- **Cause:** `/grug improve`, `/grug resume`, and `/grug review` use different
  acknowledgment surfaces by design, and idle `/grug improve` also has a
  pre-enqueue idempotency fast-path:
  - **Queued `/grug improve` (in-flight review or fresh re-review):**
    acknowledges comment commands with an **`eyes` reaction only** (and no
    reaction for the `grug:improve` label trigger, which has no comment). When
    the queued review finishes, the consumer swaps `eyes` for `+1` (verdict
    posted) or `-1` (degraded or not run).
  - **Idle `/grug improve` on an unchanged approved head (pre-enqueue
    fast-path):** when Elder is idle on an unchanged approved head with
    unchanged review-thread state and no open carried threads, Grug posts an
    immediate `+1` with no `eyes` reaction, no `grug:reviewing` label, and no
    queued review. Any active Elder review, new commit, edited title or
    description, changed `engine:private` label, changed `.grug.yaml` on the
    base, withdrawn approval, thread reply, thread resolution, new thread,
    thread count at or above `MAX_DIGEST_THREADS` (500), missing stored digest,
    or API read failure falls back to queueing a normal re-review.
  - **`/grug resume` and `/grug review`** post the queued reply comment so the
    commenter also sees whether Elder's auto-pause was lifted or remains active.
- **Resolution:** No action is needed while the `eyes` reaction is present—wait
  for the in-flight Elder review to finish. An immediate `+1` means the
  unchanged approved head already passed and needs no new review (use
  `/grug review` if you want to force a full re-review on an unchanged head).
  If a newer review on the same head already covers your command, Grug
  coalesces the duplicate run automatically. A `/grug review` is covered only by
  another `/grug review` that started after it was written and ended with a
  verdict.

### 109-minute hold cap and Elder auto-pause

#### 109-minute hold cap behind a stuck review

- **Symptom:** Grug replies:
  `Grug held a queued /grug command for 109 minutes behind an Elder review of <sha> that has not ended, so the command was not run. Next step: comment /grug improve again once the Elder check on this commit concludes, or push a new commit to start a fresh review.`
  (a held `/grug review` is told to comment `/grug review` again) and swaps the command reaction to `-1`.
- **Cause:** A command queued behind an in-flight Elder review polls every
  **60 seconds** (`_COMMAND_HOLD_POLL_SECONDS = 60`). If the in-flight check
  run exceeds the **109-minute** stuck-run cutoff (`ELDER_STUCK_MINUTES` in
  `services/webhook/review_timing.py`: up to 90 minutes in the queue plus the
  19 minutes a review can live), Grug closes the orphaned run as abandoned and
  runs the command; if the command itself hits the same hold cap
  (`_COMMAND_HOLD_MAX_SECONDS`), Grug stops waiting and posts the reply above.
- **Resolution:** Comment the command again once the Elder check on that
  commit concludes, or push a new commit to trigger a fresh review.

#### Elder auto-pause (5 pushes in 10 minutes)

- **Symptom:** Elder stops reviewing new pushes on a busy PR and posts:
  `Grug see 5 pushes in 10 minutes. Tribe still hunting, so Elder rest and not review each push.`
- **Cause:** To avoid wasting reviews during rapid iteration, Elder
  auto-pauses a PR after **5 pushes within 10 minutes** (configured by
  `GRUG_ELDER_AUTOPAUSE_PUSHES`, default `5`, and
  `GRUG_ELDER_AUTOPAUSE_WINDOW_MINUTES`, default `10`). Subsequent pushes are
  held (`auto_paused`) until you wake Elder.
- **Resolution:**
  - Comment **`/grug resume`** when ready: lifts auto-pause so Elder reviews
    everything that changed since its last look and resumes reviewing future
    pushes.
  - Comment **`/grug review`** for a single review of the whole PR diff while
    keeping auto-pause active for further pushes.
