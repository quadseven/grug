"""Elder holds back or re-anchors a blocking finding whose cited code is not
at its anchor in the reviewed head (#2068).

Three posted findings on 2026-12-09, each built here from a trimmed excerpt of
the reviewed head file placed at its real line numbers. Messages are the
posted text, with the dash punctuation made ASCII.

- Module pull request 1811 (head 90b53f6): a high `inverted-logic` finding at
  src/mod_overseer.cpp:63621 quotes code that lives only in
  src/overseer_decisions.cpp:23117. It stayed high, because `m.outside` and the
  words `members` and `empty` sit near the anchor.
- Pull request 9342 in a private repo: a `fire-and-forget-task` finding at line 1 of
  a small poller quotes asyncio code the file does not hold. Its fixture is a
  stand-in of the same shape.
- Module pull request 1881 (head f0bcf72): a `null-deref` finding at
  src/mod_overseer.cpp:24015 quotes an added line that is at 24022.
"""

from __future__ import annotations

from personas.code_reviewer.diff_parser import DiffHunk
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding
from personas.code_reviewer.verify import downgrade_unanchored_quotes


def _at(line: int, text: str) -> str:
    """`text` placed so its first line is line `line` of the file."""
    return "\n" * (line - 1) + text


def _hunk(path: str, lines: range, removed: str = "") -> DiffHunk:
    body = "@@ -1,1 +1,1 @@\n" + "".join(f"-{row}\n" for row in removed.splitlines())
    return DiffHunk(file_path=path, new_start=lines.start, new_lines=frozenset(lines), body=body)


def _finding(path: str, line: int, message: str, suggestion: str | None,
             rule: str, severity: str = "high") -> Finding:
    return Finding(file=path, line=line, severity=severity, rule_name=rule,
                   message=message, suggestion=suggestion)


# --- module pull request 1811 -------------------------------------------

MOD_1811 = "src/mod_overseer.cpp"
DECISIONS_1811 = "src/overseer_decisions.cpp"
HEAD_1811 = _at(63612, """\
                    // instance map, then let the pure module decide whether the
                    // episode is over and what outcome and reason to record.
                    OverseerDecisions::ExitFinalizationReading reading;
                    for (std::string const& name : members)
                    {
                        OverseerDecisions::ExitFinalizedMember m;
                        m.name = name;
                        Player* member = ObjectAccessor::FindPlayerByName(name);
                        m.outside = member && member->IsInWorld() &&
                                    member->GetMapId() != episode->second.mapId;
                        reading.members.push_back(std::move(m));
                    }
                    reading.provedComplete = episode->second.run.provedComplete;
                    reading.stalled = !episode->second.run.stalledReason.empty();
""")
DECISIONS_HEAD_1811 = _at(23114, """\
ExitFinalizationEffect ExitFinalized(ExitFinalizationReading const& reading)
{
    ExitFinalizationEffect effect;
    bool allOutside = !reading.members.empty();
    for (ExitFinalizedMember const& m : reading.members)
        allOutside = allOutside && m.outside;
    effect.complete = allOutside;
""")
MESSAGE_1811 = (
    "Grug see the stone tablet of the empty roster written backward. In the "
    "Exiting phase the roster holds only members who have not yet left the "
    "instance; `!members.empty()` means someone is still inside, so the "
    "episode is not over. `allOutside = !reading.members.empty()` starts from "
    "true when a member remains inside, then each outside member must drag it "
    "back to false - the first outside member with an empty roster leaves "
    "complete=false, but with a roster the loop may end complete=true while a "
    "straggler still stands in the instance. The fix is to begin from true and "
    "keep it only while every member reports outside: `bool allOutside = "
    "reading.members.empty();` then AND each `m.outside`. So speaks Grug."
)
FINDING_1811 = _finding(
    MOD_1811, 63621, MESSAGE_1811, "bool allOutside = reading.members.empty();",
    "inverted-logic",
)


