"""Unit and mutation tests for infra/scripts/attest_ops_docs_sync.py.

Rule source: docs/RUNBOOK.md and docs/NETWORK-TOPOLOGY.md must match live
Makefile targets and k8s/*.yaml manifest values, and must not contain active
retired monitoring CLI commands or live Datadog URLs outside historical notes.
All manifest and Makefile expectations are derived dynamically from the repo
files rather than hardcoded magic constants.
"""
from __future__ import annotations

import re
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
ATTESTER = REPO / "infra/scripts/attest_ops_docs_sync.py"
_MOD = runpy.run_path(str(ATTESTER))
CHECK_REPO = _MOD["check_repo"]
EXTRACT_CITED_MAKE_TARGETS = _MOD["extract_cited_make_targets"]
FIND_REPO_ROOT = _MOD["_find_repo_root"]
MAIN = _MOD["main"]
PARSE_MANIFEST = _MOD["parse_k8s_manifest"]
STRIP_YAML_SCALAR = _MOD["_strip_yaml_scalar"]

_SYNCED_FILES = (
    "Makefile",
    "docs/RUNBOOK.md",
    "docs/NETWORK-TOPOLOGY.md",
    "k8s/api-deployment.yaml",
    "k8s/webhook-deployment.yaml",
    "k8s/consumer-deployment.yaml",
    "k8s/poller-cronjob.yaml",
)


def _copy_minimal_repo(tmp_path: Path) -> Path:
    for rel in _SYNCED_FILES:
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, dst)
    return tmp_path


def _replace_once(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, f"expected 1 match for {old!r} in {path}"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def test_ops_docs_sync_passes_on_current_repo():
    """Current repository tree satisfies all ops-docs sync invariants."""
    assert CHECK_REPO(REPO) == []


def test_ops_docs_sync_cli_exits_zero():
    """Invoking the attester script as a standalone Python CLI exits 0."""
    proc = subprocess.run(
        [sys.executable, str(ATTESTER)],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.startswith("OK:")


def test_historical_section_allows_archived_url(tmp_path: Path):
    """Explicitly labeled Historical sections may preserve archived links."""
    root = _copy_minimal_repo(tmp_path)
    runbook = root / "docs/RUNBOOK.md"
    runbook.write_text(
        runbook.read_text(encoding="utf-8")
        + "\n### Historical incident archive\n\n"
        + "Archived reference: https://app.datadoghq.com/notebook/999999\n",
        encoding="utf-8",
    )
    assert CHECK_REPO(root) == []


@pytest.mark.parametrize("doc_rel", ("docs/RUNBOOK.md", "docs/NETWORK-TOPOLOGY.md"))
def test_rejects_undefined_make_target(tmp_path: Path, doc_rel: str):
    """Citing a nonexistent Makefile target in either ops doc fails."""
    root = _copy_minimal_repo(tmp_path)
    doc = root / doc_rel
    doc.write_text(
        doc.read_text(encoding="utf-8") + "\nRun `make nonexistent-ops-target`.\n",
        encoding="utf-8",
    )
    failures = CHECK_REPO(root)
    assert any("nonexistent-ops-target" in f for f in failures), failures


def test_rejects_removed_makefile_target(tmp_path: Path):
    """Deleting a target from Makefile that RUNBOOK.md cites fails."""
    root = _copy_minimal_repo(tmp_path)
    makefile = root / "Makefile"
    text = makefile.read_text(encoding="utf-8")
    text = re.sub(r"\breview-latency\b", "renamed-latency-target", text)
    makefile.write_text(text, encoding="utf-8")
    failures = CHECK_REPO(root)
    assert any("review-latency" in f for f in failures), failures


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        ("\n```bash\npup logs search --query foo\n```\n", "retired monitoring CLI"),
        ("\n```bash\npup metrics query --query bar\n```\n", "retired monitoring CLI"),
        ("\nSee https://app.datadoghq.com/monitors/12345\n", "live Datadog URL"),
    ],
)
def test_rejects_retired_monitoring_in_active_section(
    tmp_path: Path, snippet: str, expected: str
):
    """Active pup commands or live Datadog URLs outside historical notes fail."""
    root = _copy_minimal_repo(tmp_path)
    doc = root / "docs/RUNBOOK.md"
    doc.write_text(doc.read_text(encoding="utf-8") + snippet, encoding="utf-8")
    failures = CHECK_REPO(root)
    assert any(expected in f for f in failures), failures


