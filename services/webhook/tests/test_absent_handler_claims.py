"""A finding on error handling blocks only when its file does not refute it.

The three wrong ones keep the wording posted on private pull requests on
2026-12-28; the files are made up (#1143).
"""

from __future__ import annotations

import pytest
from personas.code_reviewer import carry_forward, dispatch
from personas.code_reviewer.absent_handlers import downgrade_absent_handlers
from personas.code_reviewer.persona import CodeReviewEvaluation, Finding

PATH = "tools/copy/vendor.py"
HEAD = '''import subprocess


class NotRead(Exception):
    pass


def git(*args):
    try:
        return subprocess.run(["git", *args], check=True, timeout=9)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NotRead(str(exc)) from exc


def run(home):
    try:
        pin = read_pin(home)
        git("fetch", pin)
    except (NotRead, OSError) as exc:
        print(f"NOT READ: {exc}")
        return 2
    return 0
'''
QUOTED = (
    "Grug see a net with no voice. `except CalledProcessError: return None` in `vendor.py` "
    "swallows the git failure without a whisper, so a bad remote looks like a clean no-remote "
    "state. Log the stderr and the command before returning None. So speaks Grug."
)
NO_TRY = '''def test_gate_refuses_an_open_box():
    assert gate("- [ ] open") == "refused"
'''
SILENCED = (
    "Grug see the open-box test file hold its breath and say nothing. The tests silence "
    "exceptions so a broken gate looks like success. Name the fault and let it raise."
)
REMOVE = "remove the try/except that swallows exceptions around the gate verdict call"
ASYNC = '''import asyncio


def _serve(name):
    request = make(
        name=name,
    )
    return _plain(asyncio.run(partner._build(request, "runner-1")))


def other():
    return _plain(partner._build(None, "x"))
'''
UNAWAITED = (
    "`partner._build` is an `async def` — the changed test calls it without `await`, so the "
    "coroutine never runs. Speak the word: wrap it in `await` inside `asyncio.run(...)`."
)
FIX = "    return _plain(asyncio.run(partner._build(request, 'runner-1')))"


def _finding(message: str = QUOTED, **fields) -> Finding:
    values = {
        "file": PATH, "line": 14, "severity": "high", "rule_name": "silent-exception-swallow",
        "message": message, "suggestion": None, "category": "stability",
    }
    return Finding(**{**values, **fields})


def _judge(finding: Finding, head: str) -> Finding:
    (out,), rows = downgrade_absent_handlers((finding,), {finding.file: head})
    assert bool(rows) == (out is not finding)
    return out


LIVE = [
    (_finding(), HEAD, "no handler"),
    (_finding(SILENCED, suggestion=REMOVE, line=1), NO_TRY, "no `try` to remove"),
    (_finding(UNAWAITED, suggestion=FIX, line=5, rule_name="missing-await"), ASYNC, "already stands"),
]


@pytest.mark.parametrize(("finding", "head", "why"), LIVE)
def test_the_live_findings_become_notes(finding, head, why) -> None:
    out = _judge(finding, head)
    assert out.severity == "low"
    assert out.message.startswith(finding.message)
    assert why in out.message[len(finding.message):]


@pytest.mark.parametrize("message", [
    "`except NotRead: return None` hides the cause.",  # one of the two caught errors
    "`except IOError: pass` hides the cause.",  # another name of OSError
    "`except ValueError: raise NotRead(str(exc)) from exc` hides it.",  # the body is there
    "`except (OSError, subprocess.TimeoutExpired) as exc:` hides the cause.",  # no body quoted
    "Name the fault: use `except CalledProcessError: raise` here.",  # advice
    "The caller's `except CalledProcessError: return None` hides it.",  # another place
    "`except CalledProcessError: return None` in `other.py` hides it.",  # another file
    "`except CalledProcessError: log and go on` hides it.",  # not code
    "The failure is swallowed.",  # nothing quoted
    "`except FileNotFoundError: return None` hides it.",  # OSError is its parent
    "`except Exception: return None` hides it.",  # every handler is a kind of it
    "`except: return None` hides it.",
    "`except SomeLibraryError: return None` hides it.",  # an unknown error
    "`except CalledProcessError: pass` and `except OSError: pass` hide it.",  # one is real
])
def test_a_claim_short_of_proof_still_blocks(message) -> None:
    finding = _finding(message)
    assert _judge(finding, HEAD) is finding


@pytest.mark.parametrize("head", [
    HEAD.replace("(NotRead, OSError)", "ERRORS"),  # may be any error
    HEAD + "def broken(:\n",
    HEAD.replace("class NotRead(Exception):\n    pass\n", "from errors import NotRead\n"),  # unknown kind
    HEAD.replace("NotRead(Exception)", "NotRead(subprocess.CalledProcessError)"),
    HEAD.replace("NotRead(Exception)", "NotRead(Base)"),
    HEAD + "NotRead = (subprocess.CalledProcessError, OSError)\n",
    HEAD + "from subprocess import CalledProcessError as OSError\n",
    HEAD + "from lib import OSError\n",
    HEAD + "from lib import CalledProcessError\n",
    HEAD + "from .subprocess import CalledProcessError\n",
    HEAD + "from lib import *\n",
    HEAD.replace("(NotRead, OSError)", "lib.OSError"),
    HEAD.replace("(NotRead, OSError)", "(lib.NotRead, OSError)"),
    HEAD + "def late():\n    try:\n        go()\n    finally:\n        return None\n",
    HEAD + "import contextlib\nwith contextlib.suppress(subprocess.CalledProcessError):\n    go()\n",
    HEAD.replace("(NotRead, OSError)", "Exception"),
    HEAD.replace("(NotRead, OSError)", "subprocess.SubprocessError"),
    HEAD.replace(" (NotRead, OSError) as exc", ""),  # a bare `except:`
])
def test_a_file_that_proves_nothing_keeps_the_finding(head) -> None:
    assert _judge(_finding(), head).severity == "high"


