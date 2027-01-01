# services/webhook: the review worker

One image, three programs: the webhook, the queue consumer that runs Elder and the slash commands, and the poller that recovers stuck checks. The tests here also cover `services/_shared`.

Last checked against the code: 2026-12-28.

## Test

- One file, from this folder: take the `uv run ... pytest` line that `make -n webhook-test` prints at the root and put `tests/test_<name>.py` in place of `tests/`. The whole suite takes minutes; CI runs it.
- Without `opengrep` the SAST rule tests skip, and without `GRUG_TEST_DATABASE_URL` the store tests skip. Read the skip count before you call a run green.
- The database name in `GRUG_TEST_DATABASE_URL` is the text after the last slash and must hold `test`, because the fixture truncates it. For a local socket set `PGHOST` instead of adding `?host=` to the URL (#2048).

## What a merge does

It builds or promotes both images and rolls every pod. A consumer that is told to stop takes nothing new and finishes its running reviews, up to `_SHUTDOWN_DRAIN_S`; what still runs then goes back to the queue. So old pods stay for minutes beside the new ones, and a verdict in that time can come from the old code (#2390).

## What the test setup changes behind your back

- `services/_shared/grug_shared_conftest.py` turns Elder's fast lane off. A small diff in a test therefore gets the full lane, while production gives it the fast one. A fast lane test sets `GRUG_ELDER_FAST_LANE` itself.
- The same file makes GraphQL file reads fail, so reads take the REST path that tests fake through `httpx.get`. A GraphQL test patches `_post_graphql` itself.
- `conftest.py` here gives every head an empty list of Guard runs and stops the label calls.

## Traps

- Two concurrent model arms and one shared `iter()` of answers: which arm gets the first answer is chance, so `test_deep_review_consults_both_arms_and_merges_findings` can fail by itself (#2347). Choose a fake's answer by the request, not by the order of calls.
- A fake for a compare request also catches the review's own ancestry request. Match the finding's commit in the URL and answer each compare path by itself (#2297).
- A test that pins how one short empty answer on a large diff is classified gets a clean review instead of `low confidence:`, because the window recheck asks again in pieces (#2164). Set `llm_client._MAX_EMPTY_RECHECK_WINDOWS` to 0 in that test.
- A time limit on a single request: one garbage collection of the whole suite's objects takes longer than 75 ms and fails an unrelated change (#2308). Keep the collector off while you time it.
- Elder runs as action `review` from the queue and as `rerun` from `/grug improve`. A gate on `run.action == "review"` misses every command run, which is how merged pull requests got reviewed (#2160).
- The review limits hang together: the job deadline, the grace and the exit budget in `review_timing.py`, the claim life `_REVIEW_CLAIM_LEASE_SECONDS`, the drain `_SHUTDOWN_DRAIN_S` in `consumer.py`, and the pod's termination grace. A claim shorter than the longest review lets a second worker start beside the first (#2317). Run `tests/test_rerun.py` and `tests/test_restart_resilience_manifests.py` after touching one.
- `review_timing.py` exists twice: the limits are here, the elapsed clock is in `personas/code_reviewer/`.
- A renamed repository answers its old name with 301. The reconciler looks the stored ID up again within the installation and never follows `Location` with credentials. Keep the retry to one repository, so that a stale name cannot stop check recovery for the others (#2248).
- A test that raises an exception through an import removed from the production module can raise `AttributeError` instead; a broad observer catch can make that test pass without reaching its intended failure path. Import the exception type in the test and assert the logged exception class.
- `opengrep` is pinned in `services/Dockerfile` and in `check.python.yml`. `test_supply_chain_pins.py` fails when the two differ.
