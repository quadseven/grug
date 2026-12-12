"""A finding that says code reads backwards must quote the condition it says
is reversed, from the function it is anchored in (#2077).

Four posted findings on 2026-12-09 read a condition backwards. Each is built
here from a trimmed excerpt of the reviewed head file, with invented names, near
its real line numbers. Messages are the posted text, trimmed, with the dash
punctuation made ASCII and the names changed to match.

- grug#1961 (head 53c7574f): a high `inverted-logic` finding at a webhook
  handler said an actor without write permission still triggers a command. The
  code returns first, and a test proves it. The finding quotes no condition at
  all, only two names.
- A pull request in a private repository: a `stale-test-assertion` finding, a note after quote grounding,
  said a sibling test still asserts the old statement. The production code had
  never changed, so the claim pointed the wrong way. Its quoted assertion is not
  in the function it is anchored in.
- A pull request in a private repository: a medium `unsourced-test-oracle`
  finding read a failure condition (`if (... named < readBack) fail`) as an
  assertion of the opposite order. The condition it quotes is real, so only
  the adversarial verifier can trace it to its consequence.
- A pull request in a private repository: a medium reverse-check finding that
  held only under one branch of a condition it quotes verbatim. It is kept.
"""

from __future__ import annotations

from direction_claims import DIRECTION_GUIDANCE, is_direction_claim, is_direction_rule
from personas.code_reviewer.persona import Finding
from personas.code_reviewer.verify import check_direction_claims


def _at(line: int, text: str) -> str:
    """`text` placed so its first line is line `line` of the file."""
    return "\n" * (line - 1) + text


def _finding(path: str, line: int, message: str, rule: str,
             severity: str = "high", suggestion: str | None = None) -> Finding:
    return Finding(file=path, line=line, severity=severity, rule_name=rule,
                   message=message, suggestion=suggestion)


# --- grug#1961 ------------------------------------------------------------

HANDLER = "services/hooks/router.py"
HEAD_1961 = _at(679, '''\
def handle_command_label(payload, *, delivery_id):
    """Route two PR label triggers through the comment command gates."""
    label = payload.get("label") or {}
    verb = {"bot:improve": "improve", "bot:recheck": "recheck"}.get(label.get("name"))
    if verb is None:
        return {"status": "no_op"}
    synthetic = {
        "comment": {"id": 1, "body": f"/bot {verb}"},
        "sender": payload.get("sender") or {},
        "_label_trigger": True,
    }
    try:
        result = handle_issue_comment(synthetic)
    finally:
        removed = remove_command_label(payload, label.get("name"))
    if not removed:
        return {"status": "skip"}
    return {**result, "trigger": "label"}
''')
MESSAGE_1961 = (
    "Grug see the gate swing shut for the wrong actor. `handle_issue_comment` "
    "is entered for a label-triggered synthetic comment even when the actor "
    "lacks write permission; the write checks below were relaxed for "
    "`label_trigger` so the command proceeds anyway. Criterion 3 says a label "
    "from an actor without write permission only removes the label - but the "
    "code runs `handle_issue_comment` for all verb paths before the write "
    "refusal, so an unwritable actor still triggers the command. The write "
    "check must gate entry to `handle_issue_comment` for label triggers, not "
    "merely skip the refusal branch."
)
FINDING_1961 = _finding(HANDLER, 691, MESSAGE_1961, "inverted-logic")


def test_1961_direction_claim_quoting_no_condition_does_not_block():
    out, rows = check_direction_claims((FINDING_1961,), {HANDLER: HEAD_1961})
    assert len(out) == 1
    assert out[0].severity == "low"
    assert "[Unverified:" in out[0].message
    assert [r.action for r in rows] == ["downgraded"]
    assert rows[0].finding is FINDING_1961


# --- stale test assertion, private repository -------------------------------

