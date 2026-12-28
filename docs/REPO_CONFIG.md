# Repo config: `.grug.yaml`

An optional `.grug.yaml` at the repository root tunes Elder reviews. It lives next to the code, so changes to it go through review like any other change.

## Where it is read from

Elder resolves the ref for `.grug.yaml` (and other steering files) via `steering_base_ref`, never from the PR head:

- On a pull request targeting the repository's **default branch**, Elder reads from the PR's **base** commit.
- On a pull request targeting any **non-default branch**, Elder reads from the **default branch head** instead, because a non-default base branch may be author-writable.
- If resolving the default branch head SHA fails, `steering_base_ref` falls back to the default branch name (which the contents API resolves itself). If the default branch itself cannot be determined, it returns an empty ref (`""`) so no author-writable steering files load.

A PR that edits `.grug.yaml` is reviewed under the existing file, so a PR cannot loosen its own review. The edited file takes effect once it is merged into the default branch.

A missing or empty file changes nothing.

## Keys

All keys are optional.

| Key | Type | Effect |
| --- | --- | --- |
| `ignore` | list of path globs | Matching files are never reviewed and never reach the model. The summary names them. |
| `corpus` | list of path globs | Matching files are a labeled defect corpus: they never reach the model as code, findings anchored on them are dropped, they count as reviewed, and the summary names them as corpus data. See below. |
| `path_instructions` | list of `{path, instructions}` | `instructions` is added to the review prompt only when the diff touches a file matching `path`. |
| `min_inline_severity` | `low`, `medium`, `high`, or `critical`, default `medium` | Findings below this level get no inline comment and need no answer. They appear in the check summary, and the one board comment lists them with their message under "Notes that need no answer", up to 1500 characters each and 20 notes, and says how many more the summary holds. Without this key a security finding posts inline at any level. `low` posts every finding inline. |
| `skip_prs` | `{authors, labels, title_patterns}`, each a list of strings | A matching pull request is not reviewed. See below. |
| `security_review_paths` | list of path globs | Replaces the default sensitive-path list of the code-only security pass. An empty list turns the pass off for this repo. See below. |
| `elder_blocking_cap` | integer, default `5` | Blocking model findings per PR that get an inline comment; `0` means no cap. The rest appear ranked on the board and still fail the check. See below. |
| `elder_drip_feed` | boolean, default `true` | On a second or later round, hold a new model finding below critical on an unchanged line. See below. |
| `elder_fast_lane` | boolean, default `true` | Lets a low-risk PR take Elder's fast review lane; `false` puts every PR in the full lane. See below. |
| `elder_mute_min_labeled` | integer, default `20` | Labeled ledger rows a finding class needs before it can be muted. |
| `elder_mute_below_precision` | number 0 to 1, default `0.2` | A class with at least `elder_mute_min_labeled` labeled rows and a lower fixed-rate is muted: no inline comment, only the board and check summary, marked "muted: fixed in N of M past findings". A high or critical finding still posts inline and blocks. `muted_classes` and `finding_is_muted` also exempt any class with security history in the ledger and all protected security or SAST findings at any severity, even below high. |
| `elder_mute_locked_classes` | list of class names | These classes keep their inline comments whatever their precision. |

### A labeled defect corpus

A repo that keeps examples of deliberately broken code (a benchmark corpus of planted defects) declares them with `corpus`:

```yaml
corpus:
  - "plants/**"
```

- Matching files are read as data, not live code: they never reach the model as review hunks, and every finding anchored on them is dropped, including correctness and security findings. That is the difference from the fixture-data rule, which drops only non-correctness findings. The drop runs twice: in the finding funnel (`filter_findings` in `finding_funnel.py`) and as a final pass at the end of `_assess_review` in `dispatch.py` (`_drop_corpus_findings`), because the deterministic analyzers merge findings after the funnel, on the unfiltered hunks.
- A declared corpus path counts as reviewed, so a pull request that changes only a declared corpus path can be approved. `_unreviewed_paths` in `dispatch.py` removes declared corpus paths from the #1781 unreviewed list, and `_corpus_only_evaluation` clears the `no_diff` degradation a corpus-only change would otherwise carry into the verdict, so the verdict can be an approval. A changed path that is excluded as data and is NOT declared here still withholds approval, as before.
- The check summary names the corpus paths it treated as corpus data.
- Like every key, `corpus` is read from the base ref, so a pull request cannot declare its own code a corpus to escape review; the declaration takes effect once it is merged. The code path is `_load_pr_repo_config` in `dispatch.py`, which resolves the ref through `steering_base_ref` (see "Where it is read from" above) and never reads the file from the pull request head.

