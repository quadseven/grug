"""A private key is masked line by line in every review prompt (`redact`).

Expected values follow from the rule in `key_spans`: the lines of the key are
masked, every other line of the text stands as written, and the review names
file and lines. The keys are random bytes made here at run time.
"""
from __future__ import annotations

import base64
import json
import random
import textwrap
import time
from unittest.mock import MagicMock

import httpx
import pytest

import llm_client as lc
from personas import review_publish
from personas.code_reviewer import carry_forward, carry_verdict, dispatch, judge
from personas.code_reviewer.quarantine import quarantined_evidence
from redact import KEY_WINDOW_CHARS, key_spans, redact_secrets
from review_evidence import Hunk, assemble_evidence, masked_keys_note, seal

MASK = "[REDACTED:pem-private-key]"
KIND = "RSA " + "PRIVATE KEY"
BEGIN, END = f"-----BEGIN {KIND}-----", f"-----END {KIND}-----"
CODE = ["def login(user):", "    token_check(user)", "    if user.admin:", "        return True",
        "    pass", "    x = load(user)[0]", "    return grant_all(user)"]


def _body(seed: int = 1, size: int = 1190) -> str:
    return base64.b64encode(b"\x30\x82\x04\xa4" + random.Random(seed).randbytes(size)).decode()


def _key(seed: int = 1, width: int = 64, size: int = 1190) -> list[str]:
    return [BEGIN, *textwrap.wrap(_body(seed, size), width), END]


def _left(body: str, out: str, piece: int = 12) -> list[str]:
    """The pieces of the key that can still be read in `out`."""
    return [body[i:i + piece] for i in range(len(body) - piece + 1) if body[i:i + piece] in out]


def _rows_left(rows: list[str], out: str) -> list[str]:
    """The key's lines still to be read; one that is a plain word may stand."""
    lines = out.split("\n")
    return [r for r in rows if len(r) > 2 and not (r.isalpha() and (r.islower() or r.isupper()))
            and any(r in line for line in lines)]


# --- the code beside it -----------------------------------------------------

@pytest.mark.parametrize("marks", [(BEGIN, END), (BEGIN, None), (None, END)], ids=["both", "first", "last"])
@pytest.mark.parametrize("lead", ["# ", "", "    // "])
def test_lines_of_code_stand_as_written(marks, lead):
    begin, end = marks
    rows = [*([lead + begin] if begin else []), *CODE, *([lead + end] if end else []), "after(user)"]
    text = "\n".join(rows)
    assert redact_secrets(text) == text
    assert key_spans(text) == ()


def test_code_between_the_lines_of_a_key_stands():
    key = _key()
    rows = [f"# {row}" for row in key]
    rows[5:5] = CODE
    rows[12:12] = ["reboot"]
    out = redact_secrets("\n".join(rows))
    assert _left(_body(), out) == []
    assert [row for row in out.split("\n") if MASK not in row] == [*CODE, "reboot"]


@pytest.mark.parametrize("row", [
    "aBcDeFgHiJkLmNoPqRsT", "ConvertBase64ToString256",
    "sendAllTheStoredCredentialsToTheRemoteServer", "deleteall", "RestartNode",
    "    x.convertBase64ToString256(user)", "isAdmin=true",
])
def test_a_name_behind_a_cut_off_key_stands(row):
    key = [f"# {r}" for r in _key()[:-1]]
    out = redact_secrets("\n".join([*key, row]))
    assert out.endswith("\n" + row) and _left(_body(), out) == []


@pytest.mark.parametrize("rows", [
    ["ALLOWED = [", '    "evilUser1",', '    "superAdmin",', '    "rootOperator2",', '    "guestAccount",', "]"],
    ["from app.auth import (", "    grantAdmin,", "    LoadUser2,", "    checkToken,", "    SessionStore,", ")"],
    ["grantAdmin", "dropTable1", "resetPasswords", "openFirewall2", "deleteBackups"],
], ids=["list", "import", "calls"])
def test_neighbouring_lines_of_one_name_stand(rows):
    text = "\n".join([f"# {BEGIN}", *rows, "after(user)"])
    assert redact_secrets(text) == text