INDEX_TEST = "tests/test_store_index.py"
HEAD_STALE = _at(85, '''\
class StoreIndexTest(unittest.TestCase):
    def test_the_index_matches_the_statement(self):
        src = function_source(server.fetch_latest)
        flat = re.sub(r'"\\s*"', "", src)
        self.assertIn(
            "SELECT target, MAX(id) AS id FROM command "
            "WHERE kind = 'job' GROUP BY target",
            flat,
        )
        index = re.search(r"\\(([^)]*)\\)$", run_ensure()[0]).group(1)
        self.assertEqual([c.strip() for c in index.split(",")], ["kind", "target", "id"])

    def test_the_index_is_ensured_at_start_up(self):
        src = function_source(bridge.Bridge.ensure_stores)
        self.assertRegex(src, r"ensure_event_store,\\s+ensure_command_store,")
        self.assertRegex(
            src,
            r"ensure_event_store,\\s+ensure_command_store,\\s+"
            r"ensure_agree_index,\\s+\\):",
        )
''')
MESSAGE_STALE = (
    "Grug see the tablet carved twice, and one carving left half-finished. The "
    "PR body says the newest-job query now groups by `kind, target`, and this "
    "diff's hunk updates only `test_the_index_is_ensured_at_start_up`. But the "
    "sibling test `test_the_index_matches_the_statement` "
    "(tests/test_store_index.py:86-93) still asserts the source contains "
    "`\"SELECT target, MAX(id) AS id FROM command WHERE kind = 'job' GROUP BY "
    "target\"` - the OLD ungrouped shape. Once server.py takes the grouped form, "
    "that `assertIn` goes false and the suite breaks on a test this PR touched "
    "but did not finish. Update the assertion to the grouped `GROUP BY kind, "
    "target` shape. [Unverified: none of the code this finding quotes is at "
    "line 102 of the reviewed head, so it is a note and does not block.]"
)
FINDING_STALE = _finding(INDEX_TEST, 102, MESSAGE_STALE, "stale-test-assertion",
                         severity="low")


def test_stale_assertion_claim_not_at_its_anchor_is_held_back():
    out, rows = check_direction_claims((FINDING_STALE,), {INDEX_TEST: HEAD_STALE})
    assert out == ()
    assert [r.action for r in rows] == ["held"]


# --- failure condition read as an assertion, private repository -------------

SOURCE_TEST = "tests/test_swap_source.cpp"
HEAD_ORACLE = _at(46, '''\
    // The displaced bag is set only after both read-backs, so it is named in
    // the result only when a swap happened.
    auto const readBack = block.find("back->GetPos() != src");
    auto const named = block.find("ev.haveDisplaced = true;");
    if (readBack != std::string::npos && named != std::string::npos && named < readBack)
    {
        std::cerr << "FAIL the displaced bag is named before it is read back\\n";
        ++failures;
    }
''')
MESSAGE_ORACLE = (
    "Grug see the `_source` test claim \"the displaced bag is set only after both "
    "read-backs,\" yet the check only verifies `named < readBack` - that "
    "`ev.haveDisplaced = true;` comes BEFORE `back->GetPos() != src` in the "
    "source text. That is the OPPOSITE order from the executor, so the test "
    "passes as written by a string-order accident, not because the code is right."
)
FINDING_ORACLE = _finding(SOURCE_TEST, 53, MESSAGE_ORACLE, "unsourced-test-oracle",
                          severity="medium")


def test_oracle_claim_quoting_a_real_condition_is_kept_for_the_verifier():
    out, rows = check_direction_claims((FINDING_ORACLE,), {SOURCE_TEST: HEAD_ORACLE})
    assert out == (FINDING_ORACLE,)
    assert rows == ()
    # Grounded, so the adversarial verifier decides it.
    assert is_direction_claim(FINDING_ORACLE.rule_name, FINDING_ORACLE.message)


# --- reverse check under one branch, private repository ---------------------

PLANNER = "planner.py"
HEAD_REVERSE = _at(3473, '''\
def settled(member, tried):
    """The member with what its rows did put into its log."""
    log_now = dict(member.task_log)
    done = set(member.tasks_done)
    for a in sorted(tried or (), key=lambda a: (-a.age_minutes, a.row_id)):
        if a.name != member.name:
            continue
        found = re.match(r"^(take|turnin|abandon) task:(\\d+)", a.command)
        if not found:
            continue
        verb, qid = found.group(1), int(found.group(2))
        if verb == "take" and qid not in done:
            if a.live_status and qid not in member.task_log:
                log_now[qid] = a.live_status
            else:
                log_now.setdefault(qid, STATUS_INCOMPLETE)
        elif verb == "turnin":
            log_now.pop(qid, None)
            done.add(qid)
    if (log_now, done) == (member.task_log, member.tasks_done):
        return member
    return replace(member, task_log=log_now, tasks_done=frozenset(done))
''')
MESSAGE_REVERSE = (
    "Grug see the log read backwards. `settled` ask whether the log changed by "
    "comparing `(log_now, done)` to `(member.task_log, member.tasks_done)`. When "
    "a task is already in the saved log at STATUS_INCOMPLETE, the new branch "
    "`if a.live_status and qid not in member.task_log` leave it at "
    "STATUS_INCOMPLETE and the live status from the refused take is dropped."
)
FINDING_REVERSE = _finding(PLANNER, 3486, MESSAGE_REVERSE,
                           "stale-reverse-check-intermediary", severity="medium")


def test_reverse_check_quoting_its_branch_condition_is_kept():
    out, rows = check_direction_claims((FINDING_REVERSE,), {PLANNER: HEAD_REVERSE})
    assert out == (FINDING_REVERSE,)
    assert rows == ()


