#!/usr/bin/env python3
"""Grounding attester: ops docs stay synced with k8s manifests and Makefile.

Verifies that `docs/RUNBOOK.md` and `docs/NETWORK-TOPOLOGY.md`:
  1. Cite only `make <target>` commands that exist in `Makefile`.
  2. Contain no active retired monitoring CLI commands (`pup ...`), live
     `app.datadoghq.com` URLs, or active retired Datadog RUM / Pulumi Monitor
     Mermaid nodes/edges outside clearly marked historical sections, and do
     not list retired Datadog pillars as `live`.
  3. Contain no active broken apex API drill URLs (`grug.lol/api/`), no active
     `grug-secrets` AWS-credential claims, and no active background-thread
     Elder claims outside historical sections.
  4. Match live `k8s/` manifests (`api-deployment.yaml`,
     `webhook-deployment.yaml`, `consumer-deployment.yaml`,
     `poller-cronjob.yaml`) for replica counts, `grug-consumer` rollout
     strategy, `GRUG_RERUN_WORKERS`, `GRUG_ELDER_SETTLE_SECONDS`,
     `GRUG_REVIEW_BACKEND_PRIORITY`, `GRUG_REVIEW_DEPTH`,
     `GRUG_OPENROUTER_REVIEW_MODEL`, and `GRUG_DISABLED_BACKENDS`.

Pure Python 3.13 stdlib (no third-party dependencies).
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

RUNBOOK_REL = "docs/RUNBOOK.md"
TOPOLOGY_REL = "docs/NETWORK-TOPOLOGY.md"
MAKEFILE_REL = "Makefile"
API_MANIFEST_REL = "k8s/api-deployment.yaml"
WEBHOOK_MANIFEST_REL = "k8s/webhook-deployment.yaml"
CONSUMER_MANIFEST_REL = "k8s/consumer-deployment.yaml"
POLLER_MANIFEST_REL = "k8s/poller-cronjob.yaml"

OPS_DOCS = (RUNBOOK_REL, TOPOLOGY_REL)


def _has_repo_markers(candidate: Path) -> bool:
    return (
        (candidate / MAKEFILE_REL).is_file()
        and (candidate / "k8s").is_dir()
        and (candidate / "docs").is_dir()
    )


def _find_repo_root(start: Path | None = None) -> Path:
    origin = (start or Path(__file__)).resolve()
    search_dir = origin if origin.is_dir() else origin.parent
    for candidate in (search_dir, *search_dir.parents):
        if _has_repo_markers(candidate):
            return candidate
        if (candidate / ".git").exists():
            break
    raise RuntimeError(
        f"Could not locate repository root containing {MAKEFILE_REL}, k8s/, and docs/ "
        f"above {origin}"
    )


_DOC_SEPARATOR_RE = re.compile(r"^---\s*$", re.M)
_WORKLOAD_KIND_RE = re.compile(r"^kind:\s*(?:Deployment|CronJob)\s*$", re.M)

_MAKE_TARGET_DEF_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)\s*:(?!=)", re.M)
_MAKE_CMD_RE = re.compile(r"\bmake[ \t]+")
_MAKE_SHORT_FLAG_RE = re.compile(r"^-[A-Za-z]+$")
_MAKE_TARGET_TOKEN_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)\b")
_FENCED_BLOCK_RE = re.compile(r"```.*?```", re.S)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_HISTORICAL_HEADING_RE = re.compile(r"\bhistorical\b", re.I)
_HISTORICAL_PARA_RE = re.compile(r"^\*\*Historical\b", re.I)

_PUP_CLI_RE = re.compile(
    r"\bpup\s+(?:metrics|monitors|logs|traces|dashboards|events|downtimes)\b"
)
_DD_APP_URL_RE = re.compile(r"app\.datadoghq\.com", re.I)
_LIVE_PILLAR_RE = re.compile(
    r"^\|\s*\*\*(?:APM traces|LLM Observability|Logs)\*\*\s*\|\s*live\s*\|",
    re.I | re.M,
)
_BROKEN_DRILL_URL_RE = re.compile(
    r"(?<![A-Za-z0-9.-])grug\.lol/api/", re.IGNORECASE
)
_MERMAID_FENCE_OPEN_RE = re.compile(r"^\s*```mermaid\b", re.IGNORECASE)
_FENCE_CLOSE_RE = re.compile(r"^\s*```\s*$")
_MERMAID_RETIRED_RUM_RE = re.compile(
    r"\b(?:DD_RUM|browser-intake-datadoghq\.com|DD\s+RUM|VITE_DD_RUM_|Datadog\s+RUM|RUM\s+ids)\b"
    r"|\bRUM\[|-->\s*RUM\b",
    re.IGNORECASE,
)
_MERMAID_RETIRED_MON_RE = re.compile(
    r"\b(?:DD\s+Monitors|Pulumi\s+Monitors)\b|\bMON\[|\bMON\s*-\.",
    re.IGNORECASE,
)
_GRUG_SECRETS_RE = re.compile(r"\bgrug-secrets\b", re.IGNORECASE)
_AWS_CRED_RE = re.compile(r"\b(?:static\s+)?aws\s+credentials?\b", re.IGNORECASE)
_CRED_NEGATION_RE = re.compile(
    r"\b(?:never|no|not|without|refuse|refuses|forbid|forbids)\b", re.IGNORECASE
)
_ELDER_RE = re.compile(r"\belder\b", re.IGNORECASE)
_BG_THREAD_RE = re.compile(r"\bbackground\s+thread\b", re.IGNORECASE)
_COMPAT_QUALIFIER_RE = re.compile(
    r"\b(?:compatibility-only|legacy)\b", re.IGNORECASE
)

_FLOW_ENV_RE = re.compile(
    r"^\s*-\s*\{\s*name:\s*([A-Z0-9_]+)\s*,\s*value:\s*(.+?)\s*\}\s*$"
)
_BLOCK_NAME_RE = re.compile(r"^\s*-\s*name:\s*([A-Z0-9_]+)\s*$")
_BLOCK_VALUE_RE = re.compile(r"^\s*value:\s*(.+?)\s*$")


@dataclass(frozen=True)
class ManifestConfig:
    """Subset of a k8s Deployment or CronJob manifest checked against ops docs."""

    path: str
    replicas: int | None
    strategy_type: str | None
    env: dict[str, str]


def _strip_yaml_scalar(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _parse_strategy(lines: list[str]) -> str | None:
    in_strategy = False
    strategy_indent = 0
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if re.match(r"^\s*strategy:\s*$", line):
            in_strategy = True
            strategy_indent = indent
            continue
        if in_strategy and indent <= strategy_indent:
            in_strategy = False
        if in_strategy:
            match = re.match(r"^\s*type:\s*([A-Za-z0-9_-]+)\s*$", line)
            if match:
                return match.group(1)
    return None


def _parse_env_vars(lines: list[str]) -> dict[str, str]:
    # Assumes single-container workload docs whose env entries are flat name/value pairs.
    env: dict[str, str] = {}
    pending_name: str | None = None
    for line in lines:
        flow_match = _FLOW_ENV_RE.match(line)
        if flow_match:
            env[flow_match.group(1)] = _strip_yaml_scalar(flow_match.group(2))
            pending_name = None
            continue
        name_match = _BLOCK_NAME_RE.match(line)
        if name_match:
            pending_name = name_match.group(1)
            continue
        if pending_name is not None:
            val_match = _BLOCK_VALUE_RE.match(line)
            if val_match:
                env[pending_name] = _strip_yaml_scalar(val_match.group(1))
            pending_name = None
    return env


def _select_workload_doc(text: str) -> str:
    docs = _DOC_SEPARATOR_RE.split(text)
    for doc in docs:
        if _WORKLOAD_KIND_RE.search(doc):
            return doc
    return docs[0]


def parse_k8s_manifest(text: str, rel_path: str) -> ManifestConfig:
    """Parse replicas, strategy.type, and env vars from the Deployment/CronJob doc."""
    primary_doc = _select_workload_doc(text)
    lines = primary_doc.splitlines()
    replicas: int | None = None
    for line in lines:
        match = re.match(r"^\s*replicas:\s*(\d+)\s*$", line)
        if match:
            replicas = int(match.group(1))
            break
    return ManifestConfig(
        path=rel_path,
        replicas=replicas,
        strategy_type=_parse_strategy(lines),
        env=_parse_env_vars(lines),
    )


def extract_makefile_targets(makefile_text: str) -> set[str]:
    """Return all targets defined in Makefile (rule definitions and .PHONY)."""
    targets = {m.group(1) for m in _MAKE_TARGET_DEF_RE.finditer(makefile_text)}
    joined = re.sub(r"\\\n", " ", makefile_text)
    for line in joined.splitlines():
        if line.startswith(".PHONY:"):
            targets.update(line.split(":", 1)[1].split())
    return targets


def _extract_make_targets_from_snippet(snippet: str) -> set[str]:
    targets: set[str] = set()
    for match in _MAKE_CMD_RE.finditer(snippet):
        rest = snippet[match.end() :].split("\n", 1)[0]
        words = rest.split()
        idx = 0
        while idx < len(words):
            word = words[idx]
            if word == "-C":
                idx += 2
                continue
            if _MAKE_SHORT_FLAG_RE.match(word):
                idx += 1
                continue
            target_match = _MAKE_TARGET_TOKEN_RE.match(word)
            if target_match:
                targets.add(target_match.group(1))
            break
    return targets


def extract_cited_make_targets(doc_text: str) -> set[str]:
    """Return all `make <target>` targets cited in code blocks or inline code."""
    targets: set[str] = set()
    for block in _FENCED_BLOCK_RE.finditer(doc_text):
        targets.update(_extract_make_targets_from_snippet(block.group(0)))
    stripped = _FENCED_BLOCK_RE.sub("", doc_text)
    for inline in _INLINE_CODE_RE.finditer(stripped):
        targets.update(_extract_make_targets_from_snippet(inline.group(1)))
    return targets


def active_lines(doc_text: str) -> list[tuple[int, str]]:
    """Return (1-based line_no, text) excluding explicitly historical sections."""
    result: list[tuple[int, str]] = []
    hist_heading_level: int | None = None
    in_hist_para = False
    for idx, line in enumerate(doc_text.splitlines(), start=1):
        heading = _HEADING_RE.match(line)
        if heading:
            level = len(heading.group(1))
            in_hist_para = False
            if hist_heading_level is not None and level <= hist_heading_level:
                hist_heading_level = None
            if _HISTORICAL_HEADING_RE.search(heading.group(2)):
                hist_heading_level = level
                continue
        if hist_heading_level is not None:
            continue
        if _HISTORICAL_PARA_RE.match(line):
            in_hist_para = True
            continue
        if in_hist_para:
            if not line.strip():
                in_hist_para = False
            continue
        result.append((idx, line))
    return result


def _active_mermaid_lines(doc_text: str) -> list[tuple[int, str]]:
    """Return (1-based line_no, text) inside active ```mermaid fenced blocks."""
    result: list[tuple[int, str]] = []
    in_mermaid = False
    for line_no, line in active_lines(doc_text):
        if not in_mermaid and _MERMAID_FENCE_OPEN_RE.match(line):
            in_mermaid = True
            continue
        if in_mermaid and _FENCE_CLOSE_RE.match(line):
            in_mermaid = False
            continue
        if in_mermaid:
            result.append((line_no, line))
    return result


def _active_paragraphs(doc_text: str) -> list[tuple[int, str]]:
    """Group active lines into paragraphs, splitting on blanks and table rows."""
    paragraphs: list[tuple[int, str]] = []
    start_no = 0
    buf: list[str] = []
    for line_no, line in active_lines(doc_text):
        stripped = line.strip()
        if not stripped or stripped.startswith(("|", "#")):
            if buf:
                paragraphs.append((start_no, " ".join(buf)))
                buf = []
            if stripped.startswith("|"):
                paragraphs.append((line_no, stripped))
            continue
        if not buf:
            start_no = line_no
        buf.append(stripped)
    if buf:
        paragraphs.append((start_no, " ".join(buf)))
    return paragraphs


def _check_broken_drill_urls(docs: dict[str, str]) -> list[str]:
    failures: list[str] = []
    for rel, text in docs.items():
        for line_no, line in active_lines(text):
            if _BROKEN_DRILL_URL_RE.search(line):
                failures.append(
                    f"FAIL: {rel}:{line_no} references broken apex API URL "
                    f"'grug.lol/api/' (use api.grug.lol): {line.strip()}"
                )
    return failures


def _check_retired_mermaid_observability(docs: dict[str, str]) -> list[str]:
    failures: list[str] = []
    for rel, text in docs.items():
        for line_no, line in _active_mermaid_lines(text):
            if _MERMAID_RETIRED_RUM_RE.search(line):
                failures.append(
                    f"FAIL: {rel}:{line_no} Mermaid diagram depicts retired "
                    f"Datadog RUM flow: {line.strip()}"
                )
            if _MERMAID_RETIRED_MON_RE.search(line):
                failures.append(
                    f"FAIL: {rel}:{line_no} Mermaid diagram depicts retired "
                    f"Datadog/Pulumi Monitor flow: {line.strip()}"
                )
    return failures


def _claims_grug_secrets_holds_aws_creds(text: str) -> bool:
    if not _GRUG_SECRETS_RE.search(text):
        return False
    for match in _AWS_CRED_RE.finditer(text):
        prefix = text[max(0, match.start() - 32) : match.start()]
        if not _CRED_NEGATION_RE.search(prefix):
            return True
    return False


def _check_grug_secrets_credential_claims(docs: dict[str, str]) -> list[str]:
    failures: list[str] = []
    for rel, text in docs.items():
        for line_no, para in _active_paragraphs(text):
            if _claims_grug_secrets_holds_aws_creds(para):
                failures.append(
                    f"FAIL: {rel}:{line_no} claims grug-secrets carries AWS "
                    f"credentials (grug-secrets is app config only): {para[:120]}"
                )
    return failures


def _check_background_thread_elder_claims(docs: dict[str, str]) -> list[str]:
    failures: list[str] = []
    for rel, text in docs.items():
        for line_no, para in _active_paragraphs(text):
            if (
                _ELDER_RE.search(para)
                and _BG_THREAD_RE.search(para)
                and not _COMPAT_QUALIFIER_RE.search(para)
            ):
                failures.append(
                    f"FAIL: {rel}:{line_no} claims Elder runs on a background "
                    f"thread outside a historical/compatibility note: {para[:120]}"
                )
    return failures


def _check_make_targets(
    docs: dict[str, str], makefile_targets: set[str]
) -> list[str]:
    failures: list[str] = []
    for rel, text in docs.items():
        for target in sorted(extract_cited_make_targets(text) - makefile_targets):
            failures.append(
                f"FAIL: {rel} cites undefined Makefile target 'make {target}'"
            )
    return failures


def _check_retired_monitoring(docs: dict[str, str]) -> list[str]:
    failures: list[str] = []
    for rel, text in docs.items():
        for line_no, line in active_lines(text):
            if _PUP_CLI_RE.search(line):
                failures.append(
                    f"FAIL: {rel}:{line_no} contains retired monitoring CLI "
                    f"command: {line.strip()}"
                )
            if _DD_APP_URL_RE.search(line):
                failures.append(
                    f"FAIL: {rel}:{line_no} contains live Datadog URL outside "
                    f"a historical section: {line.strip()}"
                )
    topology = docs[TOPOLOGY_REL]
    if _LIVE_PILLAR_RE.search(topology):
        failures.append(
            f"FAIL: {TOPOLOGY_REL} still marks a retired Datadog pillar as 'live'"
        )
    return failures


def _check_replicas_and_strategy(
    docs: dict[str, str], manifests: dict[str, ManifestConfig]
) -> list[str]:
    failures: list[str] = []
    topology = docs[TOPOLOGY_REL]
    for name, rel in (
        ("grug-api", API_MANIFEST_REL),
        ("grug-webhook", WEBHOOK_MANIFEST_REL),
        ("grug-consumer", CONSUMER_MANIFEST_REL),
    ):
        expected = manifests[rel].replicas
        pattern = re.compile(
            rf"^\|\s*`{re.escape(name)}`\s*\|\s*Deployment\s*\((\d+)\s+replica",
            re.M,
        )
        match = pattern.search(topology)
        if not match:
            failures.append(
                f"FAIL: {TOPOLOGY_REL} missing Deployment replica row for {name}"
            )
        elif int(match.group(1)) != expected:
            failures.append(
                f"FAIL: {TOPOLOGY_REL} documents {name} replicas={match.group(1)}, "
                f"expected {expected} from {rel}"
            )

    strategy = manifests[CONSUMER_MANIFEST_REL].strategy_type
    if strategy:
        row_re = re.compile(r"^\|\s*`grug-consumer`\s*\|([^|\n]+)\|", re.M)
        row_match = row_re.search(topology)
        if not row_match or strategy not in row_match.group(1):
            failures.append(
                f"FAIL: {TOPOLOGY_REL} grug-consumer row does not match "
                f"strategy '{strategy}' from {CONSUMER_MANIFEST_REL}"
            )
        runbook_active = "\n".join(line for _, line in active_lines(docs[RUNBOOK_REL]))
        if strategy != "Recreate" and re.search(
            r"consumer\s*\(Recreate|strategy\s+Recreate", runbook_active
        ):
            failures.append(
                f"FAIL: {RUNBOOK_REL} still describes grug-consumer as Recreate, "
                f"expected '{strategy}' from {CONSUMER_MANIFEST_REL}"
            )
    return failures


def _check_exact_env_var(
    docs: dict[str, str],
    key: str,
    expected: str,
    source_manifest: str,
) -> list[str]:
    failures: list[str] = []
    token_re = re.compile(rf"\b{re.escape(key)}=([^\s`,;)'\"]+)")
    for rel, text in docs.items():
        active_text = "\n".join(line for _, line in active_lines(text))
        found = token_re.findall(active_text)
        if expected not in found:
            failures.append(
                f"FAIL: {rel} does not document {key}={expected} "
                f"(from {source_manifest})"
            )
        wrong = sorted({val for val in found if val != expected})
        if wrong:
            failures.append(
                f"FAIL: {rel} documents stale {key}={wrong} "
                f"(expected {expected} from {source_manifest})"
            )
    return failures


