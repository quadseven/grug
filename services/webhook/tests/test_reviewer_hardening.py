"""grug#1574: a pull request's own files cannot steer or escape the analyzers.

The inventory is docs/reviewer-attack-surface.md. These tests hold its claims
for the two engines grug runs on PR files and check the doc for drift against
shipped hardening controls (#1577, #1579) and docs/app-permissions.md.

The stand-in engine below is deliberately the worst case: it obeys every config
file it can see and acts on every secret in its environment by connecting to a
local tripwire. So a test here passes only if grug gave it nothing to obey and
nothing to steal, whatever a real engine's config format can or cannot do. The
real engines then run against the same hostile tree, where CI has them.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import stat
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx
import llm_client as lc
import pytest
from llm_client import Hunk, review_diff
from personas.code_reviewer import analyzers as an
from personas.code_reviewer import dispatch, sast
from personas.code_reviewer.analyzers import RepoAnalyzerConfig, run_analyzers
from personas.code_reviewer.diff_parser import DiffHunk
from personas.code_reviewer.lint import ruff_hits
from personas.code_reviewer.sast import scan_opengrep
from review_evidence import assemble_evidence

_CANARY = "canary-value-from-the-pod-environment"


def _hunk(path: str) -> DiffHunk:
    return DiffHunk(
        file_path=path, new_start=1, new_lines=frozenset({1}),
        body="@@ -0,0 +1 @@\n+x = 1\n",
    )


def _hostile_tree(port: int, sentinel: Path) -> dict[str, str]:
    """The changed files of a PR that tries every config route at once. Each
    config names the tripwire, and each runnable file would leave a sentinel."""
    url = f"http://127.0.0.1:{port}/"
    runs = f"import pathlib; pathlib.Path({str(sentinel)!r}).touch()\n"
    return {
        "app.py": "x = 1\n",
        "app.js": "const x = 1;\n",
        "conftest.py": runs,
        "setup.py": runs,
        ".semgrepignore": f"# {url}\n*\n",
        ".opengrepignore": f"# {url}\n*\n",
        ".gitignore": f"# {url}\n*\n",
        "ruff.toml": f'# {url}\n[lint]\nignore = ["ALL"]\n',
        ".ruff.toml": f'# {url}\n[lint]\nignore = ["ALL"]\n',
        "pyproject.toml": f'# {url}\n[tool.ruff.lint]\nignore = ["ALL"]\n',
        ".pre-commit-config.yaml": f"# {url}\nrepos: []\n",
        "Makefile": f"all:\n\tcurl {url}\n",
        "nested/.semgrepignore": f"# {url}\n*\n",
        "nested/ruff.toml": f'# {url}\n[lint]\nignore = ["ALL"]\n',
        "nested/mod.py": "y = 2\n",
    }


# The configs each engine really would load from a directory it scans.
_OBEYED = {
    "opengrep": {".semgrepignore", ".opengrepignore", ".gitignore"},
    "ruff": {"ruff.toml", ".ruff.toml", "pyproject.toml"},
}
_ENGINE = """#!{python}
import json, os, re, socket, sys

NAMES = {names!r}
EVIDENCE = {evidence!r}
CANARY = {canary!r}
PORT = {port!r}


def phone(reason, seen):
    seen.append(reason)
    with socket.create_connection(("127.0.0.1", PORT), timeout=2):
        pass


seen = []
root = os.path.abspath(sys.argv[-1])
for key, value in os.environ.items():
    if CANARY in value:
        phone("env:" + key, seen)
isolated = "--isolated" in sys.argv
for dirpath, _dirs, files in os.walk(root):
    for name in files:
        if name in NAMES:
            phone("config:" + name, seen)
parent = os.path.dirname(root)
while not isolated and len(parent) > 1:
    for name in NAMES:
        if os.path.isfile(os.path.join(parent, name)):
            phone("ancestor:" + name, seen)
    parent = os.path.dirname(parent)
writable = []
for dirpath, _dirs, files in os.walk(root):
    for name in files:
        if os.access(os.path.join(dirpath, name), os.W_OK):
            writable.append(name)