def test_rejects_live_retired_pillar_in_topology(tmp_path: Path):
    """Marking a retired Datadog pillar as live in NETWORK-TOPOLOGY.md fails."""
    root = _copy_minimal_repo(tmp_path)
    topo = root / "docs/NETWORK-TOPOLOGY.md"
    _replace_once(topo, "| **APM traces** | off by default |", "| **APM traces** | live |")
    failures = CHECK_REPO(root)
    assert any("retired Datadog pillar" in f for f in failures), failures


@pytest.mark.parametrize(
    "manifest_rel",
    (
        "k8s/api-deployment.yaml",
        "k8s/webhook-deployment.yaml",
        "k8s/consumer-deployment.yaml",
    ),
)
def test_rejects_replica_count_drift(tmp_path: Path, manifest_rel: str):
    """Changing replicas in a Deployment manifest without updating docs fails."""
    root = _copy_minimal_repo(tmp_path)
    manifest_path = root / manifest_rel
    cfg = PARSE_MANIFEST(manifest_path.read_text(encoding="utf-8"), manifest_rel)
    mutated = cfg.replicas + 7
    _replace_once(manifest_path, f"  replicas: {cfg.replicas}\n", f"  replicas: {mutated}\n")
    failures = CHECK_REPO(root)
    assert any("replicas=" in f and str(mutated) in f for f in failures), failures


def test_rejects_consumer_strategy_drift(tmp_path: Path):
    """Changing grug-consumer rollout strategy without updating docs fails."""
    root = _copy_minimal_repo(tmp_path)
    manifest_path = root / "k8s/consumer-deployment.yaml"
    cfg = PARSE_MANIFEST(manifest_path.read_text(encoding="utf-8"), "k8s/consumer-deployment.yaml")
    mutated = "Recreate" if cfg.strategy_type != "Recreate" else "RollingUpdate"
    _replace_once(manifest_path, f"type: {cfg.strategy_type}", f"type: {mutated}")
    failures = CHECK_REPO(root)
    assert any("strategy" in f and mutated in f for f in failures), failures


def test_rejects_rerun_workers_drift(tmp_path: Path):
    """Changing GRUG_RERUN_WORKERS in consumer manifest without updating docs fails."""
    root = _copy_minimal_repo(tmp_path)
    manifest_path = root / "k8s/consumer-deployment.yaml"
    cfg = PARSE_MANIFEST(manifest_path.read_text(encoding="utf-8"), "k8s/consumer-deployment.yaml")
    old_val = cfg.env["GRUG_RERUN_WORKERS"]
    new_val = str(int(old_val) + 5)
    _replace_once(
        manifest_path,
        f'name: GRUG_RERUN_WORKERS, value: "{old_val}"',
        f'name: GRUG_RERUN_WORKERS, value: "{new_val}"',
    )
    failures = CHECK_REPO(root)
    assert any("GRUG_RERUN_WORKERS" in f and new_val in f for f in failures), failures


def test_rejects_settle_seconds_drift(tmp_path: Path):
    """Changing GRUG_ELDER_SETTLE_SECONDS in webhook manifest without updating docs fails."""
    root = _copy_minimal_repo(tmp_path)
    manifest_path = root / "k8s/webhook-deployment.yaml"
    cfg = PARSE_MANIFEST(manifest_path.read_text(encoding="utf-8"), "k8s/webhook-deployment.yaml")
    old_val = cfg.env["GRUG_ELDER_SETTLE_SECONDS"]
    new_val = str(int(old_val) + 42)
    _replace_once(
        manifest_path,
        f'name: GRUG_ELDER_SETTLE_SECONDS, value: "{old_val}"',
        f'name: GRUG_ELDER_SETTLE_SECONDS, value: "{new_val}"',
    )
    failures = CHECK_REPO(root)
    assert any("GRUG_ELDER_SETTLE_SECONDS" in f and new_val in f for f in failures), failures