def _check_settle_seconds(
    docs: dict[str, str], webhook: ManifestConfig
) -> list[str]:
    expected = webhook.env.get("GRUG_ELDER_SETTLE_SECONDS", "")
    if not expected:
        return [f"FAIL: {webhook.path} is missing GRUG_ELDER_SETTLE_SECONDS"]
    failures = _check_exact_env_var(
        docs, "GRUG_ELDER_SETTLE_SECONDS", expected, webhook.path
    )
    settle_re = re.compile(r"\bsettle_seconds=(\d+)\b")
    for rel, text in docs.items():
        active_text = "\n".join(line for _, line in active_lines(text))
        wrong = sorted({v for v in settle_re.findall(active_text) if v != expected})
        if wrong:
            failures.append(
                f"FAIL: {rel} documents stale settle_seconds={wrong} "
                f"(expected {expected} from {webhook.path})"
            )
    return failures


def _check_elder_shared_env(
    docs: dict[str, str], manifests: dict[str, ManifestConfig]
) -> list[str]:
    failures: list[str] = []
    elder_rels = (WEBHOOK_MANIFEST_REL, CONSUMER_MANIFEST_REL, POLLER_MANIFEST_REL)
    for key in (
        "GRUG_REVIEW_BACKEND_PRIORITY",
        "GRUG_REVIEW_DEPTH",
        "GRUG_OPENROUTER_REVIEW_MODEL",
        "GRUG_DISABLED_BACKENDS",
    ):
        values = {rel: manifests[rel].env.get(key, "") for rel in elder_rels}
        unique = set(values.values())
        if len(unique) != 1 or "" in unique:
            failures.append(
                f"FAIL: Elder manifests disagree on {key}: {values}"
            )
            continue
        expected = next(iter(unique))
        if key in ("GRUG_REVIEW_BACKEND_PRIORITY", "GRUG_OPENROUTER_REVIEW_MODEL"):
            failures.extend(
                _check_exact_env_var(docs, key, expected, WEBHOOK_MANIFEST_REL)
            )
        elif key == "GRUG_REVIEW_DEPTH":
            failures.extend(_check_review_depth(docs, expected))
        else:
            api_val = manifests[API_MANIFEST_REL].env.get(key, "")
            failures.extend(_check_disabled_backends(docs, expected, api_val))
    return failures


