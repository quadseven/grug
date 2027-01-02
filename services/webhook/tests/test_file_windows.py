"""Bounded file context around the changes (grug#2225).

A file of at most `WHOLE_FILE_MAX_LINES` still renders whole. A longer one
within the whole-file budget renders numbered windows of
`FILE_WINDOW_LINES` around every hunk of the path, merged where they
touch, each led by the signatures of the defs that enclose it from above.
A file over the budget keeps the per-hunk signature (#1227).
"""
from __future__ import annotations

import review_evidence as ev
from llm_client import Hunk
from review_evidence import assemble_evidence


def _module(n: int) -> str:
    return "\n".join(f"VALUE_{i} = {i}" for i in range(1, n + 1))


def _hunk(path: str, line: int) -> Hunk:
    return Hunk(path=path, body=f"@@ -{line},1 +{line},1 @@\n-old\n+VALUE_{line} = 0")


def _diff_text(evidence) -> str:
    return evidence.reviewer_view().text


def test_a_file_at_the_line_limit_renders_whole():
    src = _module(ev.WHOLE_FILE_MAX_LINES)
    evidence = assemble_evidence([_hunk("m.py", 100)], file_contents={"m.py": src})
    sections = evidence.reviewer_composition()

    assert "FULL FILE (" in _diff_text(evidence)
    assert "file_window" not in sections
    assert sections["whole_file"] > len(src)


def test_one_line_over_the_limit_renders_a_window_around_the_change():
    src = _module(ev.WHOLE_FILE_MAX_LINES + 1)
    evidence = assemble_evidence([_hunk("m.py", 100)], file_contents={"m.py": src})
    text = _diff_text(evidence)
    lo, hi = 100 - ev.FILE_WINDOW_LINES, 100 + ev.FILE_WINDOW_LINES

    assert "FULL FILE (" not in text
    assert f"FILE CONTEXT (current content, lines {lo}-{hi} of 201 " in text
    assert f"\n{lo}: VALUE_{lo} = {lo}\n" in text
    assert f"\n{hi}: VALUE_{hi} = {hi}\n" in text
    assert f"\n{lo - 1}: " not in text
    assert f"\n{hi + 1}: " not in text
    assert "whole_file" not in evidence.reviewer_composition()


def test_windows_merge_where_they_touch_and_split_where_they_do_not():
    src = _module(600)
    near = assemble_evidence(
        [_hunk("m.py", 100), _hunk("m.py", 181)],
        file_contents={"m.py": src},
    )
    far = assemble_evidence(
        [_hunk("m.py", 100), _hunk("m.py", 400)], file_contents={"m.py": src},
    )

    # 40 lines either side: 100 gives 60-140 and 181 gives 141-221, which touch.
    assert "lines 60-221 of 600" in _diff_text(near)
    assert "lines 60-140, 360-440 of 600" in _diff_text(far)
    # One block for the path, on its first hunk; the second hunk adds none.
    assert _diff_text(far).count("FILE CONTEXT (") == 1


def test_a_window_is_clipped_to_the_file():
    src = _module(300)
    evidence = assemble_evidence(
        [_hunk("m.py", 3), _hunk("m.py", 298)], file_contents={"m.py": src},
    )
    assert "lines 1-43, 258-300 of 300" in _diff_text(evidence)


def test_a_window_carries_the_signature_of_a_def_that_starts_above_it():
    body = [f"    step_{i} = {i}" for i in range(300)]
    src = "import os\n\n\ndef handler(\n    event,\n    context,\n):\n" + "\n".join(body)
    changed = 250
    evidence = assemble_evidence([_hunk("h.py", changed)], file_contents={"h.py": src})
    text = _diff_text(evidence)

    assert "4: def handler(\n5:     event,\n6:     context,\n7: ):\n...\n" in text
    assert "1: import os" not in text


def test_a_window_that_shows_the_def_repeats_no_signature():
    body = [f"    step_{i} = {i}" for i in range(300)]
    src = "def handler(event):\n" + "\n".join(body)
    evidence = assemble_evidence([_hunk("h.py", 20)], file_contents={"h.py": src})
    text = _diff_text(evidence)

    assert text.count("def handler(event):") == 1
    assert "...\n1: def handler" not in text


def test_a_file_over_the_budget_keeps_the_per_hunk_signature():
    src = "def handler(event):\n" + "\n".join(
        f"    step_{i} = {i}" for i in range(ev.MAX_FILE_CONTEXT_LINES + 5)
    )
    evidence = assemble_evidence([_hunk("h.py", 400)], file_contents={"h.py": src})
    sections = evidence.reviewer_composition()

    assert "file_window" not in sections
    assert sections["signature"] > 0


def test_the_window_section_is_counted_in_the_composition():
    src = _module(500)
    evidence = assemble_evidence([_hunk("m.py", 250)], file_contents={"m.py": src})
    sections = evidence.reviewer_composition()

    assert sections["file_window"] > 0
    assert sum(sections.values()) == len(_diff_text(evidence))


def test_a_mitigation_inside_the_window_is_shown():
    """The #1149 class: the cleanup that answers a resource finding sits
    below the change, outside the diff context but inside the window."""
    lines = ["import os", "", "", "def run(path):", "    handle = open(path)", "    try:"]
    lines += [f"        step_{i}(handle)" for i in range(25)]
    lines += ["    finally:", "        handle.close()"]
    lines += [f"CONST_{i} = {i}" for i in range(300)]
    evidence = assemble_evidence(
        [Hunk(path="r.py", body="@@ -5,1 +5,1 @@\n-    handle = None\n+    handle = open(path)")],
        file_contents={"r.py": "\n".join(lines)},
    )
    text = _diff_text(evidence)

    assert "FILE CONTEXT (" in text
    assert "32:     finally:\n33:         handle.close()" in text


# Prompt chars of each committed real-PR latency fixture before grug#2225.
_BEFORE = {
    "pr_15983ce2": 71773,
    "pr_1df407b7": 67676,
    "pr_33adfbfb": 60342,
    "pr_37ae83b6": 57097,
    "pr_903581e4": 101506,
    "pr_91090688": 69953,
    "pr_e9c687b0": 55776,
    "pr_ea7f63a3": 55114,
    "pr_fa7cf91c": 71469,
    "pr_ff2909e4": 68303,
}

# The v2 system prompt grew after the snapshot was taken: this is the first
# Elder rule added since grug#2229 measured it, and its rendered text grows
# every fixture's base by the same 1279 chars (35697 vs 34418, #1420). The
# comparisons subtract it, so the property under test stays "the windows
# shrink long-file prompts", not "the prompt never grows".
_PROMPT_GROWTH_SINCE_SNAPSHOT = 1279


def test_every_real_fixture_prompt_is_smaller_unless_all_its_files_are_short():
    from review_latency.fixtures import real_fixtures

    fixtures = {f.name: f for f in real_fixtures()}
    assert set(fixtures) == set(_BEFORE)
    for name, f in fixtures.items():
        long_file = any(
            ev.WHOLE_FILE_MAX_LINES < len(text.splitlines()) <= ev.MAX_FILE_CONTEXT_LINES
            for text in f.file_contents.values()
        )
        if long_file:
            assert f.prompt_chars < _BEFORE[name] + _PROMPT_GROWTH_SINCE_SNAPSHOT, name
        else:
            assert f.prompt_chars == _BEFORE[name] + _PROMPT_GROWTH_SINCE_SNAPSHOT, name
