"""Tests for Elder's own analyzer rule pack (elder_analyzer_rules/, #1254).

Same two layers as test_sast_rules.py: structural checks that always run, and
real-engine checks against planted code, which run whenever opengrep is on
PATH (CI installs it, and `make webhook-test` refuses to run in CI without
it). The engine checks go through `run_analyzers`, so they also prove the
whole path end to end: read-only tree, scrubbed env, the repo's
`.semgrepignore` and `nosemgrep` comments.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import personas.code_reviewer.analyzers as an
import pytest
import yaml
from personas.code_reviewer.analyzers import RepoAnalyzerConfig, run_analyzers
from personas.code_reviewer.diff_parser import DiffHunk
from personas.code_reviewer.suppression_scope import PR_ADDED_NOTE

RULES_DIR = Path(__file__).resolve().parents[1] / "elder_analyzer_rules"
ENGINE = shutil.which("opengrep")


def _rules() -> list[dict]:
    out: list[dict] = []
    for f in sorted(RULES_DIR.glob("*.yml")):
        out.extend((yaml.safe_load(f.read_text(encoding="utf-8")) or {}).get("rules", []))
    return out


def test_rule_ids_are_unique_and_namespaced():
    ids = [r["id"] for r in _rules()]
    assert ids and len(ids) == len(set(ids))
    assert all(i.startswith("elder-") for i in ids)


def test_every_rule_reads_both_javascript_and_typescript():
    for rule in _rules():
        assert set(rule["languages"]) == {"javascript", "typescript"}, rule["id"]


def test_rule_files_are_ascii():
    for f in RULES_DIR.glob("*.yml"):
        f.read_text(encoding="utf-8").encode("ascii")


_JS = """const el = document.getElementById("x");
el.innerHTML = userInput;
el.innerHTML = "<b>static</b>";
el.insertAdjacentHTML("beforeend", html);
document.write(stuff);
eval(code);
const f = new Function("a", "return a");
setTimeout("doIt()", 10);
setTimeout(doIt, 10);
el.innerHTML = trusted; // nosemgrep: elder-js-unescaped-html-sink
"""

_TSX = """export function A(props: {html: string}) {
  const el: HTMLElement = document.body;
  el.outerHTML = props.html;
  return <div dangerouslySetInnerHTML={{__html: props.html}} />;
}
export function B() {
  return <div dangerouslySetInnerHTML={{__html: "<b>x</b>"}} />;
}
"""


def _all_added(path: str, text: str) -> DiffHunk:
    n = len(text.splitlines())
    body = f"@@ -0,0 +1,{n} @@\n" + "".join(f"+{ln}\n" for ln in text.splitlines())
    return DiffHunk(file_path=path, new_start=1, new_lines=frozenset(), body=body)


@pytest.fixture
def engine(monkeypatch, engine_cache: Path):
    if ENGINE is None:
        pytest.skip("opengrep not on PATH")
    monkeypatch.setattr(an, "_ELDER_RULES_DIR", str(RULES_DIR))
    monkeypatch.setenv("GRUG_SAST_CACHE_DIR", str(engine_cache))


@pytest.fixture(scope="module")
def engine_cache(tmp_path_factory) -> Path:
    """Share the extracted engine runtime across this file's real scans."""
    return tmp_path_factory.mktemp("elder-engine-cache")


_COMBINED_ENGINE_RUNS = 0


def _run(files: dict[str, str], ignore: str | None = None):
    hunks = tuple(_all_added(p, t) for p, t in files.items())
    return run_analyzers(hunks, files, ("opengrep",),
                         RepoAnalyzerConfig(semgrepignore=ignore))