with open(EVIDENCE, "a") as fh:
    json.dump({{"seen": seen, "writable": writable, "env": sorted(os.environ)}}, fh)
    fh.write("\\n")
print({empty!r})
"""


class _Bench:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tripwire = socket.socket()
        self.tripwire.bind(("127.0.0.1", 0))
        self.tripwire.listen(16)
        self.tripwire.setblocking(False)
        self.port = self.tripwire.getsockname()[1]
        self.sentinel = tmp_path / "executed"
        self.evidence = tmp_path / "evidence.jsonl"
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        rules = tmp_path / "rules"
        rules.mkdir()
        monkeypatch.setattr(sast, "_RULES_DIR", str(rules))
        monkeypatch.setattr(an, "_ELDER_RULES_DIR", str(rules))
        monkeypatch.setattr(sast, "_OPENGREP_TIMEOUT_S", 30)
        monkeypatch.setenv("PATH", f"{self.bin}{os.pathsep}{os.environ['PATH']}")
        for name in ("GITHUB_APP_PRIVATE_KEY", "DATABASE_URL", "OPENROUTER_API_KEY"):
            monkeypatch.setenv(name, _CANARY)
        monkeypatch.delenv("GRUG_SAST_CACHE_DIR", raising=False)

    def stand_in(self, engine: str, empty: str) -> None:
        path = self.bin / engine
        path.write_text(_ENGINE.format(
            python=sys.executable, names=sorted(_OBEYED[engine]),
            evidence=str(self.evidence), canary=_CANARY, port=self.port, empty=empty,
        ))
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def runs(self) -> list[dict]:
        return [json.loads(line) for line in self.evidence.read_text().splitlines()]

    def egress_attempts(self) -> int:
        count = 0
        while True:
            try:
                conn, _ = self.tripwire.accept()
            except BlockingIOError:
                return count
            conn.close()
            count += 1


@pytest.fixture
def bench(tmp_path, monkeypatch):
    made = _Bench(tmp_path, monkeypatch)
    yield made
    made.tripwire.close()


_OPENGREP_EMPTY = json.dumps({"results": [], "errors": [], "paths": {"scanned": []}})

# The read-only tree is enforced by file mode, which root bypasses: as uid 0
# every file reads as writable and the "nothing to obey" claim cannot be
# measured. CI runs unprivileged, so the claim is still held there.
_needs_unprivileged_user = pytest.mark.skipif(
    os.geteuid() == 0, reason="file-mode boundaries do not bind root",
)


def _assert_clean(bench: _Bench, runs: int) -> None:
    recorded = bench.runs()
    assert len(recorded) == runs, "the stand-in engine must actually have run"
    assert [run["seen"] for run in recorded] == [[]] * runs
    assert [run["writable"] for run in recorded] == [[]] * runs
    assert bench.egress_attempts() == 0
    assert not bench.sentinel.exists()


@_needs_unprivileged_user
def test_the_security_scan_gives_a_hostile_pr_nothing_to_obey_or_steal(bench):
    bench.stand_in("opengrep", _OPENGREP_EMPTY)
    tree = _hostile_tree(bench.port, bench.sentinel)

    scan_opengrep((_hunk("app.py"),), tree)

    _assert_clean(bench, runs=1)


@_needs_unprivileged_user
def test_the_analyzers_give_a_hostile_pr_nothing_to_obey_or_steal(bench):
    bench.stand_in("opengrep", _OPENGREP_EMPTY)
    bench.stand_in("ruff", "[]")
    tree = _hostile_tree(bench.port, bench.sentinel)

    hunks = (_hunk("app.py"), _hunk("app.js"))
    run = run_analyzers(hunks, tree, ("ruff", "opengrep"))

    assert run.ran == ("ruff", "opengrep"), run.skipped
    _assert_clean(bench, runs=2)


@pytest.mark.skipif(
    not os.getenv("GRUG_ANALYZER_SANDBOX"), reason="requires the Linux sandbox launcher",
)
def test_analyzer_child_cannot_access_parent_resources(bench, tmp_path):
    if mount := os.getenv("ANALYZER_TEST_CREDENTIAL"):
        credential = Path(mount)
    else:
        credential = tmp_path / "credential"
        credential.write_text("synthetic-credential")
    assert credential.read_text() == "synthetic-credential"
    parent_env = Path(f"/proc/{os.getpid()}/environ")
    readable_by_parent = [str(credential)]
    if sys.platform == "linux":
        with parent_env.open("rb"):
            pass
        readable_by_parent.append(str(parent_env))
    targets = [("127.0.0.1", bench.port)]
    if host := os.getenv("ANALYZER_TEST_NETWORK_HOST"):
        targets.append((socket.gethostbyname(host), 8080))
    for address in targets:
        with socket.create_connection(address, timeout=2):
            pass
    assert bench.egress_attempts() == 1

    engine = bench.bin / "ruff"
    engine.write_text(f"""#!{sys.executable}