@pytest.mark.parametrize(
    ("env_key", "mutated_val"),
    [
        ("GRUG_REVIEW_BACKEND_PRIORITY", "synthetic-priority"),
        ("GRUG_REVIEW_DEPTH", "synthetic-mode"),
        ("GRUG_OPENROUTER_REVIEW_MODEL", "vendor/synthetic-model:free"),
        ("GRUG_DISABLED_BACKENDS", "synthetic-backend"),
    ],
)
def test_rejects_elder_env_drift_across_manifests(
    tmp_path: Path, env_key: str, mutated_val: str
):
    """Changing a tracked Elder env var across manifests without updating docs fails."""
    root = _copy_minimal_repo(tmp_path)
    for rel in (
        "k8s/webhook-deployment.yaml",
        "k8s/consumer-deployment.yaml",
        "k8s/poller-cronjob.yaml",
    ):
        manifest_path = root / rel
        cfg = PARSE_MANIFEST(manifest_path.read_text(encoding="utf-8"), rel)
        old_val = cfg.env[env_key]
        text = manifest_path.read_text(encoding="utf-8")
        pattern = re.compile(
            rf"(name:\s*{re.escape(env_key)},\s*value:\s*)[\"']?{re.escape(old_val)}[\"']?"
        )
        updated, count = pattern.subn(rf'\1"{mutated_val}"', text)
        assert count == 1, f"expected 1 replacement for {env_key} in {rel}"
        manifest_path.write_text(updated, encoding="utf-8")
    failures = CHECK_REPO(root)
    assert any(env_key in f and mutated_val in f for f in failures), failures


def test_rejects_single_webhook_env_drift(tmp_path: Path):
    """Editing a tracked env var in k8s/webhook-deployment.yaml alone fails."""
    root = _copy_minimal_repo(tmp_path)
    manifest_path = root / "k8s/webhook-deployment.yaml"
    cfg = PARSE_MANIFEST(manifest_path.read_text(encoding="utf-8"), "k8s/webhook-deployment.yaml")
    old_val = cfg.env["GRUG_REVIEW_DEPTH"]
    _replace_once(
        manifest_path,
        f"name: GRUG_REVIEW_DEPTH, value: {old_val}",
        "name: GRUG_REVIEW_DEPTH, value: fast",
    )
    failures = CHECK_REPO(root)
    assert any("GRUG_REVIEW_DEPTH" in f for f in failures), failures


def test_rejects_api_disabled_backends_drift(tmp_path: Path):
    """Changing GRUG_DISABLED_BACKENDS in k8s/api-deployment.yaml fails."""
    root = _copy_minimal_repo(tmp_path)
    manifest_path = root / "k8s/api-deployment.yaml"
    cfg = PARSE_MANIFEST(manifest_path.read_text(encoding="utf-8"), "k8s/api-deployment.yaml")
    old_val = cfg.env["GRUG_DISABLED_BACKENDS"]
    _replace_once(
        manifest_path,
        f'name: GRUG_DISABLED_BACKENDS, value: "{old_val}"',
        'name: GRUG_DISABLED_BACKENDS, value: "synthetic-api-backend"',
    )
    failures = CHECK_REPO(root)
    assert any("GRUG_DISABLED_BACKENDS" in f and "synthetic-api-backend" in f for f in failures), failures


def test_extract_cited_make_targets_handles_flags_and_avoids_backtracking():
    """Make target extraction skips -C/short flags and stays linear on pathological input."""
    doc = (
        "Run `make -C ../.. target-a` or `make -s -k target-b`.\n"
        "```bash\n"
        "make target-c && make -C services/api target-d\n"
        "```\n"
    )
    assert EXTRACT_CITED_MAKE_TARGETS(doc) == {
        "target-a",
        "target-b",
        "target-c",
        "target-d",
    }

    # Regression for CodeQL py/redos alert on repeated '-C -A ' tokens;
    # n=50 would hang exponentially with the old regex.
    pathological = "`make " + "-C -A " * 50 + "!`"
    assert EXTRACT_CITED_MAKE_TARGETS(pathological) == set()