@pytest.fixture(scope="module")
def combined_engine_run(engine_cache: Path):
    """Share one real scan for the positive and base-suppression cases."""
    global _COMBINED_ENGINE_RUNS
    if ENGINE is None:
        pytest.skip("opengrep not on PATH")
    c_text = "// nosemgrep: elder-js-dynamic-eval\neval(code);\neval(other);\n"
    c_hunk = DiffHunk(
        file_path="web/c.js", new_start=1, new_lines=frozenset(),
        body="@@ -1,1 +1,3 @@\n // nosemgrep: elder-js-dynamic-eval\n"
             "+eval(code);\n+eval(other);\n",
    )
    files = {
        "web/a.js": _JS,
        "web/b.tsx": _TSX,
        "web/ignored.tsx": _TSX,
        "web/c.js": c_text,
    }
    hunks = (
        _all_added("web/a.js", _JS), _all_added("web/b.tsx", _TSX),
        _all_added("web/ignored.tsx", _TSX), c_hunk,
    )
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(an, "_ELDER_RULES_DIR", str(RULES_DIR))
        patcher.setenv("GRUG_SAST_CACHE_DIR", str(engine_cache))
        _COMBINED_ENGINE_RUNS += 1
        return run_analyzers(
            hunks, files, ("opengrep",),
            RepoAnalyzerConfig(semgrepignore="web/ignored.tsx\n"),
        )


def test_planted_js_and_tsx_cases_match_and_literals_do_not(combined_engine_run):
    run = combined_engine_run
    assert run.skipped == () and run.ran == ("opengrep",)
    got = sorted((f.file, f.line, f.rule_name) for f in run.findings)
    assert [item for item in got if item[0] in {"web/a.js", "web/b.tsx"}] == [
        ("web/a.js", 2, "elder-js-unescaped-html-sink"),
        ("web/a.js", 4, "elder-js-unescaped-html-sink"),
        ("web/a.js", 5, "elder-js-unescaped-html-sink"),
        ("web/a.js", 6, "elder-js-dynamic-eval"),
        ("web/a.js", 7, "elder-js-dynamic-eval"),
        ("web/a.js", 8, "elder-js-dynamic-eval"),
        ("web/a.js", 10, "elder-js-unescaped-html-sink"),
        ("web/b.tsx", 3, "elder-js-unescaped-html-sink"),
        ("web/b.tsx", 4, "elder-js-react-dangerous-html"),
    ]
    # Line 10 carries a `nosemgrep` this PR added: it no longer hides the
    # finding, which says so (#1579).
    (line10,) = [f for f in run.findings if f.line == 10]
    assert PR_ADDED_NOTE in line10.message
    assert all(f.message.startswith("opengrep `elder-js-") for f in run.findings)


def test_base_nosemgrep_still_wins_with_the_engine_reading_none(combined_engine_run):
    """The engine runs with --disable-nosem; a `nosemgrep` on an unchanged
    base line above the match still hides it (#1579)."""
    run = combined_engine_run
    assert run.ran == ("opengrep",)
    assert [(f.line, f.rule_name) for f in run.findings if f.file == "web/c.js"] == [
        (3, "elder-js-dynamic-eval"),
    ]


def test_repo_semgrepignore_wins(combined_engine_run):
    run = combined_engine_run
    assert run.ran == ("opengrep",)
    # The combined fixture includes one ignored TSX file; the other three
    # paths produce findings and remain visible.
    assert {f.file for f in run.findings} == {"web/a.js", "web/b.tsx", "web/c.js"}


def test_shared_engine_cache_does_not_hide_a_broken_rule_copy(
    engine, engine_cache: Path, combined_engine_run, monkeypatch, tmp_path: Path,
):
    # The positive, suppression, and ignore assertions share one module run.
    assert _COMBINED_ENGINE_RUNS == 1
    broken_rules = tmp_path / "broken-rules"
    shutil.copytree(RULES_DIR, broken_rules)
    rules_file = broken_rules / "javascript.yml"
    document = yaml.safe_load(rules_file.read_text(encoding="utf-8"))
    document["rules"] = [
        rule for rule in document["rules"]
        if rule["id"] != "elder-js-dynamic-eval"
    ]
    rules_file.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(an, "_ELDER_RULES_DIR", str(broken_rules))

    # The copied rules omit the dynamic-eval rule, and this input has no other
    # matching pattern, so the real engine must return no analyzer findings.
    run = _run({"web/a.js": "eval(code);\n"})
    assert run.ran == ("opengrep",)
    assert run.findings == ()