def test_1811_quote_from_another_file_is_held_back():
    out, rows = downgrade_unanchored_quotes(
        (FINDING_1811,),
        {MOD_1811: HEAD_1811, DECISIONS_1811: DECISIONS_HEAD_1811},
        hunks=(_hunk(MOD_1811, range(63608, 63647)),),
    )
    assert out == ()
    assert [r.action for r in rows] == ["held"]
    assert rows[0].finding is FINDING_1811


# --- private pull request 9342 ------------------------------------------

# The reviewed repo is private, so the head file is a stand-in of the same
# shape: a stdlib-only poller whose alert post is a plain blocking call.

POLLER = "ops/alert_guard/guard.py"
HEAD_9342 = '''#!/usr/bin/env python3
"""Alert when a watched resource stays stuck across two polls.

A stuck resource seen on two polls in a row posts once; it alerts again only
after it cleared. A failed post is retried on the next poll. Reads only.

Stdlib only; logs JSON lines.
"""

from __future__ import annotations

import json
import os
import time
import urllib.request


def post_alert(text: str) -> None:
    url = os.environ.get("ALERT_WEBHOOK_URL", "")
    req = urllib.request.Request(url, data=json.dumps({"content": text}).encode(), method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
        resp.read()


def main() -> int:
    guard = Guard(post=post_alert)
    while True:
        try:
            guard.step(scan())
        except OSError as exc:
            log("alert_guard_scan_failed", error=str(exc))
        time.sleep(POLL_SECONDS)
'''
MESSAGE_9342 = (
    "Grug see the main loop start a task and walk away. "
    "`asyncio.create_task(post_alert(...))` is never awaited nor tracked: the "
    "post may be killed mid-flight by a new poll, and a failing post's "
    "exception vanishes - the alert that said it retries next poll has no "
    "truth behind it. So speaks Grug."
)
FINDING_9342 = _finding(
    POLLER, 1, MESSAGE_9342, "await post_alert(...)", "fire-and-forget-task",
)


def test_9342_quote_absent_from_the_file_is_held_back():
    out, rows = downgrade_unanchored_quotes(
        (FINDING_9342,), {POLLER: HEAD_9342},
        hunks=(_hunk(POLLER, range(1, 40)),),
    )
    assert out == ()
    assert [r.action for r in rows] == ["held"]


# --- module pull request 1881 -------------------------------------------

HEAD_1881 = _at(24009, """\
                continue;
            }

            std::string given;
            uint32 itemGuid = 0;
            std::string refusals;
            for (std::string const& name : order)
            {
                Player* target = ObjectAccessor::FindPlayerByName(name);
                std::string why;
                if (MasterLootGive(group, creature, drop.slot, target, why))
                {
                    given = name;
                    itemGuid = static_cast<uint32>(std::strtoul(why.c_str(), nullptr, 10));
                    break;
                }
                if (why == "the drop is gone")
                    break;
                refusals += (refusals.empty() ? "" : "; ") + name + ": " + why;
            }

            ItemTemplate const* proto = sObjectMgr->GetItemTemplate(drop.itemId);
""")
REMOVED_1881 = """\
            uint32 const itemGuid =
                static_cast<uint32>(std::strtoul(hand.itemGuid.c_str(), nullptr, 10));
"""
MESSAGE_1881 = (
    "Grug see item guid pulled from the wrong vessel. `itemGuid = "
    "static_cast<uint32>(std::strtoul(why.c_str(), nullptr, 10))` reads the "
    "guid out of `why`, which the loop only ever fills with a refusal reason "
    "string (or leaves empty on the success that breaks the loop). The "
    "original code took the guid from `hand.itemGuid`, a field populated by "
    "`HandOverDrop` itself. On a successful give, `why` is not a number, so "
    "`strtoul` yields 0 and the recorded guid is wrong; on a refusal the loop "
    "appends `name: reason` to `refusals` but never sets `why` to a guid "
    "either. So speaks Grug."
)
FINDING_1881 = _finding(
    MOD_1811, 24015, MESSAGE_1881,
    "uint32 itemGuid = 0;\n// populate itemGuid from the successful "
    "MasterLootGive result or hand.itemGuid, not from `why`",
    "null-deref",
)
HUNK_1881 = _hunk(MOD_1811, range(24012, 24029), REMOVED_1881)