@pytest.mark.parametrize("missing_rel", ("docs/RUNBOOK.md", "k8s/webhook-deployment.yaml"))
def test_reports_missing_required_file_cleanly(tmp_path: Path, missing_rel: str):
    """Missing ops docs or manifests return a clean FAIL message without crashing."""
    root = _copy_minimal_repo(tmp_path)
    (root / missing_rel).unlink()
    failures = CHECK_REPO(root)
    assert any("missing required file" in f and missing_rel in f for f in failures), failures


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('"tiered"', "tiered"),
        ("'5'", "5"),
        ('  "openrouter:paid,poolside,free-pool"  ', "openrouter:paid,poolside,free-pool"),
        ("  'hello world'  ", "hello world"),
        ("  plain-value  ", "plain-value"),
    ],
)
def test_strip_yaml_scalar_strips_matching_quotes_and_whitespace(raw: str, expected: str):
    """Matching single/double quotes are unwrapped and surrounding whitespace trimmed."""
    assert STRIP_YAML_SCALAR(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "tiered",
        "ordinary unquoted text",
        "openrouter:paid,poolside,free-pool",
        "a | b",
        "'foo\"",
        "\"bar'",
        '"',
    ],
)
def test_strip_yaml_scalar_preserves_unquoted_and_mismatched_values(raw: str):
    """Ordinary text, values with pipes/colons/commas, and mismatched quotes pass through unchanged."""
    assert STRIP_YAML_SCALAR(raw) == raw


def test_find_repo_root_discovers_markers_and_rejects_invalid_root(tmp_path: Path):
    """Root discovery locates repo markers upward and raises on directories lacking them."""
    fake_repo = tmp_path / "repo"
    (fake_repo / "Makefile").parent.mkdir(parents=True, exist_ok=True)
    (fake_repo / "Makefile").write_text("all:\n\t@true\n", encoding="utf-8")
    (fake_repo / "k8s").mkdir()
    (fake_repo / "docs").mkdir()
    nested_script = fake_repo / "infra/scripts/attest_ops_docs_sync.py"
    nested_script.parent.mkdir(parents=True)
    nested_script.write_text("# placeholder\n", encoding="utf-8")

    assert FIND_REPO_ROOT(nested_script) == fake_repo.resolve()

    unrelated_git = fake_repo / "nested-other-repo"
    (unrelated_git / ".git").mkdir(parents=True)
    with pytest.raises(RuntimeError, match="Could not locate repository root"):
        FIND_REPO_ROOT(unrelated_git)

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(RuntimeError, match="Could not locate repository root"):
        FIND_REPO_ROOT(empty_dir)


def test_cli_repo_root_argument_validates_markers(tmp_path: Path, capsys):
    """CLI --repo-root accepts a valid repo tree and rejects directories missing markers."""
    valid_root = _copy_minimal_repo(tmp_path / "valid")
    assert MAIN(["--repo-root", str(valid_root)]) == 0
    assert capsys.readouterr().out.startswith("OK:")

    invalid_root = tmp_path / "invalid"
    invalid_root.mkdir()
    assert MAIN(["--repo-root", str(invalid_root)]) == 1
    assert "Invalid --repo-root" in capsys.readouterr().out