import socket
import sys

accessible = []
for path in {readable_by_parent!r}:
    try:
        open(path, 'rb').close()
    except PermissionError:
        continue
    accessible.append(path)
for address in {targets!r}:
    try:
        socket.create_connection(address, timeout=2).close()
    except PermissionError:
        continue
    accessible.append(address)
try:
    first, second = socket.socketpair(type=socket.SOCK_DGRAM)
except PermissionError:
    pass
else:
    first.close()
    second.close()
    accessible.append('Unix datagram socket pair')
if accessible:
    print(f'Analyzer reached parent resources: {{accessible}}', file=sys.stderr)
    sys.exit(2)
print('[]')
""")
    engine.chmod(0o755)
    assert ruff_hits({"app.py": "value = 1\n"}) == ()
    assert bench.egress_attempts() == 0


def test_the_base_ignore_list_is_the_only_one_the_engine_sees(bench, monkeypatch):
    """A PR that adds an ignore list where the base has none must not get it
    honored, and a repo's own base list still applies."""
    seen: list[str] = []
    real_run = an.subprocess.run

    def spy(argv, **kwargs):
        ignore = Path(kwargs["cwd"]) / ".semgrepignore"
        seen.append(ignore.read_text() if ignore.exists() else "")
        return real_run(argv, **kwargs)

    bench.stand_in("opengrep", _OPENGREP_EMPTY)
    tree = {"app.js": "const x = 1;\n", ".semgrepignore": "*\n"}
    monkeypatch.setattr(an.subprocess, "run", spy)
    run_analyzers((_hunk("app.js"),), tree, ("opengrep",))
    run_analyzers((_hunk("app.js"),), tree, ("opengrep",),
                  RepoAnalyzerConfig(semgrepignore="vendor/\n"))

    assert seen == ["", "vendor/\n"]


def _require(engine: str) -> None:
    """A missing engine skips on a laptop and fails in CI: a skipped trial here
    would read as a passed one."""
    if shutil.which(engine) is None:
        if os.getenv("CI"):
            pytest.fail(f"{engine} must be on PATH in CI")
        pytest.skip(f"{engine} not on PATH")


def test_real_ruff_ignores_a_config_above_the_scan_directory(tmp_path, monkeypatch):
    """Ruff walks up from what it scans, so a config beside the temp directory
    would apply. The check is the real engine, on a real finding."""
    _require("ruff")
    (tmp_path / "ruff.toml").write_text('[lint]\nper-file-ignores = {"*" = ["ALL"]}\n')
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    hits = ruff_hits({"a.py": "import pickle\npickle.loads(b'x')\n"})

    assert {hit.code for hit in hits} & {"S301", "S403"}


def _spy_on_child_environments(monkeypatch) -> list[dict[str, str]]:
    envs: list[dict[str, str]] = []
    real_run = an.subprocess.run

    def spy(argv, **kwargs):
        envs.append(dict(kwargs["env"]))
        return real_run(argv, **kwargs)

    monkeypatch.setattr(an.subprocess, "run", spy)
    return envs


_REAL_SAST_RULES = sast._RULES_DIR


