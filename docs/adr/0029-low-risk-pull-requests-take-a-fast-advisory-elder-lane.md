# ADR-0029 - Low-risk pull requests take a fast, advisory Elder lane

## Status

Accepted (2026-12-13). Decided by the operator the same day. Spec #2221. The lane decision and the summary line ship in #2222; the fast pass and its advisory publication ship in #2224. Sits beside ADR-0027, which relaxes Elder during a backend outage; this ADR relaxes it by risk, with healthy backends.

## Context

On 2026-12-13 a code-improvement App opened about 140 pull requests in 20 minutes. Elder's queue on the two self-hosted Sparks backed up: a review prompt of about 38k tokens took p50 76 s and p95 155 s with 5 in flight. Reviews fell through to the free tier and then to the subscription lane, which reached its daily cap of 50 calls (`GRUG_SUBSCRIPTION_DAILY_CAP`). After that each review took about 90 minutes, and every blocking repo waited behind them.

Most of that burst was low risk: documentation, tests and small changes away from sensitive code. Elder gave each of them the same review, and the same blocking power, as a change to an authentication module.

## Decision

Elder puts every pull request in one of two lanes, decided from the diff alone.

- **Fast**: every changed file is documentation, or every changed file is a test, or the diff has at most 50 changed lines (added plus removed) across at most 5 files; and no changed path is sensitive.
- **Full**: everything else.

A path is sensitive when it is on the code-only security pass's list (or the repo's `security_review_paths`), on the second-lineage high-risk list (which adds migrations), on the deep-escalation path markers, or is workflow or CI configuration, a deploy or infrastructure file, a dependency manifest or lock file, a migration, or `.grug.yaml`. One sensitive path puts the whole pull request in the full lane, and a rename counts both its old and new path. Agent-guideline files (`AGENTS.md`, `CLAUDE.md` and the like) steer agents and are not counted as plain docs.

The decision reads only the changed paths, their line counts, the base-ref `.grug.yaml` and the labels. It never reads the title, body or any other text the author writes, so an author cannot declare their own change low risk. A `class:sensitive` label forces the full lane; no label makes a pull request fast. The decision is made on the whole base-to-head diff, never on a Living Hunt delta, so an earlier commit cannot move a sensitive change out of view, and a diff that cannot be read whole stays in the full lane.

The lane is on by default. `elder_fast_lane: false` in `.grug.yaml`, read from the base ref like every other key, puts every pull request in the full lane. `GRUG_ELDER_FAST_LANE=0` on the deployment does the same for every repository, as the rollback. Every Elder summary names the lane and the rule that decided it, and each review logs `elder_review_lane`.

On the fast lane (#2224), Elder runs one shallow pass: the Tier-1 review with no deep pass and no call to the capped subscription lane. The Elder check is advisory: a review that read the code passes, and its findings post as review comments that the merge gate's answer-every-thread rule still covers. A degraded fast-lane review stays neutral and approves nothing, because nothing was reviewed. Chief, Guard, the leak scan and every other check stay exactly as blocking as before.

## Reasoning

Fifty changed lines is about two screens: small enough for one shallow pass to read whole, and well under the 200 to 400 lines past which code review studies report defect detection falling off. The sensitive-path list errs wide, because a wrong `full` costs minutes and a wrong `fast` costs an unblocked defect.

Deciding from the diff alone is what keeps the lane honest. A label or a phrase in the body would let any author, human or agent, pick the cheap lane for a risky change.

## Consequences

- Low-risk pull requests stop competing with risky ones for Spark time and for the subscription lane's daily cap.
- A defect in a fast-lane change can merge with a finding answered rather than fixed. The finding is still posted and must be answered.
- A repository that wants full review everywhere turns the lane off in `.grug.yaml`.

## Reconsider when

- A defect that Elder flagged on a fast-lane pull request ships because the finding did not block.
- The share of fast-lane pull requests is so high that the full lane rarely runs, or so low that the lane saves nothing.
- A repository needs a different small-diff limit, which would move the limit into `RepoConfig`.
