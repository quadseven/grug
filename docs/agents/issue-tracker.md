# Issue tracker: GitHub

Issues and PRDs for this repo live as GitHub issues at `quadseven/grug`. Use the `gh` CLI for all operations.

## Conventions

- **Title prefix:** `feat(grug): ` — the enforced default from `.github/ISSUE_TEMPLATE/work_item.md`. Older issues titled `[grug] ...` predate that template; new issues should use `feat(grug): `.
- **Body shape (from the work-item template, mirrors Grug's own DoR checker `Grug - Chief`):**
  - `## Why` — one paragraph, why this work exists.
  - `## Acceptance criteria` — >=3 checkbox bullets, each independently verifiable.
  - `## Size` — `**Size:** XS|S|M|L|XL` (`XS` <=30min, `S` <=2h, `M` <=1d, `L` <=3d; split `XL` into sub-issues first).
  - `## Dependencies` - `Blocked by #N`, `Refs #N` or `Part of #N` (plain text, not markdown-linked) so Grug's issue-link check passes. Never a closing keyword (see the PR bullet below). **Must carry an epic link** - see "Epic-link filing rule" below.
  - `## Out of scope` — adjacent work intentionally not covered.
  - The implementing PR mirrors this shape and links its ticket in plain text (not markdown-linked) for Chief's advisory `issue-link` check: `Refs #<n>`, `Refs owner/name#<n>` or `Part of #<n>`. Never a closing keyword (close, fix, resolve and their forms): it auto-closes the ticket on merge, before its acceptance boxes are ticked from evidence, and Chief's blocking `linked-issue-completeness` check fails a PR that closes a ticket with an open box the body does not quote `- [x]` with an `Evidence:` line. The PR also carries a `## Ticket evidence` section: under a `#N` line, each unticked box of the ticket named word for word, either `- [x] <box>` with an `Evidence:` line under it (a test name and its pass line, or a command and its output) or, for a box that only a later reading can prove, one plain bullet `- After the merge: <box>: <what is read, and what good looks like>`; `- Deferred: <box>: <which slice>` leaves it to another slice. A later box is never a checkbox in the PR and stays unticked on the ticket. Chief's blocking `ticket-evidence` check (shown as `box proof`) fails a `Refs` PR that leaves a box unnamed, and a PR with a closing keyword that leaves a box without an `Evidence:` line. On merge, the shared ticket evidence workflow ticks each quoted box that carries evidence, posts one comment with the PR link and merge sha, and closes the ticket when no box is left; a `Part of` PR only ticks. Nobody closes a ticket by hand.
- **What Elder counts as evidence for a ticked box:** the indented `Evidence:` line under the box, or text after " -- " on the box's own line, with a number (a unit may be attached, as in `160.2s` or `95%`), a link or command output. A race fix is proven by a replay token with the run that fails on the base and the same replay plus the fixed runs' pass count on the head; a token alone, or a pass line alone, is not evidence (#2151).
- **Labels (the ones triage applies by hand; this list drifts, so the live set is `gh label list --repo quadseven/grug --limit 200`):**
  - State-role (who can act next): `needs-triage` (not yet looked at), `ready-for-agent` (the body alone is enough for an agent to ship it: what, why, acceptance criteria, bounded scope, no open design question), `ready-for-human` (blocked on an operator action or product call - secrets, dashboard toggles, policy), `arch-review` (a design decision must be written into the body first; once it is, relabel `ready-for-agent`), `wontfix`. `needs-info` is not defined here.
  - Priority: `P1` (live user-visible harm, or unblocks other work), `P2` (correctness or precision gap with no live harm today), `P3` (cleanup, measurement, nice-to-have). Every triaged open issue carries exactly one state-role label and one priority.
  - Category/other: `arch-review`, `bug`, `dependencies`, `documentation`, `duplicate`, `enhancement`, `feature`, `gh-app-best-practice`, `good first issue`, `grug-pulse`, `help wanted`, `invalid`, `javascript`, `likely-resolved`, `nightly-bot`, `prd`, `preview`, `question`, `stale`, `stale-reopened`, `chore`, `epic`, `workflow`, `needs-brain`, `needs-operator`.
  - Applied by tools or the claim protocol, not by triage: `claim:<login>` (who is working the issue), `needs:<login>` (waiting on that person), `loom:*` (Loom factory state), `lane:*` (the Loom lane on it), `class:*` (Loom's ticket class), `wait:*` (why Loom is holding it).
  - Epic group labels: `epic-arch-hygiene` (umbrella #823, live). `epic-deploy-reliability` (umbrella #824) is CLOSED: the label stays on its issues for history, do not apply it to new work. The label is a filter; the sub-issue link is the membership.
  - Retired (history only, never apply): `archived-epic-security` (28/28), `archived-epic-grug-saas` (40/40), `archived-epic-resiliency` (5/5), `archived-epic-enforcement` (11/11). Renamed rather than deleted so the association survives on the closed issues that carry them.
  - Deleted: `orphan-ok` (2026-08-06) - see the filing rule below.

## Picking the next piece of work

Take work from the labels, not from a list that goes stale:

```bash
# Next dispatchable work, most important first
gh issue list --repo quadseven/grug --state open --label ready-for-agent --label P1
gh issue list --repo quadseven/grug --state open --label ready-for-agent --label P2
# What is waiting on the operator (do these to unblock agents)
gh issue list --repo quadseven/grug --state open --label ready-for-human
# What needs a written design decision before an agent can take it
gh issue list --repo quadseven/grug --state open --label arch-review --label P1
```

Before taking an issue, read its body for `Blocked by #N` and confirm the blocker is closed. Take one slice per epic at a time: siblings in an epic usually touch the same files, and a second parallel slice tends to merge into conflict. When an issue ships or a blocker clears, update its labels in the same PR or comment that changes its state, so the queries above stay true.

## Epic-link filing rule

**Every new issue is a sub-issue of an epic. There is no exception.**

Membership is a native GitHub **sub-issue** link, not a label and not a text reference. File the issue, then set its parent (Issues UI: "Add sub-issue" on the epic, or `POST /repos/quadseven/grug/issues/<epic>/sub_issues`).

Keep `Part of #N` in `## Dependencies` as well - it is what a reader sees in the body, and it is the tie-breaker when tooling has to infer. `Part of` beats `Refs`: `Refs` means "related", and treating it as parentage put three issues under two epics at once.

Why this exists: the backlog went from roughly 16 open issues on 2026-07-01 to 85 on 2026-07-31, while 34 of those 85 (40%) belonged to no epic. Intake ran at 159 issues per 30 days against 90 closed - the backlog grew regardless of throughput. Filing is frictionless and linking is not, so without a rule the orphan pool grows with the backlog and the epic list stops describing live work.

Live epics are issues with `epic` in the title; enumerate them rather than trusting this list:

```bash
gh issue list --repo quadseven/grug --state open --search "epic in:title" \
  --json number,title --jq '.[] | "#\(.number) \(.title)"'
```

The `orphan-ok` label is RETIRED (deleted 2026-08-06). It was the escape hatch in the first version of this rule; in practice it became the place work went to be forgotten. If something genuinely has no home, that is a signal the epic set is wrong - add an umbrella epic rather than an exception. Two were added this way: #823 (architecture hygiene) and #824 (deploy-pipeline reliability, since closed), both replacing bare `epic-*` labels that had no issue behind them.

Epic ROOTS have no parent, by definition: the epic issues themselves, and PRD umbrellas like #346. Everything else does.
- **Create an issue**: `gh issue create --repo quadseven/grug --title "feat(grug): ..." --body "..."`. Use a heredoc for multi-line bodies; follow the template's five-section shape above.
- **Read an issue**: `gh issue view <number> --repo quadseven/grug --comments`.
- **List issues**: `gh issue list --repo quadseven/grug --state open --json number,title,body,labels,comments`.
- **Comment on an issue**: `gh issue comment <number> --repo quadseven/grug --body "..."`
- **Apply / remove labels**: `gh issue edit <number> --repo quadseven/grug --add-label "..."` / `--remove-label "..."`
- **Close**: `gh issue close <number> --repo quadseven/grug --comment "..."`

Infer the repo from `git remote -v` when run inside a clone — `gh` does this automatically and the `--repo` flag above is only needed from outside one.

## Pull requests as a triage surface

**PRs as a request surface: no.** Set to `yes` if this repo should treat external PRs as feature requests; `/triage` reads this flag. Flip it here if that changes.

## When a skill says "publish to the issue tracker"

Create a GitHub issue: `gh issue create --repo quadseven/grug`.

## When a skill says "fetch the relevant ticket"

Run `gh issue view <number> --repo quadseven/grug --comments`.