### Skipping a whole pull request

`skip_prs` opts a pull request out of the Elder review and the Teller walkthrough, for example a dependency-bump app's pull requests or ones carrying a label that marks them as generated:

```yaml
skip_prs:
  authors: ["dependabot[bot]"]
  labels: ["generated"]
  title_patterns: ["chore(deps)*"]
```

- `authors` and `labels` match exactly, ignoring case.
- A title pattern matches the whole title, ignoring case. Only `*` (any text) and `?` (one character) are special, so `[deps] *` matches a literal `[deps]` prefix.
- A matching pull request gets a `success` Elder check whose summary reads `skipped by .grug.yaml skip_prs (<which rule>)`, and no review, no inline comment, no board comment and no walkthrough.
- Chief and Guard never read `skip_prs`: the definition-of-ready and secret checks run on every pull request.
- Like every key, it is read at `steering_base_ref` (the PR base commit on default-branch PRs, or the default branch head—falling back to the default branch name or an empty ref—on non-default-branch PRs), so a pull request that adds itself to `skip_prs` is still reviewed.

### Glob rules

- `*` matches within one path segment; `**` crosses segments; `?` matches one character.
- A pattern with no `/` (for example `*.lock`) matches the file name at any depth.
- Patterns match the full repo-relative path (`vendor/**`, `docs/*.md`).

### Limits

At most 20 `path_instructions` entries are used, each truncated to 2000 characters.

### Precedence

Elder also reads the repo's agent-guideline files (`CLAUDE.md`, `AGENTS.md`, `.cursorrules`, `.github/copilot-instructions.md`, `.windsurfrules`) and rules the team has taught it. When they conflict, the order, highest first, is:

1. `path_instructions`, for the files they name.
2. The agent-guideline files.
3. Taught rules (learnings).

Path instructions come first because they name specific files. `.grug.yaml` and the guideline files are all read at `steering_base_ref` (the PR base commit when targeting the default branch, or the default branch head—falling back to the default branch name or an empty ref—on non-default-branch PRs), so a PR cannot use its own `CLAUDE.md` to steer its own review; a change to one takes effect once it merges into the default branch. Both prompt blocks state this order to the model.

## Feature flag defaults

`GRUG_ELDER_FAST_LANE` defaults to **on** in code (`services/_shared/personas/code_reviewer/review_lane.py`): Elder's fast lane is enabled unless the env var is set to `0`, `false`, `off`, or `no`, which puts every review in the full lane.

The other three deployment switches (`GRUG_QUARANTINED_SECURITY_PASS`, `GRUG_SECOND_LINEAGE_REVIEW`, and `GRUG_COMMENT_BUDGET`) default to **off** in code. In the default Kubernetes manifests (`k8s/webhook-deployment.yaml` and `k8s/consumer-deployment.yaml`), only `GRUG_QUARANTINED_SECURITY_PASS` is enabled (`"1"`), while `GRUG_SECOND_LINEAGE_REVIEW` and `GRUG_COMMENT_BUDGET` remain unset.

## Code-only security pass

When `GRUG_QUARANTINED_SECURITY_PASS` is set on the deployment (default off in code; enabled in `k8s/webhook-deployment.yaml` and `k8s/consumer-deployment.yaml`), a pull request touching a sensitive path gets a second security review of those paths. That pass, its judge, and its refute gate read the diff and code context only: no title, body, linked issue, repo docs, or agent guideline files. Its findings merge with the normal review by file, line, and rule at the stricter severity, and it can never remove a finding. The default list is auth, crypto, payment, secret, and credential paths plus `.github/workflows/**`, `.github/actions/**`, `.gitlab-ci.yml`, and `.grug.yaml`.

