"""Tests for the vendored SAST ruleset itself, not the runner around it.

WHY A SEPARATE FILE. test_sast.py mocks the engine subprocess, so it proves the
RUNNER handles output correctly and says nothing about whether the rules match
anything. Those are different failures: on 2026-08-15 the engine ran correctly,
exited 0, and found nothing outside Python, because the entire ruleset was one
file of ten Python rules. Every runner test passed throughout.

Two layers here:

  1. Structural checks that ALWAYS run - ids unique, `metadata.vuln_class`
     present (the runner DROPS any finding without one, so a rule missing it is
     silently dead), languages declared.
  2. Engine-backed checks against planted vulnerabilities, skipped when no
     engine is on PATH. These are the ones that would have caught the real gap,
     because a rule can be perfectly well-formed and match nothing.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from sast_candidate_counts import build_corpus
from sast_planted_corpus import PLANTED

RULES_DIR = Path(__file__).resolve().parents[1] / "sast_rules"
ENGINE = shutil.which("opengrep") or shutil.which("semgrep")


def _rules() -> list[dict]:
    out: list[dict] = []
    for f in sorted(RULES_DIR.glob("*.yml")) + sorted(RULES_DIR.glob("*.yaml")):
        doc = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        out.extend(doc.get("rules", []))
    return out


# --- structural: always run ----------------------------------------------

def test_every_rule_declares_a_vuln_class():
    """The runner drops any finding whose rule has no metadata.vuln_class.

    A rule missing it is not a degraded rule, it is an invisible one - it
    matches, produces a result, and the mapper discards it without a log.
    """
    missing = [r["id"] for r in _rules()
               if not (r.get("metadata") or {}).get("vuln_class")]
    assert missing == [], f"rules with no vuln_class will be silently dropped: {missing}"


def test_rule_ids_are_unique():
    ids = [r["id"] for r in _rules()]
    dupes = {i for i in ids if ids.count(i) > 1}
    assert dupes == set(), f"duplicate rule ids: {dupes}"


def test_every_rule_declares_languages():
    missing = [r["id"] for r in _rules() if not r.get("languages")]
    assert missing == [], f"rules with no languages: {missing}"


def test_every_language_the_fleet_uses_has_at_least_one_rule():
    """Ansible was named in the ticket and silently missing from the first draft.

    Asserting "not python-only" was too weak - it passed the moment ONE yaml
    rule existed, which is exactly how Ansible got dropped while the file's own
    header still claimed to cover it.
    """
    langs = {lang for r in _rules() for lang in r.get("languages", [])}
    assert "yaml" in langs, "the YAML-heavy repos have no coverage"
    ids = " ".join(r["id"] for r in _rules())
    # k8s deliberately absent: iac_scan.py owns those and dispatch.py
    # concatenates both scanners without dedup, so a rule here would
    # double-report. See the header of yaml_ci_k8s.yml.
    for shape in ("gha", "ansible"):
        assert shape in ids, f"no rule targets {shape}-shaped YAML"


def test_ruleset_covers_more_than_python():
    """The gap that started #859.

    The infrastructure this reviews is mostly YAML - CI workflows, k8s
    manifests, Ansible. A Python-only ruleset reports a SAST capability while
    covering none of it.
    """
    langs = {lang for r in _rules() for lang in r.get("languages", [])}
    assert langs - {"python"}, (
        f"ruleset only covers {langs}; the YAML-heavy repos have no coverage"
    )


def test_swift_has_rule_coverage():
    """The other half of #859's title: "the private app's Swift have none".

    #862 closed the YAML side; this is the Swift side. Before swift.yml
    existed, every Swift file staged for a scan was dropped before opengrep
    ever looked at it (confirmed live and logged as
    `sast_opengrep_files_not_scanned`, #866) - not "scanned, found nothing",
    a file that was never scanned at all.
    """
    langs = {lang for r in _rules() for lang in r.get("languages", [])}
    assert "swift" in langs, "no rule targets Swift - a Swift PR gets zero SAST coverage"


# --- header records: license status (#859) -------------------------------------

# The two rule files #859 added (yaml_ci_k8s.yml via #862, swift.yml via #868).
_NEW_RULE_FILES = ("yaml_ci_k8s.yml", "swift.yml")


def _header_comment(path: Path) -> str:
    """The leading #-comment block of a rules file, joined. Stops at the
    first non-comment line so only the file header is asserted on."""
    lines = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.startswith("#"):
            break
        lines.append(line)
    return "\n".join(lines)


def test_new_rule_files_record_their_license():
    """#859 AC: no third-party rule pack was adopted (Option 3 - fleet-specific
    rules written by hand), so there is nothing to license-check. That must
    be RECORDED in each new file's header - including which license the
    original work is under - not left for a future reader to re-derive.
    """
    for name in _NEW_RULE_FILES:
        header = _header_comment(RULES_DIR / name).lower()
        assert "third-party" in header, (
            f"{name} header does not record that no third-party rule pack was adopted"
        )
        assert "agpl" in header, (
            f"{name} header does not name the repo license the original rules are under"
        )


# --- planted corpus: always runs ------------------------------------------

# The planted fixtures live in sast_planted_corpus (not here) because the
# Guard measurement harness ships in the built image, which excludes tests/.
# This test keeps the harness corpus and these fixtures from diverging.


def test_harness_corpus_matches_the_rules_test_fixtures():
    """The Guard harness must measure exactly the fixtures this test asserts on.

    The harness runs from the built image, where this module does not exist,
    so it reads sast_planted_corpus directly. If either side starts keeping
    its own copy - or the harness stops building a fixture into its corpus -
    the measurement can no longer be evidence about these rules.
    """
    contents, languages, hunks = build_corpus()
    assert contents == {path: body for path, body in PLANTED.values()}
    assert set(languages) == set(contents)
    assert len(hunks) == len(contents)


# --- engine-backed: the checks that would have caught the real gap --------

def _scan(
    files: dict[str, str], *, rules_dir: Path = RULES_DIR,
    by_file: bool = False,
) -> list[str] | dict[str, list[str]]:
    """Run the real engine and return matched rule ids, optionally by file."""
    with tempfile.TemporaryDirectory() as tmp:
        for rel, body in files.items():
            p = Path(tmp) / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")
        proc = subprocess.run(
            [ENGINE, "scan", "--config", str(rules_dir), "--json", "--quiet",
             "--disable-version-check", "--no-rewrite-rule-ids", tmp],
            capture_output=True, text=True, check=False,
            # LAYER onto os.environ rather than replacing it, matching
            # sast.scan_opengrep. A hardcoded PATH here would fail to find an
            # engine installed anywhere else - and the failure mode would be
            # "tests skip", i.e. silently green.
            env={**os.environ,
                 "HOME": os.getenv("GRUG_SAST_CACHE_DIR", "").strip() or tmp,
                 "XDG_CACHE_HOME": os.path.join(
                     os.getenv("GRUG_SAST_CACHE_DIR", "").strip() or tmp, ".cache",
                 ),
                 "PYTHONUTF8": "1", "LANG": "C.UTF-8"},
        )
        if proc.returncode != 0:
            pytest.fail(f"engine exited {proc.returncode}: {proc.stderr[-800:]}")
        # A zero exit does not promise parseable JSON. Without this, a truncated
        # or non-JSON payload surfaces as a bare JSONDecodeError with no engine
        # output attached, which is a slow thing to debug from CI alone.
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            pytest.fail(
                f"engine exited 0 but emitted unparseable JSON ({exc}); "
                f"stdout head: {proc.stdout[:400]!r} stderr: {proc.stderr[-400:]!r}"
            )

        # COVERAGE ASSERTION, not politeness (#863). Without it,
        # test_clean_files_produce_no_findings passes VACUOUSLY when the
        # engine scans nothing at all - the precision guard is strongest
        # exactly when coverage is zero, which is the same shape as the
        # ruleset that matched nothing that started #859.
        #
        # Measured 2026-08-15: the engine drops files it has no language for
        # (a .swift, an unknown extension) with `errors: []` and no mention
        # anywhere except their absence from paths.scanned. Exit code 0.
        scanned = {str(f).replace(f"{tmp}/", "", 1)
                   for f in (data.get("paths") or {}).get("scanned") or []}
        missed = sorted(set(files) - scanned)
        if missed:
            pytest.fail(
                f"engine never scanned {missed} - the assertions below would "
                f"pass without looking at them (scanned: {sorted(scanned)})"
            )
        # The engine's own named failures. Distinct from the above: these are
        # files it tried and could not handle, which it does report.
        if data.get("errors"):
            pytest.fail(f"engine reported errors: {data['errors']}")
    matches: dict[str, list[str]] = {rel: [] for rel in files}
    unknown_paths = set()
    for result in data.get("results", []):
        path = str(result.get("path", "")).replace(f"{tmp}/", "", 1)
        if path not in matches:
            unknown_paths.add(path)
            continue
        matches[path].append(result["check_id"].rsplit(".", 1)[-1])
    if unknown_paths:
        pytest.fail(
            f"engine returned findings for unrecognized paths: {sorted(unknown_paths)}"
        )
    if by_file:
        return matches
    return [rule_id for rules in matches.values() for rule_id in rules]


@pytest.fixture(scope="module")
def sast_engine_cache(tmp_path_factory) -> Iterator[Path]:
    """Share the extracted engine runtime across this file's real scans."""
    cache_dir = tmp_path_factory.mktemp("sast-engine-cache")
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setenv("GRUG_SAST_CACHE_DIR", str(cache_dir))
        yield cache_dir