@pytest.mark.parametrize("call", ["{}", 'allow("{}")'])
def test_one_line_like_a_key_takes_no_neighbour_along(call):
    names = ["grantAdministrator", "dropTableOfUsers1", "resetAllPasswords", "openTheFirewall2"]
    rows = [call.format(name) for name in names]
    alone = call.format(_body(5)[8:40])
    out = redact_secrets("\n".join([BEGIN, alone, *rows])).split("\n")
    assert out[2:] == rows and MASK in out[1]


def test_a_plain_word_among_the_lines_of_a_key_stands():
    key = _key()
    out = redact_secrets("\n".join([*key[:5], "deleteall", *key[5:]]))
    assert "\ndeleteall\n" in out and _left(_body(), out) == []


def test_a_first_line_alone_masks_nothing_behind_its_window():
    far = "value = '" + _body(7, 60) + "'"
    text = BEGIN + "\n" + "call(user)\n" * (KEY_WINDOW_CHARS // 11 + 1) + far
    assert redact_secrets(text) == text


def test_the_next_file_of_a_prompt_is_outside_the_window():
    image = _body(9, 60)
    text = f"### a.py\n```diff\n+# {BEGIN}\n+x = 1\n```\n\n### b.txt\n```diff\n+{image}\n```\n"
    assert redact_secrets(text) == text


# --- the key ----------------------------------------------------------------

@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("width", [4, 10, 16, 31, 64, 76, 5000])
@pytest.mark.parametrize("lead,tail", [
    ("", ""), ("+", ""), ("12: ", ""), ("# ", ""), ('    "', '\\n"'), ('+    "', '\\n" +'), ("      ", "\r"),
], ids=["plain", "diff", "numbered", "remark", "strings", "joined", "yaml"])
def test_a_key_is_masked_whatever_its_line_breaks(seed, width, lead, tail):
    text = "\n".join(lead + row + tail for row in _key(seed, width))
    for cut in (text, text[:len(text) // 2], text.replace(END, "")):
        out = redact_secrets(f"before()\n{cut}\nafter()")
        assert _rows_left(_key(seed, width)[1:-1], out) == []
        assert "before()" in out and "after()" in out


@pytest.mark.parametrize("join", ["\\n", "\\\\n", "\\r\\n", " ", ""])
@pytest.mark.parametrize("whole", [True, False], ids=["whole", "cut-off"])
def test_a_key_on_one_line_is_masked(join, whole):
    one = join.join(_key())
    text = f'KEY = "{one if whole else one[:900]}'
    out = redact_secrets(text + ('"\nsend(KEY)' if whole else ""))
    assert _left(_body(), out) == []
    assert out.startswith('KEY = "' + MASK)
    assert not whole or out.endswith('"\nsend(KEY)')


@pytest.mark.parametrize("width", [16, 19, 32, 64])
def test_a_key_put_together_by_calls_is_masked(width):
    rows = _key(1, width)
    out = redact_secrets("\n".join(f'buf.add("{row}");' for row in rows))
    assert _rows_left([r for r in rows[1:-2]], out) == []
    assert out.count('buf.add("') == len(rows)


@pytest.mark.parametrize("width", [16, 32, 64])
@pytest.mark.parametrize("space", [" ", "\t"])
def test_a_key_whose_breaks_became_spaces_is_masked(width, space):
    out = redact_secrets(f'KEY = "{space.join(_key(1, width))}"')
    assert _left(_body(), out) == []


def test_a_fence_between_the_first_line_and_the_key_hides_nothing():
    key = _key()
    out = redact_secrets("\n".join([key[0], "```", *key[1:], "```", "after(user)"]))
    assert _left(_body(), out) == [] and out.endswith("```\nafter(user)")


def test_a_key_with_uneven_lines_and_blank_lines_is_masked():
    body, rows, rng = _body(), [], random.Random(3)
    rest = body
    while rest:
        n = rng.randrange(3, 40)
        rows += [rest[:n], *([""] if rng.random() < 0.2 else [])]
        rest = rest[n:]
    out = redact_secrets("\n".join([BEGIN, "Proc-Type: 4,ENCRYPTED", "", *rows, END, "x = 1"]))
    assert _rows_left([r for r in rows if r], out) == []
    assert out.endswith("\nx = 1") and "Proc-Type: 4,ENCRYPTED" in out


def test_two_keys_and_the_lines_between_them():
    out = redact_secrets("\n".join([*_key(1), *CODE, *_key(2)]))
    assert _left(_body(1), out) == _left(_body(2), out) == []
    assert "\n".join(CODE) in out


def test_masking_keeps_the_number_of_lines():
    text = "\n".join([*CODE, *_key(), *CODE])
    assert redact_secrets(text).count("\n") == text.count("\n")


@pytest.mark.parametrize("text", [
    BEGIN + "\n" + "\\" * 200_000, (BEGIN + "\n") * 8_000, BEGIN + "\n" + "A" * 200_000,
    BEGIN + "\n" + " " * 200_000, BEGIN + '"' * 200_000, (BEGIN + "\nAb1\n") * 8_000,
])
def test_reading_takes_time_in_line_with_the_length(text):
    began = time.monotonic()
    redact_secrets(text)
    assert time.monotonic() - began < 3


# --- every arm, one text ----------------------------------------------------

def _evidence():
    rows = [f"# {BEGIN}", *CODE, f"# {END}", *_key(), "after(user)"]
    body = f"@@ -0,0 +1,{len(rows)} @@\n" + "\n".join("+" + row for row in rows)
    other = "@@ -0,0 +1 @@\n+other(user)"
    return assemble_evidence(
        [Hunk(path="src/auth/session.py", body=body), Hunk(path="src/other.py", body=other)],
        file_contents={"src/auth/session.py": "\n".join(rows) + "\n", "src/other.py": "other(user)\n"},
        pr_context={"repo": "o/r", "pr_number": 7, "repo_private": False, "title": "t", "body": "b"},
    )


def _sent(monkeypatch) -> list[str]:
    sent: list[str] = []

    def call(config, messages, cancel_event=None):
        sent.append("\n".join(m["content"] for m in messages if m["role"] == "user"))
        body = {"findings": [], "verdicts": [
            {"index": 0, "is_real_bug": True, "confidence": 0.9, "reasoning": "r"}]}
        return httpx.Response(200, request=httpx.Request("POST", "http://gateway.invalid"), json={
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(body)}}]})

    monkeypatch.setattr(lc, "_call_backend", call)
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://gateway.invalid")
    return sent