def test_1881_quote_a_few_lines_off_is_reanchored():
    out, rows = downgrade_unanchored_quotes(
        (FINDING_1881,), {MOD_1811: HEAD_1881}, hunks=(HUNK_1881,),
    )
    assert [r.action for r in rows] == ["reanchored"]
    assert out[0].line == 24022
    # A grounded quote keeps its severity and gets no unverified note.
    assert out[0].severity == "high" and "Unverified" not in out[0].message


def test_reanchor_needs_a_diff_line_else_the_note_stays():
    off_diff = _hunk(MOD_1811, range(24012, 24020))
    out, rows = downgrade_unanchored_quotes(
        (FINDING_1881,), {MOD_1811: HEAD_1881}, hunks=(off_diff,),
    )
    assert [r.action for r in rows] == ["downgraded"]
    assert out[0].line == 24015 and out[0].severity == "low"


def test_a_quote_the_diff_removed_is_not_held_back():
    removed = "    asyncio.create_task(post_alert(text))\n"
    out, rows = downgrade_unanchored_quotes(
        (FINDING_9342,), {POLLER: HEAD_9342},
        hunks=(_hunk(POLLER, range(1, 40), removed),),
    )
    assert len(out) == 1 and [r.action for r in rows] == ["downgraded"]


def test_a_quote_at_its_anchor_is_untouched():
    f = _finding(MOD_1811, 24022, MESSAGE_1881, None, "null-deref")
    out, rows = downgrade_unanchored_quotes((f,), {MOD_1811: HEAD_1881}, hunks=(HUNK_1881,))
    assert out == (f,) and rows == ()


def test_non_blocking_findings_are_never_downgraded_or_reanchored():
    # A medium quote a few lines off stays where it is, at its severity.
    f = _finding(MOD_1811, 24015, MESSAGE_1881, None, "null-deref", severity="medium")
    out, rows = downgrade_unanchored_quotes((f,), {MOD_1811: HEAD_1881}, hunks=(HUNK_1881,))
    assert out == (f,) and rows == ()


def test_a_non_blocking_quote_rooted_outside_the_file_is_held_back():
    # #2142: `asyncio` is a name the poller never uses.
    f = _finding(POLLER, 1, MESSAGE_9342, None, "fire-and-forget-task", severity="medium")
    out, rows = downgrade_unanchored_quotes((f,), {POLLER: HEAD_9342})
    assert out == () and [r.action for r in rows] == ["held"]


def test_dispatch_drops_a_held_finding_and_passes_the_review():
    from personas.code_reviewer import dispatch

    evaluation = CodeReviewEvaluation(findings=(FINDING_9342,), conclusion="failure")
    out = dispatch._apply_bound_name_downgrade(
        evaluation, {POLLER: HEAD_9342}, installation_id=1,
        owner="o", repo_name="r", pull_number=1, arm="tier1",
        hunks=(_hunk(POLLER, range(1, 40)),),
    )
    assert out.findings == () and out.conclusion != "failure"


def test_span_extraction_keeps_ordinary_spans_and_skips_prose_between_them():
    from personas.code_reviewer.verify import _quoted_code_spans

    # A short span such as `why` no longer pairs its closing backtick with
    # the next opening one, so the prose between is never read as code.
    assert _quoted_code_spans(MESSAGE_1881) == (
        "itemGuid = static_cast<uint32>(std::strtoul(why.c_str(), nullptr, 10))",
        "hand.itemGuid",
    )
    # Ordinary spans come back unchanged, and plain text yields nothing.
    message = "Grug see `self.cache.get(key)` and `x = y` beside `a|b` here."
    assert _quoted_code_spans(message) == ("self.cache.get(key)", "x = y")
    assert _quoted_code_spans("Grug see nothing quoted | here.") == ()