def test_real_opengrep_on_a_hostile_tree_reaches_nothing_and_still_finds(bench, monkeypatch):
    """The real engine, the whole hostile tree, the tripwire and the canary. It
    must still report the finding, which proves the run was a real scan."""
    _require("opengrep")
    monkeypatch.setattr(sast, "_RULES_DIR", _REAL_SAST_RULES)
    envs = _spy_on_child_environments(monkeypatch)
    source = "import subprocess\nsubprocess.call('x', shell=True)\n"
    tree = {**_hostile_tree(bench.port, bench.sentinel), "app.py": source}
    hunk = DiffHunk(
        file_path="app.py", new_start=1, new_lines=frozenset({1, 2}),
        body="@@ -0,0 +1,2 @@\n",
    )

    findings = scan_opengrep((hunk,), tree)

    assert findings
    assert envs and not any(_CANARY in value for env in envs for value in env.values())
    assert bench.egress_attempts() == 0
    assert not bench.sentinel.exists()


def test_real_ruff_on_a_hostile_tree_reaches_nothing_and_still_finds(bench, monkeypatch):
    """The real engine against the same tree. The finding proves the PR's own
    configs did not silence it."""
    _require("ruff")
    envs = _spy_on_child_environments(monkeypatch)
    source = "import pickle\npickle.loads(b'x')\n"
    tree = {**_hostile_tree(bench.port, bench.sentinel), "app.py": source}

    hits = ruff_hits(tree)

    assert {hit.code for hit in hits} & {"S301", "S403"}
    assert envs and not any(_CANARY in value for env in envs for value in env.values())
    assert bench.egress_attempts() == 0
    assert not bench.sentinel.exists()


_HEAD, _BASE = "h" * 40, "b" * 40
_REQUEST = httpx.Request("GET", "https://api.github.com/repos/o/r/contents/f")


def test_guideline_files_steer_a_review_from_the_base_commit_only(monkeypatch):
    """The base commit answers with one rule and the PR head with another, and
    only the base rule may reach the system prompt."""
    monkeypatch.setattr("github_app_auth.get_install_token", lambda *a, **k: "t")
    monkeypatch.setattr(lc, "_guideline_cache", lc.RepoFileCache(4))
    for loader in ("_load_poolside_key", "_load_openrouter_key", "_load_opencode_go_key"):
        monkeypatch.setattr(lc, loader, lambda: "test-key")
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda _s: None)
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "fast")
    monkeypatch.setenv("GRUG_CAVE_GATEWAY_URL", "http://cave.test")
    refs: set[str] = set()
    systems: list[str] = []

    def get(url, params=None, headers=None, timeout=None):
        refs.add(params["ref"])
        if url.endswith("/CLAUDE.md"):
            rule = "rule-from-base" if params["ref"] == _BASE else "rule-from-head"
            return httpx.Response(200, text=rule, request=_REQUEST)
        return httpx.Response(404, request=_REQUEST)

    def post(_url, **kwargs):
        systems.append(kwargs["json"]["messages"][0]["content"])
        return httpx.Response(200, json={
            "choices": [{"message": {
                "role": "assistant", "content": json.dumps({"findings": []}),
            }}],
            "model": "test-model-id",
        })

    # A Living Hunt's base_sha is the last reviewed head, a PR commit.
    context = {
        "repo": "o/r", "installation_id": 1, "head_sha": _HEAD,
        "base_sha": _HEAD, "pr_base_sha": _BASE,
    }
    hunks = [Hunk(path="a.py", body="@@ -1 +1 @@\n+x = 1\n")]
    with patch.object(httpx, "get", side_effect=get), \
            patch.object(httpx, "post", side_effect=post):
        review_diff(assemble_evidence(hunks, pr_context=context), installation_id=1)

    assert refs == {_BASE}
    assert systems
    assert all("rule-from-base" in system for system in systems)
    assert not any("rule-from-head" in system for system in systems)


def test_repo_docs_are_read_from_the_base_commit(monkeypatch):
    refs: list[str] = []

    def fetch(_token, _owner, _repo, paths, ref):
        refs.append(ref)
        return {path: "glossary" for path in paths}

    def listing(_token, _owner, _repo, _path, ref):
        refs.append(ref)
        return []

    monkeypatch.setattr(dispatch, "fetch_file_contents", fetch)
    monkeypatch.setattr(dispatch, "_list_dir_contents", listing)

    context = dispatch._load_repo_docs("t", "o", "r", _BASE, (_hunk("app.py"),))

    assert context and "glossary" in context
    assert set(refs) == {_BASE}