_PLANTED_BATCH_SCANS = 0


@pytest.fixture(scope="module")
def planted_matches(sast_engine_cache: Path) -> dict[str, list[str]]:
    """Scan every planted file once, then keep each per-file assertion."""
    global _PLANTED_BATCH_SCANS
    _PLANTED_BATCH_SCANS += 1
    files = {rel: body for rel, body in PLANTED.values()}
    return _scan(files, by_file=True)


@pytest.mark.skipif(ENGINE is None, reason="no opengrep/semgrep on PATH")
@pytest.mark.parametrize("name", sorted(PLANTED))
def test_planted_vulnerability_is_caught(
    name: str, planted_matches: dict[str, list[str]],
):
    rel, _ = PLANTED[name]
    matched = planted_matches[rel]
    assert matched, f"planted {name} in {rel} matched NO rule"


@pytest.mark.skipif(ENGINE is None, reason="no opengrep/semgrep on PATH")
def test_clean_files_produce_no_findings(sast_engine_cache: Path):
    """Precision guard. A ruleset that flags everything gets switched off.

    The safe form of each rule, which must NOT fire: a workflow that routes the
    untrusted value through env: and references it as a quoted shell variable,
    and an Ansible task that leaves TLS verification on and uses an argv list
    rather than interpolating into a shell string.
    """
    clean = {
        ".github/workflows/ok.yml":
            "name: ok\non: [push]\njobs:\n  a:\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - env:\n          T: ${{ github.event.issue.title }}\n"
            "        run: echo \"$T\"\n",
        "ansible/roles/x/tasks/ok.yml":
            "- name: fetch\n  ansible.builtin.uri:\n"
            "    url: https://example.invalid\n    validate_certs: yes\n"
            "- name: run\n  ansible.builtin.command:\n    argv: [rm, -rf, /tmp/x]\n",
        # Swift negative control: a variable name that avoids the
        # hardcoded-credential keyword regex, SHA256 (not MD5/SHA1), a fixed
        # executable path (not a shell), a path built from an allowlisted
        # value rather than concatenation, and the SECURE unarchiver API.
        "Sources/OkService.swift":
            "import Foundation\nimport CryptoKit\n\n"
            "struct OkService {\n"
            '    let configPathRef = "ssm:/app/config-path"\n\n'
            "    func hashData(_ data: Data) -> String {\n"
            "        let digest = SHA256.hash(data: data)\n"
            '        return digest.map { String(format: "%02hhx", $0) }.joined()\n'
            "    }\n\n"
            "    func run() {\n"
            "        let task = Process()\n"
            '        task.executableURL = URL(fileURLWithPath: "/usr/bin/true")\n'
            "        try? task.run()\n"
            "    }\n\n"
            "    func loadCache(data: Data) -> Any? {\n"
            "        return try? NSKeyedUnarchiver.unarchivedObject(ofClass: NSString.self, from: data)\n"
            "    }\n"
            "}\n",
    }
    assert _scan(clean) == []


@pytest.mark.skipif(ENGINE is None, reason="no opengrep/semgrep on PATH")
def test_shared_engine_cache_does_not_hide_a_broken_rule_copy(
    planted_matches: dict[str, list[str]], tmp_path: Path, sast_engine_cache: Path,
):
    # The module-scoped planted_matches fixture is shared by every case above.
    assert _PLANTED_BATCH_SCANS == 1
    broken_rules = tmp_path / "broken-rules"
    shutil.copytree(RULES_DIR, broken_rules)
    (broken_rules / "swift.yml").unlink()
    rel, body = PLANTED["swift-hardcoded-credential"]

    # The fixture constructs this copy without the only Swift rules file, so
    # the planted Swift credential has no rule that can report it.
    # The helper's coverage guard must reject the scan: without any Swift
    # rules, this fixture cannot appear in the engine's scanned paths.
    with pytest.raises(pytest.fail.Exception, match="engine never scanned"):
        _scan({rel: body}, rules_dir=broken_rules)
