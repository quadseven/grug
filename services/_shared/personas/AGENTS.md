# services/_shared/personas: what each reviewer decides

`tpm/` is Chief, `code_reviewer/` is Elder, `sentinel/` is Haunt, `guard/` is Guard. `code_reviewer/dispatch.py` runs a review from diff to published verdict; the checks beside it each answer one question. The model calls are in `../llm_client.py`.

Last checked against the code: 2026-12-27.

## Test

- The tests are in `services/webhook/tests`; its `AGENTS.md` says how to run one file and what the test setup switches off.
- After any edit in `dispatch.py`, before the suite: `python3 infra/scripts/attest_code_reviewer_dispatch.py`. It takes seconds and pins the shape of `dispatch_code_review` and `_review_pass`, so moving code out of them fails CI while the targeted tests pass (#2347).
- All attesters: the loop in the root file. CI runs them on every change here.

## What a merge does

The change goes live with the next rollout and then judges every pull request in every installed repository. The deployed version reviews your own pull request, so the change never shows there.

## Traps

- `../code_review_prompt.py` is pinned by SHA in the `elder_eval` baseline. Any edit, even a comment, fails CI until `baseline.json` is recorded again in the same pull request by a run against live models.
- Chief's rules load without a cloud region or any installed package, because `scripts/chief_check.py` runs them on a bare Python. An import from Elder's modules pulls in the model client and breaks that (#2145, #2366). `test_dor_ticket_evidence.py` holds the check.
- Before you move or rename a private name, search all of `services/` and `scripts/` for it. Other checks import each other's private names, and the lane tests then fail while collecting (#2366).
- A diff hunk names its file `file_path`; an evidence hunk names it `path`. The wrong one raises AttributeError inside the security pass, which logs `unavailable` and goes on (#2167).
- A hold title of Chief can end in a notice about a skipped row. Test the hold text and the notice separately.
- Settle threads only after the model covered everything. The approval of the same head by a degraded second look, with no new blocking verdict and no omitted path, is a rule of its own; the formal verdict test covers both.
- A new comparison of threads uses the listing that is already fetched, keeps the resolver's fallback for a failed listing, and mocks the comparison token in the dispatch fixtures (#2297).
- A path under `tests/` can hold prose or a quoted assertion. Look at the added syntax in the head file before you exempt it as verification work (#2240).
- One finding on many lines is one thread. Code that matches a thread to a finding reads the listed lines, not only the thread's own line (#2308).
- A syntax tree takes about 70 times the size of its source. Parse through `../source_parse.py`, which refuses a file over 512 KiB and runs one giant parse at a time; report such a file as unknown, never as clean (#2318).
- A new rule needs a near miss that must stay silent next to the case it catches. The sanitizer rule matched function names and had to be corrected to judge what the function escapes (#2368).
