# k8s: the running service

Plain manifests with placeholders for the registry and the tag; `deploy.k8s.yml` fills them in, searches this whole folder for one it missed, and applies it. Spell no placeholder in a document here: that search reads documents too and stops every deploy (`scripts/tests/test_markdown_does_not_deploy.py`). The high availability bar in the root file binds here.

Last checked against the code: 2026-12-27.

## Test

- Which tests read a manifest: `grep -rl "k8s" services/webhook/tests scripts/tests`. Run those that name your file.
- `python3 infra/scripts/attest_ops_docs_sync.py`: `docs/RUNBOOK.md` and `docs/NETWORK-TOPOLOGY.md` must agree with the manifests, so a changed replica count, strategy or documented environment value changes the document in the same pull request.

## What a merge does

The deploy applies the folder and rolls the pods at once. Undo: `deploy.rollback.yml` re-applies the last good digests, not older manifests; revert the pull request for those.

## Traps

- A new workload, or a new environment value that holds an image, needs both rollback paths. `test_rollback_coverage.py` fails on a missing one.
- An environment value of the consumer is often pinned together with a constant in the code: the review deadline, the termination grace, the worker count. Search the variable's name in `services/` first.
- More Elder workers per pod was reverted once (#2238) and came back only after GitHub retries could be cancelled (#2282). Read both before you change `GRUG_RERUN_WORKERS`.
- Consumer and poller logs are not in the log search, and a rollout takes them with the old pods. Save `kubectl -n grug logs <pod>` for every consumer pod, including `Terminating` ones, before you trace a review.