This pass fails closed on approval: if the code-only security pass does not finish on a head touching sensitive paths (it fails, finishes only partially, or is skipped), Elder leaves the normal review standing, adds the unavailable note (`UNAVAILABLE_NOTE` / `QUARANTINE_UNAVAILABLE_NOTE`) to the check summary, and refuses to approve the head.

## Second-lineage review

When `GRUG_SECOND_LINEAGE_REVIEW` is set on the deployment (default off in code and unset in `k8s/webhook-deployment.yaml` and `k8s/consumer-deployment.yaml`), a pull request touching a path in the same sensitive list, or a migration path while the default list applies, gets a second review of those paths from a different model family, on the subscription lane, with code-only evidence. Findings merge into the one review, and a finding only this pass raised reads `[Second lineage]`. If no provably different family answered, its findings are dropped and the summary says `Single-lineage review`.

Set the same flag on `grug-poller` to report yield from the live review ledger. The `elder_second_lineage_weekly` log event covers the previous completed UTC week and the trailing four completed weeks. The poller also stores each report under `SECOND_LINEAGE_REPORT` in `grug_kv`, keyed by the Monday that started the reported week. Each report counts second-pass-only blocking findings and reports cost in model calls per incremental blocking finding. The ratio is unset when the count is zero. Findings recorded before timestamps were added are excluded from dated totals.

After four full weeks of collection, use the trailing totals to revisit the path list or the feature if incremental yield is near zero.

## Review lane

Elder puts each pull request in a review lane, decided from the whole base-to-head diff alone (ADR-0029). The PR's title, body and labels never make it fast; a `class:sensitive` label makes it full.

- **fast**: every changed file is documentation, or every changed file is a test, or the diff has at most 50 changed lines (added plus removed) across at most 5 files; and no changed path is sensitive.
- **full**: everything else. A path is sensitive when it is on the code-only security pass's list (or this file's `security_review_paths`), on the deep-review path markers, a migration, workflow or CI config, a deploy or infrastructure file, a dependency manifest or lock file, or `.grug.yaml` itself. One such path puts the whole PR in the full lane, and a rename counts both its old and new path.

On the fast lane Elder runs one shallow pass, with no deep pass and no call to the capped subscription lane, and its check is advisory: a review that read the code passes, and its findings post as review comments to answer. A fast-lane review that could not read the code is neutral and approves nothing. Chief, Guard and every other check are unchanged.

Every Elder summary names the lane and the rule that decided it. `GRUG_ELDER_FAST_LANE` controls the fast lane at the deployment level (default **on**; set to `0`, `false`, `off`, or `no` to force the full lane everywhere), and `elder_fast_lane: false` in `.grug.yaml` puts every PR in that repository in the full lane.

## Comment budget

The budget applies only when `GRUG_COMMENT_BUDGET` is set on the deployment (default off in code and unset in `k8s/webhook-deployment.yaml` and `k8s/consumer-deployment.yaml`). While `GRUG_COMMENT_BUDGET` is unset, `elder_blocking_cap` and `elder_drip_feed` still parse without errors in `.grug.yaml`, but have no runtime effect until an operator enables the flag. Deterministic scanner findings are never capped or dropped. A held finding has no inline comment, is listed on the board by severity and judge confidence, and still counts toward the check. A non-blocking finding the judge called not real, or graded below 0.7, is held too. When a blocking finding is held for the cap, the next push reviews that ground again.

## Example

```yaml
ignore:
  - vendor/**
  - "*.lock"
  - "**/generated/**"

path_instructions:
  - path: "k8s/**"
    instructions: Check every container sets resource requests and limits.
  - path: "migrations/**"
    instructions: Flag any migration that is not safe to run while the old code is live.

min_inline_severity: high
```

## Mistakes

A malformed file, an unknown key, or a bad value never stops the review. Elder ignores the bad part, applies the rest, and adds one advisory paragraph to the check summary that begins with `.grug.yaml problem`.

## Not covered

Dashboard settings stay in the dashboard. Per-path model or persona selection is not supported.