def _check_review_depth(docs: dict[str, str], expected: str) -> list[str]:
    failures: list[str] = []
    token_re = re.compile(r"\bGRUG_REVIEW_DEPTH=([^\s`,;)'\"]+)")
    for rel, text in docs.items():
        active_text = "\n".join(line for _, line in active_lines(text))
        found = token_re.findall(active_text)
        if expected not in found:
            failures.append(
                f"FAIL: {rel} does not document GRUG_REVIEW_DEPTH={expected}"
            )
    topo_active = "\n".join(line for _, line in active_lines(docs[TOPOLOGY_REL]))
    wrong = sorted({v for v in token_re.findall(topo_active) if v != expected})
    if wrong:
        failures.append(
            f"FAIL: {TOPOLOGY_REL} documents stale GRUG_REVIEW_DEPTH={wrong} "
            f"(expected {expected})"
        )
    return failures


def _check_disabled_backends(
    docs: dict[str, str], elder_expected: str, api_expected: str
) -> list[str]:
    failures: list[str] = []
    allowed = {elder_expected, api_expected}
    token_re = re.compile(r"\bGRUG_DISABLED_BACKENDS=([^\s`;)'\"]+)")
    for rel, text in docs.items():
        active_text = "\n".join(line for _, line in active_lines(text))
        found = token_re.findall(active_text)
        if elder_expected not in found:
            failures.append(
                f"FAIL: {rel} does not document Elder "
                f"GRUG_DISABLED_BACKENDS={elder_expected}"
            )
        if api_expected and api_expected not in found:
            failures.append(
                f"FAIL: {rel} does not document API "
                f"GRUG_DISABLED_BACKENDS={api_expected}"
            )
        wrong = sorted({v for v in found if v not in allowed})
        if wrong:
            failures.append(
                f"FAIL: {rel} documents stale GRUG_DISABLED_BACKENDS={wrong} "
                f"(expected one of {sorted(allowed)})"
            )
    return failures


