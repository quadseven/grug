# Grug slash commands and PR label triggers

Comment on a pull request with `/grug <command>` to drive Grug interactively.
Never use an `@` mention: the review bot is `grug-tribe[bot]`, and the `@`-sign
handle belongs to an unrelated account.

## Parsing rules

- **Line-start matching:** A command must start at the beginning of a line
  (optional leading whitespace is allowed), so it can appear on its own line
  inside a longer comment.
- **Case-insensitive:** Verbs match regardless of letter case (for example,
  `/GRUG Fix` or `/grug IMPROVE`).
- **First command wins:** If a comment contains more than one `/grug` command,
  only the first command runs.
- **Underscore aliases:** `/grug test_gaps` is an alias for `/grug test-gaps`,
  and `/grug accept_removal` is an alias for `/grug accept-removal`.
- **Free-form questions:** A line matching `/grug <question>` with no known verb
  parses as `/grug ask <question>` when it ends with `?` or begins with a
  question word (`why`, `what`, `how`, `is`, `are`, `does`, `can`, `could`,
  `should`, `would`, `when`, `where`, `who`, `which`, `explain`). A bare unknown
  word (such as `/grug frobnicate`) or declarative prose (such as
  `/grug reviewed it`) is ignored.

## Slash commands

| Command | Aliases | Required persona | Who can run | What it does |
| --- | --- | --- | --- | --- |
| `/grug recheck` | — | Chief | PR author, write+ collaborator, or allowed App bot | Re-runs Chief's Hunt Plan checks on the current PR head. |
| `/grug improve` | — | Elder | PR author, write+ collaborator, or allowed App bot | Queues an Elder re-review and re-posts its findings, adding the `grug:reviewing` label while running (or queueing behind an in-flight review) and flipping the eyes reaction to +1 (verdict posted) or -1 (degraded or not run). When Elder is idle on an unchanged approved head with an unchanged title and description, unchanged review-thread state and no open carried threads, Grug answers before queueing with an immediate +1 reaction and no eyes reaction, no `grug:reviewing` label, and no queued review. An edited title or description is reviewed again. |
| `/grug ask <question>` | `/grug <question>` | Elder | PR author or write+ collaborator | Answers a scoped question about the PR diff as a reply. Works in both PR conversation comments and inline review threads (both thread replies and new inline thread roots, with thread and diff-hunk context). Posts a placeholder reply and updates it in place; the eyes reaction flips to +1 (answered) or -1 (no answer). On private repositories (ADR-0030) a self-hosted model answers; without an answer it resolves to the tired-rock fallback with a -1 reaction. |
| `/grug test-gaps` | `/grug test_gaps` | Elder | PR author or write+ collaborator | Runs Smasher's test-gap analysis on demand. Checks the repository's **Elder** toggle before dispatching **Smasher**, and Smasher also enforces deployment-wide fail-closed gates (`get_smasher_enabled()` and `get_smasher_network_policy_enforced()`). The eyes reaction flips to +1 (verdict posted) or -1 (none posted, including when a Smasher deployment gate is off and no check run is created). |
| `/grug resume` | — | Elder | PR author, write+ collaborator, or allowed App bot | Lifts Elder's auto-pause (five pushes in ten minutes) and reviews changes since the last look. Posts an acknowledgment reply comment on receipt (not an eyes reaction) and settles the command comment with +1 (verdict posted) or -1 (none posted) when finished. |
| `/grug review` | — | Elder | Write+ collaborator or allowed App bot | Runs one Elder review of the whole PR diff now, on an unchanged approved head too, while keeping auto-pause active. `/grug improve` and `/grug resume` answer such a head as already reviewed. Two `/grug review` commands waiting on one head give one review. Posts an acknowledgment reply comment on receipt (not an eyes reaction) and settles the command comment with +1 (verdict posted) or -1 (none posted) when finished. |
| `/grug learnings list` / `/grug learnings delete <digest>` | — | Elder | `list`: any commenter; `delete`: write+ collaborator | Lists active remembered markings for the repository (hiding teacher logins below write access) or forgets one marking by digest. On private repositories (ADR-0030) a self-hosted model classifies replies to findings. An installation without one leaves them not classified: they store no learning and receive a `confused` reaction. |
| `/grug accept-removal <path> <sha>` | `/grug accept_removal` | Elder | Repo admin or SSM-listed trusted operator (human `User` only) | Accepts a flagged deletion of a guarded path (`removed-guarded-path`) on the exact 40-character head SHA and queues an Elder re-review. Reacts with eyes when accepted. |
| `/grug walkthrough` | — | Teller | PR author or write+ collaborator | Adds the `grug:walkthrough` opt-in label and queues a Teller walkthrough immediately on the current head (and on later pushes while the label remains). On private repositories (ADR-0030) a self-hosted model writes the summary; when it gives none, Teller publishes a degraded file-stats-only walkthrough with heuristic effort and no AI summary or per-file blurbs. |
| `/grug fix` | — | Elder | PR author or write+ collaborator | Applies all unresolved committable review suggestions as one bot commit on the PR branch. Refuses fork PRs. Adds an eyes reaction on receipt and settles it to +1 (completed or no-op) or -1 (skipped or failed). |
| `/grug docstrings` | — | Elder | PR author or write+ collaborator | Generates docstrings for changed public functions in `.py` files only as one bot commit on the PR branch. Refuses fork PRs. Adds an eyes reaction on receipt and settles it to +1 (completed or no-op) or -1 (skipped or failed). |
| `/grug tests` | — | Elder | PR author or write+ collaborator | Generates unit tests for uncovered changed Python paths as one bot commit on the PR branch. Refuses fork PRs. Adds an eyes reaction on receipt and settles it to +1 (completed or no-op) or -1 (skipped or failed). |