# --- the class, not the cases -------------------------------------------------

def test_a_grounded_high_inverted_logic_finding_still_blocks():
    head = _at(10, "def grant(user):\n    if not user.is_active:\n        open_door()\n")
    finding = _finding("app/gate.py", 11, "The guard `if not user.is_active` is "
                       "inverted: inactive users get the door.", "inverted-logic")
    out, rows = check_direction_claims((finding,), {"app/gate.py": head})
    assert out == (finding,)
    assert rows == ()


def test_a_condition_from_another_function_does_not_ground_the_claim():
    head = (
        "def other(x):\n    if x > limit:\n        return 1\n\n\n"
        "def grant(user):\n    open_door(user)\n    return 0\n"
    )
    finding = _finding("app/gate.py", 7, "Reads backwards: `x > limit` should "
                       "be `x < limit`.", "inverted-logic")
    out, rows = check_direction_claims((finding,), {"app/gate.py": head})
    assert out[0].severity == "low"
    assert [r.action for r in rows] == ["downgraded"]


def test_a_message_only_direction_claim_is_downgraded_never_held():
    head = _at(5, "def run(a):\n    return a\n")
    finding = _finding("app/run.py", 6, "This reads backwards; the caller wants "
                       "the reverse.", "missing-timeout", severity="medium")
    out, rows = check_direction_claims((finding,), {"app/run.py": head})
    assert out == (finding,)  # non-blocking and not a direction rule: untouched
    assert rows == ()


def test_findings_that_make_no_direction_claim_are_untouched():
    finding = _finding("app/run.py", 1, "Missing timeout on `httpx.get(url)`.",
                       "missing-timeout")
    out, rows = check_direction_claims((finding,), {"app/run.py": "httpx.get(url)\n"})
    assert out == (finding,)
    assert rows == ()


def test_a_file_the_review_did_not_load_is_no_evidence():
    out, rows = check_direction_claims((FINDING_1961,), {})
    assert out == (FINDING_1961,)
    assert rows == ()


def test_direction_rules_and_phrases_are_recognised():
    assert is_direction_rule("inverted-logic")
    assert is_direction_rule("stale-reverse-check-intermediary")
    assert is_direction_rule("stale-test-assertion")
    assert not is_direction_rule("missing-timeout")
    assert is_direction_claim("unsourced-test-oracle", "the OPPOSITE order")
    assert is_direction_claim("x", "the guard reads backwards")
    assert not is_direction_claim("missing-timeout", "a reverse proxy times out")


def test_the_verifier_is_told_to_trace_a_condition_to_its_consequence():
    from llm_client import _build_judge_messages
    from review_evidence import assemble_evidence
    from llm_client import Hunk

    evidence = assemble_evidence(
        [Hunk("app/gate.py", "+if x:\n+    return")],
        pr_context={"repo": "acme/widgets", "pr_number": 7, "head_sha": "abc"},
        file_contents={"app/gate.py": "if x:\n    return\n"},
    )
    finding = {"rule_name": "inverted-logic", "file": "app/gate.py", "line": 1,
               "severity": "high", "message": "backwards"}
    for refute in (True, False):
        system = _build_judge_messages([finding], evidence, refute=refute)[0]["content"]
        assert DIRECTION_GUIDANCE in system
    other = dict(finding, rule_name="missing-timeout", message="no timeout")
    system = _build_judge_messages([other], evidence, refute=True)[0]["content"]
    assert DIRECTION_GUIDANCE not in system


def test_a_medium_direction_claim_meets_the_verifier(monkeypatch):
    from personas.code_reviewer import dispatch as cr_dispatch
    from personas.code_reviewer import judge
    from llm_client import FindingJudgement as FJ

    seen: list = []

    def refute(findings, evidence, installation_id):
        seen.extend(findings)
        return judge.RefuteOutcome(
            verdicts=tuple(FJ(i, False, "the if returns first", 0.95)
                           for i in range(len(findings))),
            unavailable=frozenset(),
        )

    monkeypatch.setenv("GRUG_FALSIFICATION_VERIFIER", "0")
    monkeypatch.setattr(cr_dispatch, "refute_with_outcome", refute)
    monkeypatch.setattr(cr_dispatch, "_record_verification_kills", lambda *a, **k: None)
    plain = _finding("app/run.py", 1, "Missing timeout.", "missing-timeout",
                     severity="medium")
    out = cr_dispatch._apply_refute_gate(
        (FINDING_ORACLE, plain), None, 11, owner="acme", repo_name="widgets",
        pull_number=7, arm="tier1",
    )
    assert seen == [FINDING_ORACLE]
    assert out == (plain,)