_REQUIRED_MANIFESTS = (
    API_MANIFEST_REL,
    WEBHOOK_MANIFEST_REL,
    CONSUMER_MANIFEST_REL,
    POLLER_MANIFEST_REL,
)


def _read_required_files(
    root: Path, rels: tuple[str, ...]
) -> tuple[dict[str, str], list[str]]:
    contents: dict[str, str] = {}
    missing: list[str] = []
    for rel in rels:
        path = root / rel
        if not path.is_file():
            missing.append(f"FAIL: missing required file: {rel}")
            continue
        contents[rel] = path.read_text(encoding="utf-8")
    return contents, missing


def check_repo(root: Path | None = None) -> list[str]:
    """Run all ops-docs sync checks against `root` and return failure messages."""
    resolved_root = _find_repo_root() if root is None else root
    required = (*OPS_DOCS, MAKEFILE_REL, *_REQUIRED_MANIFESTS)
    files, missing = _read_required_files(resolved_root, required)
    if missing:
        return missing

    docs = {rel: files[rel] for rel in OPS_DOCS}
    makefile_targets = extract_makefile_targets(files[MAKEFILE_REL])
    manifests = {
        rel: parse_k8s_manifest(files[rel], rel) for rel in _REQUIRED_MANIFESTS
    }

    failures: list[str] = []
    failures.extend(_check_make_targets(docs, makefile_targets))
    failures.extend(_check_retired_monitoring(docs))
    failures.extend(_check_broken_drill_urls(docs))
    failures.extend(_check_retired_mermaid_observability(docs))
    failures.extend(_check_grug_secrets_credential_claims(docs))
    failures.extend(_check_background_thread_elder_claims(docs))
    failures.extend(_check_replicas_and_strategy(docs, manifests))
    rerun_workers = manifests[CONSUMER_MANIFEST_REL].env.get("GRUG_RERUN_WORKERS", "")
    if not rerun_workers:
        failures.append(
            f"FAIL: {CONSUMER_MANIFEST_REL} is missing GRUG_RERUN_WORKERS"
        )
    else:
        failures.extend(
            _check_exact_env_var(
                docs,
                "GRUG_RERUN_WORKERS",
                rerun_workers,
                CONSUMER_MANIFEST_REL,
            )
        )
    failures.extend(_check_settle_seconds(docs, manifests[WEBHOOK_MANIFEST_REL]))
    failures.extend(_check_elder_shared_env(docs, manifests))
    return failures


def _resolve_repo_root(raw_root: str | None) -> Path:
    if raw_root is None:
        return _find_repo_root()
    candidate = Path(raw_root).resolve()
    if not candidate.is_dir() or not _has_repo_markers(candidate):
        raise ValueError(
            f"Invalid --repo-root {candidate}: expected a directory containing "
            f"{MAKEFILE_REL}, k8s/, and docs/"
        )
    return candidate


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: verify ops docs stay synced with manifests and Makefile."""
    parser = argparse.ArgumentParser(
        description="Verify ops docs stay synced with Makefile and live k8s manifests."
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Optional path to the repository root (defaults to marker-based discovery).",
    )
    args = parser.parse_args(argv)
    try:
        root = _resolve_repo_root(args.repo_root)
    except (RuntimeError, ValueError) as exc:
        print(f"FAIL: {exc}")
        return 1

    failures = check_repo(root)
    if failures:
        print("\n".join(failures))
        return 1
    print(
        "OK: ops docs synced with Makefile and live k8s manifests "
        "(zero undefined make targets, zero retired monitoring commands/URLs)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