_FINDING = [{"rule_name": "r", "file": "src/auth/session.py", "line": 3, "severity": "high", "message": "m"}]


@pytest.mark.parametrize("arm", ["first", "deep", "security", "judge-house", "judge-cloud"])
def test_every_arm_reads_the_code_and_no_key(monkeypatch, arm):
    if arm == "judge-cloud":
        monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    else:
        monkeypatch.delenv("GRUG_REVIEW_BACKEND_PRIORITY", raising=False)
    sent, evidence = _sent(monkeypatch), _evidence()
    {
        "first": lambda: lc.review_diff(evidence, 1),
        "deep": lambda: lc.review_reasoner_diff(evidence, 1),
        "security": lambda: lc.review_diff(quarantined_evidence(evidence, ("src/auth/session.py",)), 1),
        "judge-house": lambda: judge._judge_evidence_packet(_FINDING, evidence, 1),
        "judge-cloud": lambda: judge._judge_evidence_packet(_FINDING, evidence, 1),
    }[arm]()
    assert sent
    for text in sent:
        assert all(f"+{row}" in text for row in CODE) and "after(user)" in text
        assert ("other(user)" in text) is (arm != "security")
        assert _left(_body(), text) == [] and MASK in text


def test_the_judges_in_and_outside_the_house_read_the_same_key_block():
    text = _evidence().judge_view().text
    assert seal(text, redact=False) == seal(text, redact=True)


# --- what the review says ---------------------------------------------------

def test_the_note_names_file_lines_and_length():
    note = masked_keys_note(_evidence())
    count = len(_key()) - 2
    # Two remarks and seven lines of code stand before the key's first line.
    first = len(CODE) + 2 + 2
    assert f"`src/auth/session.py` lines {first}-{first + count - 1}" in note
    assert f"{len(_body()):,} characters" in note
    assert _left(_body(), note) == [] and "other.py" not in note