## Private-repository behavior (ADR-0030)

Per [ADR-0030](adr/0030-reviews-of-private-repositories-run-on-self-hosted-models-only.md),
private repositories, repositories with unknown visibility, and `engine:private`
pull requests run reviews and the interactive features on self-hosted models
only. There is no cloud model behind them, so when the self-hosted model gives
no answer:

- **`/grug ask`:** Grug replaces the thinking placeholder with the tired-rock
  fallback (`Grug not know. The thinking-rock is tired - try again.`) and swaps
  `eyes` for `-1`. Ask again later.
- **`/grug walkthrough` (Teller):** Publishes a degraded file-stats-only
  walkthrough with heuristic effort and no AI summary or per-file blurbs.
- **Reply-based learning (alongside `/grug learnings`):** Grug keeps the reply
  and asks the model again later. On an installation without a self-hosted
  model, replies are not classified, store no learning, and receive a
  `confused` reaction. `/grug learnings list` and
  `/grug learnings delete <digest>` read and manage stored markings either way.

## Persona toggles

Every slash command checks the repository toggle for its required persona before
running. If that persona is turned off for the repository, Grug refuses the
command and replies naming the disabled persona (no reply is posted to bot
accounts, label triggers, or inline review-thread `/grug ask` comments, which
silently `no_op` when Elder is disabled). Other personas' toggles do not affect
the command.

- **Chief** gates `/grug recheck`.
- **Elder** gates `/grug improve`, `/grug ask`, `/grug test-gaps`,
  `/grug resume`, `/grug review`, `/grug learnings`, `/grug accept-removal`,
  `/grug fix`, `/grug docstrings`, and `/grug tests`. Note that `/grug test-gaps`
  checks the repository's **Elder** toggle first before dispatching **Smasher**,
  and Smasher also enforces deployment-wide fail-closed gates
  (`get_smasher_enabled()` and `get_smasher_network_policy_enforced()`): when
  either gate is off, `/grug test-gaps` settles to `-1` without posting a check
  run.
- **Teller** gates `/grug walkthrough`. Teller is enabled on repositories by
  default, but only runs on pull requests that opt in via `/grug walkthrough`
  (which adds the `grug:walkthrough` label and queues Teller immediately) or
  manually applying the `grug:walkthrough` label (which takes effect on the next
  push or reopen, because `pull_request` `labeled` events only trigger
  `grug:improve` and `grug:recheck`).

## Authorization gates

