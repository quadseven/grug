# ADR-0030 - Reviews of private repositories run on self-hosted models only

## Status

Accepted (2026-12-24).

## Decision

Reviews of private repositories run on self-hosted models only.

- **One question.** `private_code.private_or_unknown` decides for every model call. Work is public only when the repository is known to be public and nobody marked it `engine:private`. A repository whose visibility is unknown counts as private. The mark can make public work private, never the other way round.
- **One bar.** Every model call leaves through `provider_wire`. There, private work passes only to an address on a short list, compared as a whole string: the inference gateway's `/private/v1/chat/completions`, which is served by self-hosted models or not at all, and the self-hosted deep arm. Any other address fails before anything is sent, and the log line carries neither content nor address. No redirect is followed.
- **No answer is no review.** When the self-hosted models give no usable answer, the review ends as "could not review": it approves nothing, and in BLOCK mode its check fails (ADR-0023). ADR-0027 is unchanged: when the review models have been failing for 20 minutes, the check turns neutral, for private repositories too. The merge gate still asks for a successful check and an approval on the head. Private work has a clock of its own: failed private reviews never soften the check of a public pull request, nor the other way round. While the self-hosted models are busy, the review waits as the gateway tells it and asks the same address again, within the review's own time.

## What a private repository does without

- The walkthrough's summary, `/grug ask` and learning from replies have no cloud model behind them. Since 2026-12-28 they ask the self-hosted judge model; before that they answered "not available". Without an answer the walkthrough shows file counts only, the question gets the tired-rock reply, and a reply to a finding is asked about again later.
- Guard does not look up known advisories for newly pinned Python packages, because package names are part of the change. Its check says that the dependency check did not run. A vulnerable version pinned in a private repository is therefore not reported by Grug. The advisory database offers its full data for download, per ecosystem too (<https://google.github.io/osv.dev/data/>), so a lookup against a local copy can be added later.
- The fallback queue does not take the diff.

## Consequences

- Tracing of model calls, the lookup of file names in the log service and the weekly dependency watch stay off for private work until a later change covers them.
- The deep arm's address must be a self-hosted machine; the short list takes it from the setting as it is.
- Private reviews depend on the self-hosted models alone. When those are down or full, private pull requests in BLOCK mode wait, until ADR-0027's advisory.
- A new caller that does not say whose code it sends is treated as private: it reaches self-hosted models or nothing. `test_private_code.py` follows each caller from its entrance to the wire, for a public, a private and an unknown repository.