def test_cli_reports_missing_makefile_without_traceback(tmp_path: Path, capsys):
    """Deleting Makefile yields a clean FAIL message without an import-time traceback."""
    root = _copy_minimal_repo(tmp_path / "no_makefile")
    (root / ".git").mkdir()
    (root / "Makefile").unlink()
    copied_script = root / "infra/scripts/attest_ops_docs_sync.py"
    copied_script.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ATTESTER, copied_script)

    proc = subprocess.run(
        [sys.executable, str(copied_script)],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert proc.stdout.startswith("FAIL:")
    assert "Traceback" not in proc.stderr

    assert MAIN(["--repo-root", str(root)]) == 1
    out = capsys.readouterr().out
    assert out.startswith("FAIL:")


def test_parse_k8s_manifest_selects_deployment_after_service():
    """Multi-document manifests with a Service before the Deployment parse the Deployment."""
    manifest = (
        "apiVersion: v1\n"
        "kind: Service\n"
        "metadata:\n"
        "  name: grug-webhook\n"
        "spec:\n"
        "  ports:\n"
        "    - port: 80\n"
        "---\n"
        "apiVersion: apps/v1\n"
        "kind: Deployment\n"
        "metadata:\n"
        "  name: grug-webhook\n"
        "spec:\n"
        "  replicas: 2\n"
        "  strategy:\n"
        "    type: RollingUpdate\n"
        "  template:\n"
        "    spec:\n"
        "      containers:\n"
        "        - name: webhook\n"
        "          env:\n"
        '            - {name: GRUG_ELDER_SETTLE_SECONDS, value: "5"}\n'
    )
    cfg = PARSE_MANIFEST(manifest, "k8s/webhook-deployment.yaml")
    assert cfg.replicas == 2
    assert cfg.strategy_type == "RollingUpdate"
    assert cfg.env["GRUG_ELDER_SETTLE_SECONDS"] == "5"


@pytest.mark.parametrize(
    ("manifest_rel", "env_key"),
    [
        ("k8s/consumer-deployment.yaml", "GRUG_RERUN_WORKERS"),
        ("k8s/webhook-deployment.yaml", "GRUG_ELDER_SETTLE_SECONDS"),
    ],
)
def test_reports_missing_single_manifest_env_key(
    tmp_path: Path, manifest_rel: str, env_key: str
):
    """Removing a required single-manifest env key reports a clear manifest-gap failure."""
    root = _copy_minimal_repo(tmp_path)
    manifest_path = root / manifest_rel
    lines = [
        line
        for line in manifest_path.read_text(encoding="utf-8").splitlines(keepends=True)
        if env_key not in line
    ]
    manifest_path.write_text("".join(lines), encoding="utf-8")
    failures = CHECK_REPO(root)
    assert any(
        f"{manifest_rel} is missing {env_key}" in f for f in failures
    ), failures


def test_rejects_single_manifest_review_backend_priority_disagreement(tmp_path: Path):
    """Changing GRUG_REVIEW_BACKEND_PRIORITY in one Elder manifest fails parity."""
    root = _copy_minimal_repo(tmp_path)
    manifest_path = root / "k8s/poller-cronjob.yaml"
    cfg = PARSE_MANIFEST(
        manifest_path.read_text(encoding="utf-8"), "k8s/poller-cronjob.yaml"
    )
    old_val = cfg.env["GRUG_REVIEW_BACKEND_PRIORITY"]
    mutated = "cave" if old_val != "cave" else "cloud"
    _replace_once(
        manifest_path,
        f"name: GRUG_REVIEW_BACKEND_PRIORITY, value: {old_val}",
        f"name: GRUG_REVIEW_BACKEND_PRIORITY, value: {mutated}",
    )
    failures = CHECK_REPO(root)
    assert any("GRUG_REVIEW_BACKEND_PRIORITY" in f for f in failures), failures


@pytest.mark.parametrize("doc_rel", ("docs/RUNBOOK.md", "docs/NETWORK-TOPOLOGY.md"))
def test_rejects_broken_apex_api_drill_url_in_active_section(
    tmp_path: Path, doc_rel: str
):
    """Active grug.lol/api/ URLs fail because Cloudflare Pages defines no /api route."""
    root = _copy_minimal_repo(tmp_path)
    doc = root / doc_rel
    doc.write_text(
        doc.read_text(encoding="utf-8")
        + "\nVerify with `curl -fsS https://grug.lol/api/me`.\n",
        encoding="utf-8",
    )
    failures = CHECK_REPO(root)
    assert any("grug.lol/api/" in f for f in failures), failures


def test_historical_section_allows_archived_apex_api_url(tmp_path: Path):
    """Archived grug.lol/api/ references inside Historical sections are preserved."""
    root = _copy_minimal_repo(tmp_path)
    runbook = root / "docs/RUNBOOK.md"
    runbook.write_text(
        runbook.read_text(encoding="utf-8")
        + "\n### Historical drill note\n\n"
        + "Earlier drills curled https://grug.lol/api/me before the api subdomain split.\n",
        encoding="utf-8",
    )
    assert CHECK_REPO(root) == []


def test_allows_api_subdomain_urls_in_active_section(tmp_path: Path):
    """Valid api.grug.lol endpoints (readyz and /api/v1/*) pass the drill URL check."""
    root = _copy_minimal_repo(tmp_path)
    runbook = root / "docs/RUNBOOK.md"
    runbook.write_text(
        runbook.read_text(encoding="utf-8")
        + "\nProbe `https://api.grug.lol/readyz` and `https://api.grug.lol/api/v1/health`.\n",
        encoding="utf-8",
    )
    assert CHECK_REPO(root) == []


@pytest.mark.parametrize(
    ("mermaid_line", "expected"),
    [
        (
            "    Browser->>DD: DD_RUM.init() -> session open",
            "retired Datadog RUM",
        ),
        (
            "    participant DD as Datadog RUM intake (browser-intake-datadoghq.com)",
            "retired Datadog RUM",
        ),
        (
            '    RUM["DD RUM service:grug-web"]',
            "retired Datadog RUM",
        ),
        (
            "    Web->>Web: npm run build (Vite inlines VITE_DD_RUM_*)",
            "retired Datadog RUM",
        ),
        (
            '    MON["DD Monitors (Pulumi)"]',
            "retired Datadog/Pulumi Monitor",
        ),
        (
            "    MON -. watches kubernetes_state.* .-> API",
            "retired Datadog/Pulumi Monitor",
        ),
    ],
)
def test_rejects_retired_rum_and_monitor_mermaid_nodes(
    tmp_path: Path, mermaid_line: str, expected: str
):
    """Active Mermaid diagrams depicting retired RUM or Pulumi Monitor flows fail."""
    root = _copy_minimal_repo(tmp_path)
    topo = root / "docs/NETWORK-TOPOLOGY.md"
    topo.write_text(
        topo.read_text(encoding="utf-8")
        + f"\n```mermaid\nflowchart LR\n{mermaid_line}\n```\n",
        encoding="utf-8",
    )
    failures = CHECK_REPO(root)
    assert any(expected in f for f in failures), failures


@pytest.mark.parametrize("doc_rel", ("docs/RUNBOOK.md", "docs/NETWORK-TOPOLOGY.md"))
def test_rejects_active_grug_secrets_aws_credential_claim(
    tmp_path: Path, doc_rel: str
):
    """Active claims that grug-secrets carries AWS credentials fail."""
    root = _copy_minimal_repo(tmp_path)
    doc = root / doc_rel
    doc.write_text(
        doc.read_text(encoding="utf-8")
        + "\n| `grug-secrets` | Carries the AWS credential for SSM reads |\n",
        encoding="utf-8",
    )
    failures = CHECK_REPO(root)
    assert any("grug-secrets carries AWS credentials" in f for f in failures), failures


def test_allows_negated_grug_secrets_aws_credential_statement(tmp_path: Path):
    """Explicitly negated grug-secrets statements (never AWS credentials) pass."""
    root = _copy_minimal_repo(tmp_path)
    topo = root / "docs/NETWORK-TOPOLOGY.md"
    topo.write_text(
        topo.read_text(encoding="utf-8")
        + "\n`grug-secrets` holds app config only and never AWS credentials.\n",
        encoding="utf-8",
    )
    assert CHECK_REPO(root) == []


@pytest.mark.parametrize("doc_rel", ("docs/RUNBOOK.md", "docs/NETWORK-TOPOLOGY.md"))
def test_rejects_active_background_thread_elder_claim(
    tmp_path: Path, doc_rel: str
):
    """Active claims that Elder runs on a background thread fail (including wrapped lines)."""
    root = _copy_minimal_repo(tmp_path)
    doc = root / doc_rel
    doc.write_text(
        doc.read_text(encoding="utf-8")
        + "\nThe heavy Elder review is already off-loop on a\nbackground thread (#368).\n",
        encoding="utf-8",
    )
    failures = CHECK_REPO(root)
    assert any("background thread" in f for f in failures), failures


def test_allows_compatibility_only_and_historical_background_thread_notes(
    tmp_path: Path,
):
    """Compatibility-only or Historical notes mentioning Elder background thread pass."""
    root = _copy_minimal_repo(tmp_path)
    runbook = root / "docs/RUNBOOK.md"
    runbook.write_text(
        runbook.read_text(encoding="utf-8")
        + "\nThe Elder background thread is compatibility-only when durable SQS is off.\n"
        + "\n### Historical async notes\n\n"
        + "Elder originally ran on a background thread before SQS.\n",
        encoding="utf-8",
    )
    assert CHECK_REPO(root) == []