Commands only run on pull requests belonging to allowlisted installations and
apply the following role checks:

- **Standard commands** (`ask`, `test-gaps`, `walkthrough`, `fix`, `docstrings`,
  `tests`): Require the PR author or a repository collaborator with `write`,
  `maintain`, or `admin` permission.
- **`/grug review`**: Requires a collaborator with `write`, `maintain`, or
  `admin` permission, or a GitHub App bot listed in
  `GRUG_ALLOWED_APP_BOT_LOGINS`, because it runs a whole review each time. Grug
  says so once per pull request.
- **Bot rerun commands** (`improve`, `resume`, `recheck`): Allow the
  PR author, a collaborator with `write`, `maintain`, or `admin` permission, or
  a GitHub App bot (`Bot` account) whose login is listed in
  `GRUG_ALLOWED_APP_BOT_LOGINS` (see [`docs/SELF_HOST.md`](SELF_HOST.md)). When
  refused on a comment command, Grug replies with the reason.
- **`/grug learnings`**:
  - `/grug learnings list` is open to any commenter. Commenters without `write`,
    `maintain`, or `admin` permission still receive the list, but teacher logins
    are hidden.
  - `/grug learnings delete <digest>` requires `write`, `maintain`, or `admin`
    permission on the repository. The PR author short-circuit does not apply, so
    fork authors without write access are refused with a reply.
- **`/grug accept-removal <path> <sha>`**:
  - The comment author must be a human `User` account (never a `Bot`,
    `Organization`, or `Mannequin`), must match the webhook delivery sender, and
    must not post the comment through a GitHub App.
  - The comment author must have `OWNER`, `MEMBER`, or `COLLABORATOR`
    association on the repository.
  - The commenter must be a repository admin (`OWNER` association or `admin`
    collaborator permission), or a trusted operator listed in SSM for the
    repository owner with `write` or `maintain` permission who did **not** open
    the PR and did **not** author or commit any commit on the PR.
  - The command must include the deleted file path and the full 40-character
    head SHA (short prefixes are refused). Acceptance applies only while that
    commit remains the PR head.
  - Human refusals are answered once on the PR; comments from bots, GitHub Apps,
    or unconfirmed authors receive no reply.

## Commands that commit to the PR branch

`/grug fix`, `/grug docstrings`, and `/grug tests` write a single bot commit to
the pull request branch:

- They use Grug's commit-scoped installation token (`contents: write`; see
  [`docs/app-permissions.md`](app-permissions.md)), which never carries
  `workflows` permission.
- They refuse pull requests from forks and post a reply explaining that Grug
  only commits to branches in the same repository.
- They claim the triggering comment before committing so webhook redeliveries
  never create duplicate commits.
- `/grug docstrings` and `/grug tests` target `.py` files only.
- On receipt, Grug adds an `eyes` reaction to the command comment and settles it
  to `+1` (completed or no-op) or `-1` (skipped or failed) once the job finishes.

## PR label triggers

Applying one of these labels to a pull request triggers the matching command
through the same persona-toggle and authorization gates as a comment command:

| Label | Equivalent command | Effect |
| --- | --- | --- |
| `grug:improve` | `/grug improve` | Queues an Elder re-review on the PR head, or skips queueing and `grug:reviewing` when Elder is idle on an unchanged approved head with an unchanged title and description, unchanged review-thread state and no open carried threads (still removing `grug:improve`, with no comment reactions). |
| `grug:recheck` | `/grug recheck` | Re-runs Chief's Hunt Plan checks on the PR head. |

Grug creates both trigger labels automatically on repositories and removes each
label after handling it. Because label triggers have no comment, Grug does not
add comment reactions for them.

Two other `grug:*` labels are used for PR state rather than one-shot triggers:

- `grug:walkthrough`: Persistent per-PR opt-in label for Teller (kept on the PR
  across pushes). `/grug walkthrough` adds the label and queues Teller
  immediately; manually applying `grug:walkthrough` does not trigger on the
  `labeled` event and takes effect on the next push or reopen.
- `grug:reviewing`: Temporary status label shown while Elder is re-reviewing and
  removed once the check concludes.