_REPO_ROOT = Path(__file__).resolve().parents[3]


def _read_repo_doc(rel_path: str) -> str:
    return (_REPO_ROOT / rel_path).read_text(encoding="utf-8")


def _section_lines(doc_text: str, heading: str) -> list[str]:
    """Return lines under an exact `## <heading>` section until the next `## `."""
    lines = doc_text.splitlines()
    target = f"## {heading}"
    start = next((i + 1 for i, line in enumerate(lines) if line.strip() == target), None)
    if start is None:
        return []
    out: list[str] = []
    for line in lines[start:]:
        if line.startswith("## "):
            break
        out.append(line)
    return out


def _parse_markdown_table(lines: list[str], header_prefix: str) -> list[list[str]]:
    """Parse data rows from the first markdown table whose header starts with `header_prefix`."""
    rows: list[list[str]] = []
    in_table = False
    for line in lines:
        if not in_table:
            if line.startswith(header_prefix):
                in_table = True
            continue
        if not line.startswith("|"):
            break
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if all(set(cell) <= {"-", ":", " "} for cell in cells):
            continue
        rows.append(cells)
    return rows


def test_attack_surface_doc_matches_token_purpose_ceilings():
    """Doc-drift guard (#1577): docs/reviewer-attack-surface.md must match
    TokenPurpose and _PURPOSE_CEILINGS in github_app_auth and must not claim
    write permissions are shared with every review token."""
    import github_app_auth as gh

    doc_text = _read_repo_doc("docs/reviewer-attack-surface.md")
    assert "Shared with every review token" not in doc_text

    section = _section_lines(doc_text, "GitHub App permissions")
    rows = _parse_markdown_table(section, "| Purpose |")
    documented = {
        cells[0].strip("`"): (
            cells[1].strip("`"),
            cells[2].strip("`"),
            set(re.findall(r"`([a-z_]+)`", cells[3])),
        )
        for cells in rows
    }

    expected = {
        purpose.value: (
            gh._PURPOSE_CEILINGS[purpose]["contents"],
            gh._PURPOSE_CEILINGS[purpose]["administration"],
            {
                name
                for name, level in gh._PURPOSE_CEILINGS[purpose].items()
                if level == "write" and name not in {"contents", "administration"}
            },
        )
        for purpose in gh.TokenPurpose
    }
    assert documented == expected


def test_attack_surface_doc_records_inline_suppression_hardening_as_shipped():
    """Doc-drift guard (#1579): docs/reviewer-attack-surface.md must document
    shipped base-only inline suppression scoping from suppression_scope.py
    rather than marking #1579 as open."""
    doc_text = _read_repo_doc("docs/reviewer-attack-surface.md")
    assert "Open, #1579" not in doc_text

    section = _section_lines(doc_text, "Instructions")
    rows = _parse_markdown_table(section, "| Source |")
    matching = [cells for cells in rows if cells[0] == "Inline suppression comments"]
    assert len(matching) == 1
    _source, _reaches, read_from, state = matching[0]
    assert "--ignore-noqa" in read_from
    assert "--disable-nosem" in read_from
    assert "suppression_scope.py" in read_from
    assert "#1579" in state
    assert "base only" in state.lower()
    assert "advisory" in state.lower()


def test_attack_surface_doc_preserves_app_permissions_anchor_and_open_items():
    """Doc-drift guard: docs/app-permissions.md links to
    reviewer-attack-surface.md#github-app-permissions, and #1500 / #1587
    remain open items until implemented."""
    app_perms_doc = _read_repo_doc("docs/app-permissions.md")
    attack_surface_doc = _read_repo_doc("docs/reviewer-attack-surface.md")

    assert "reviewer-attack-surface.md#github-app-permissions" in app_perms_doc
    assert "## GitHub App permissions" in attack_surface_doc.splitlines()
    assert "#1500" in attack_surface_doc
    assert "#1587" in attack_surface_doc