@pytest.mark.parametrize("head", [
    HEAD,
    "from contextlib import suppress\nwith suppress(OSError):\n    go()\n",
    "import contextlib\nwith contextlib.suppress(OSError):\n    go()\n",
    "def run():\n    try:\n        go()\n    finally:\n        return True\n",
    "class Quiet:\n    def __exit__(self, *exc):\n        return True\n",
    "def run():\n    return gather(go(), return_exceptions=True)\n",
])
def test_a_file_that_can_swallow_keeps_the_wish_to_remove_it(head) -> None:
    assert _judge(_finding(SILENCED, suggestion=REMOVE), head).severity == "high"


@pytest.mark.parametrize("suggestion", [
    None, "", "check the return code of `subprocess.run`", "log the error before the `except`",
])
def test_an_error_lost_without_a_handler_still_blocks(suggestion) -> None:
    assert _judge(_finding(SILENCED, suggestion=suggestion), NO_TRY).severity == "high"


@pytest.mark.parametrize(("line", "suggestion"), [
    (5, "return _plain(asyncio.run(partner._build(request, 'runner-2')))"),  # another value
    (11, FIX.strip()),  # the right line, but in another function
    (5, "wrap it in await"),
    (5, "request"),
    (1, FIX.strip()),  # no function around it
])
def test_a_missing_await_whose_fix_is_not_there_still_blocks(line, suggestion) -> None:
    finding = _finding(UNAWAITED, line=line, suggestion=suggestion, rule_name="missing-await")
    assert _judge(finding, ASYNC) is finding


@pytest.mark.parametrize("head", [
    "async def go(q):\n    await flush(q)\n    work()\n    flush(q)\n",
    "async def go(q):\n    if q:\n        await flush(q)\n    else:\n        self.flush(q)\n",
    "async def go(q):\n    await flush(q)\n    spawn(flush(q))\n    done()\n",
])
def test_one_awaited_call_does_not_excuse_another(head) -> None:
    finding = _finding(
        "`flush` is async and is called here without `await`.", line=4,
        suggestion="await flush(q)", rule_name="missing-await",
    )
    assert _judge(finding, head) is finding


def test_the_own_module_of_a_library_error_explains_it() -> None:
    head = HEAD + "from subprocess import CalledProcessError, TimeoutExpired\n"
    assert _judge(_finding(), head).severity == "low"


def test_asyncio_run_inside_an_async_function_still_blocks() -> None:
    finding = _finding(
        "`flush` is called without `await`.", line=2, suggestion="asyncio.run(flush(q))",
        rule_name="missing-await",
    )
    assert _judge(finding, "async def go(q):\n    asyncio.run(flush(q))\n") is finding
    assert _judge(finding, "def go(q):\n    asyncio.run(flush(q))\n") is not finding


def test_an_await_in_a_function_that_is_not_async_still_blocks() -> None:
    finding = _finding(
        "`await engine.dispose()` stands outside an async function.", line=2,
        suggestion="await engine.dispose()", rule_name="missing-await",
    )
    assert _judge(finding, "def close(engine):\n    await engine.dispose()\n") is finding
    assert _judge(finding, "async def close(engine):\n    await engine.dispose()\n") is not finding


def test_a_fix_for_another_call_than_the_one_named_still_blocks() -> None:
    finding = _finding(
        "`load` is called without `await`.", line=2, suggestion="await flush(q)",
        rule_name="missing-await",
    )
    head = "async def go(q):\n    load(q)\n    await flush(q)\n"
    assert _judge(finding, head) is finding


def test_other_rules_other_languages_and_unread_files_are_left_alone() -> None:
    other = _finding(rule_name="caller-not-updated")
    shell = _finding(file="tools/x.sh", message="`except CalledProcessError: return None` hides it.")
    assert _judge(other, HEAD) is other
    assert _judge(shell, HEAD) is shell
    assert downgrade_absent_handlers((_finding(),), {}) == ((_finding(),), ())
    note = _finding(severity="medium")
    assert _judge(note, HEAD) is note


def test_dispatch_wiring_turns_the_block_into_a_pass() -> None:
    evaluation = CodeReviewEvaluation(findings=(_finding(),), conclusion="failure")
    out = dispatch._apply_bound_name_downgrade(
        evaluation, {PATH: HEAD}, installation_id=1, owner="o", repo_name="r",
        pull_number=1, arm="tier1",
    )
    assert out.conclusion != "failure"
    assert [f.severity for f in out.findings] == ["low"]


def test_an_earlier_open_finding_stops_blocking_when_it_is_carried() -> None:
    carried = carry_forward.CarriedFinding(
        PATH, 14, "silent-exception-swallow", "high", "", message=QUOTED,
    )
    (out,) = carry_forward.reverify_carried((carried,), {PATH: HEAD}, {}, {})
    assert not out.blocking
    assert out.reverified == ("except CalledProcessError: return None",)
    held = {PATH: HEAD.replace("NotRead, OSError", "CalledProcessError")}
    assert carry_forward.reverify_carried((carried,), held, {}, {}) == (carried,)