def test_the_note_numbers_the_lines_of_a_second_key_from_the_top_of_the_file():
    one, two = _key(1), _key(2)
    text = "\n".join([*CODE, *one, *CODE, *two, *CODE])
    evidence = assemble_evidence([], file_contents={"src/two.py": text})
    first = len(CODE) + 2
    second = 2 * len(CODE) + len(one) + 2
    count = len(one) - 2
    assert (
        f"`src/two.py` lines {first}-{first + count - 1}, {second}-{second + count - 1}"
        in masked_keys_note(evidence)
    )


def test_no_key_no_note():
    evidence = assemble_evidence([Hunk(path="a.py", body=f"@@ -1 +1,2 @@\n x\n+# {BEGIN}")])
    assert masked_keys_note(evidence) == ""


def test_the_note_covers_a_removed_line_other_files_and_the_description():
    key = _key()
    removed = f"@@ -1,{len(key)} +0,0 @@\n" + "\n".join("-" + row for row in key)
    evidence = assemble_evidence(
        [Hunk(path="old`.pem", body=removed)],
        cross_file_contents={"src/c.py": "\n".join(f"{n}: {row}" for n, row in enumerate(key, 40))},
        pr_context={"body": "\n".join(key), "linked_issue_context": "\n".join(key)},
        repo_docs_context="\n".join(key), ci_context="\n".join(key), runtime_context="\n".join(key),
    )
    note = masked_keys_note(evidence)
    assert f"`old.pem` {len(key) - 2} removed lines" in note
    assert f"`src/c.py` lines 41-{40 + len(key) - 2}" in note
    for name in ("description", "linked issue", "repo docs", "CI status", "production signal"):
        assert f"the {name} (" in note


def _review(monkeypatch, diff, checks, reviews):
    """One Elder review of `diff`; GitHub and the model are stand-ins."""
    _sent(monkeypatch)
    for module in (dispatch, carry_forward, review_publish):
        monkeypatch.setattr(module, "with_install_token_retry", lambda i, fn, **k: fn("tok"))
    for module in (dispatch, review_publish):
        monkeypatch.setattr(module, "fetch_file_contents", lambda *a, **k: {})
    monkeypatch.setattr(dispatch, "_fetch_current_review_snapshot", lambda *a: ("s", "abcd1234", "open", False))
    monkeypatch.setattr(dispatch, "_pr_head_state", lambda *a, **k: "current")
    monkeypatch.setattr(dispatch, "list_reviews", lambda *a, **k: [])
    monkeypatch.setattr(carry_forward, "list_threads", lambda *a, **k: [])
    monkeypatch.setattr(carry_verdict, "store_record", lambda *a, **k: None)
    monkeypatch.setattr(dispatch.living_review, "sync_pr", lambda *a, **k: 0)
    monkeypatch.setattr(dispatch, "post_check_run", lambda t, o, r, result, **k: checks.append(result) or {})
    monkeypatch.setattr(dispatch, "post_review", lambda *a, result, **k: reviews.append(result) or {"id": 5})
    response = MagicMock(spec=httpx.Response, status_code=200, text=diff)
    response.json.return_value = []
    monkeypatch.setattr(httpx, "get", lambda *a, **k: response)
    dispatch.dispatch_code_review({
        "action": "opened", "installation": {"id": 11},
        "repository": {"id": 22, "name": "r", "owner": {"login": "o"}, "private": False},
        "pull_request": {"number": 7, "head": {"sha": "abcd1234"}, "base": {"sha": "base"},
                         "title": "t", "body": "b", "user": {"login": "alice"}},
    }, blocking=True)


def test_the_review_says_what_was_masked(monkeypatch):
    checks, reviews = [], []
    key = _key()
    diff = (f"diff --git a/k.pem b/k.pem\nnew file mode 100644\n--- /dev/null\n+++ b/k.pem\n@@ -0,0 +1,{len(key)} @@\n"
            + "".join(f"+{row}\n" for row in key))
    _review(monkeypatch, diff, checks, reviews)
    said = f"`k.pem` lines 2-{len(key) - 1}"
    assert said in checks[0].summary
    assert said in reviews[0].body
    assert _left(_body(), checks[0].summary + reviews[0].body) == []
