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
| Grug replies `Grug refused /grug <verb>: <Persona> is turned off` | [Disabled persona refusals](#disabled-persona-refusals) |
| Grug replies `Grug refused /grug <verb>: the sender has no write role` or `learnings mutation` refused | [Write-permission refusals](#write-permission-refusals) |
| `/grug accept-removal` is refused or gets no reply | [`/grug accept-removal` refusals](#grug-accept-removal-refusals) |
| `Grug - Elder` ends `failure` (or `neutral`) with `diff_too_large` / HTTP 406 | [`diff_too_large` (HTTP 406)](#diff_too_large-http-406) |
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
| `<path> is not a deleted guard that Elder flags on <sha>, so Grug recorded nothing.` | Typo in the file path, or Elder does not flag that path as a deleted guard on the current head. | Check the flagged paths listed in the reply (or in Elder's finding) and re-run with the exact path. |
| `Grug recorded <actor> accepting the removal of <path> on <sha>, but could not queue Elder.` | The acceptance was saved, but queueing the Elder re-review failed transiently. | Comment `/grug improve` to trigger the Elder re-review. |

When accepted, Grug reacts to the command comment with `eyes` and queues an
Elder re-review.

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
  - **Private repositories (ADR-0030):** `/grug ask` uses cloud-only interactive
    models and is disabled on private repositories, repositories with unknown
    visibility, and `engine:private` pull requests (see
    [ADR-0030](adr/0030-reviews-of-private-repositories-run-on-self-hosted-models-only.md)).
    On those pull requests, `/grug ask` deterministically replaces the
    placeholder with the tired-rock message and `-1` reaction without calling a
    model.
  - On public repositories, if the diff fetch fails, the model backend errors or
    returns no answer, or patching the full answer fails (for example, an
    over-long response or transient GitHub 5xx), Grug patches the placeholder
    with the tired-rock message and swaps `eyes` for `-1` so the placeholder
    does not hang.
- **Resolution:**
  - On private repositories (or `engine:private` pull requests), do not retry:
    `/grug ask` is unavailable under ADR-0030 and retrying will not succeed.
  - On public repositories, post `/grug ask <question>` again in a new comment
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
  Teller's cloud-only AI summarizer is disabled on private repositories,
  repositories with unknown visibility, and `engine:private` pull requests.
  Teller falls back to the deterministic file-stats-only walkthrough instead of
  failing the check.
- **Resolution:** Expected behavior on private repositories; no retry is needed.
  Use the changed-files table and heuristic effort estimate directly.

### `confused` reaction on private-repo finding replies

- **Symptom:** Replying to an Elder review finding on a private repository
  receives a `confused` reaction and no rule is added to `/grug learnings list`.
- **Cause:** Under
  [ADR-0030](adr/0030-reviews-of-private-repositories-run-on-self-hosted-models-only.md),
  the cloud-only reply-learning classifier is disabled on private repositories,
  repositories with unknown visibility, and `engine:private` pull requests. The
  reply is not classified, no learning is stored, and Grug reacts with
  `confused`.
- **Resolution:** Expected behavior on private repositories; re-replying will
  not store a learning while reply-based learning remains cloud-only. To inspect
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
