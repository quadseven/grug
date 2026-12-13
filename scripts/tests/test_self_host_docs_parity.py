"""CI parity checks between self-host setup docs and repo sources.

Keeps `docs/SELF_HOST.md` and `docs/HITL_PREREQUISITES.md` in sync with
`Makefile`, `infra/pulumi/__main__.py`, `infra/cloudflare/deploy.sh`,
`infra/cloudflare/pages-bootstrap.sh`, `.github/workflows/deploy.k8s.yml`, and
`.github/workflows/web.deploy.yml` so fresh self-host installs do not break
on drifted targets, dead file paths, undocumented SSM reads, or incomplete
Cloudflare API token scopes.

Runs completely offline (no AWS, Cloudflare, or database network calls).
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_MAKEFILE = _ROOT / "Makefile"
_SELF_HOST_DOC = _ROOT / "docs" / "SELF_HOST.md"
_HITL_DOC = _ROOT / "docs" / "HITL_PREREQUISITES.md"
_CF_DEPLOY_SH = _ROOT / "infra" / "cloudflare" / "deploy.sh"
_CF_PAGES_BOOTSTRAP_SH = _ROOT / "infra" / "cloudflare" / "pages-bootstrap.sh"

_SSM_SOURCE_FILES = (
    "infra/pulumi/__main__.py",
    "infra/cloudflare/deploy.sh",
    "infra/cloudflare/pages-bootstrap.sh",
    ".github/workflows/deploy.k8s.yml",
    ".github/workflows/web.deploy.yml",
)

# Explicit allowlists for intentional illustrative placeholders or out-of-band
# parameters (keep empty unless a concrete documented exception is needed).
_REPO_PATH_ALLOWLIST: frozenset[str] = frozenset()
_SSM_PARAM_ALLOWLIST: frozenset[str] = frozenset()

_MAKE_TARGET_DEF_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)\s*:(?!=)", re.M)
_MAKE_INVOCATION_RE = re.compile(r"\bmake\s+(?:-[A-Za-z]+\s+)*([A-Za-z0-9][A-Za-z0-9_.-]*)\b")
_FENCED_BLOCK_RE = re.compile(r"```.*?```", re.S)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")

_SSM_GET_PARAM_RE = re.compile(
    r"aws\s+ssm\s+get-parameter\b[^;\n|&]*?--name\s+['\"]?(/[A-Za-z0-9_./-]+)['\"]?"
)
_SSM_GET_HELPER_RE = re.compile(r"\bget\s+(/[A-Za-z0-9_./-]+)")
_DEPLOY_ONE_OVERRIDE_RE = re.compile(
    r'deploy_one\s+"[^"]+"\s+"[^"]+"\s+"[^"]+"\s+"(/[A-Za-z0-9_./-]+)"'
)

needs_make = pytest.mark.skipif(shutil.which("make") is None, reason="make required")


def _extract_makefile_targets(makefile_text: str) -> set[str]:
    return {m.group(1) for m in _MAKE_TARGET_DEF_RE.finditer(makefile_text)}


def _extract_phony_targets(makefile_text: str) -> set[str]:
    joined = re.sub(r"\\\n", " ", makefile_text)
    targets: set[str] = set()
    for line in joined.splitlines():
        if line.startswith(".PHONY:"):
            targets.update(line.split(":", 1)[1].split())
    return targets


def _extract_cited_make_targets(doc_text: str) -> set[str]:
    targets: set[str] = set()
    for block in _FENCED_BLOCK_RE.finditer(doc_text):
        for match in _MAKE_INVOCATION_RE.finditer(block.group(0)):
            targets.add(match.group(1))
    stripped = _FENCED_BLOCK_RE.sub("", doc_text)
    for inline in _INLINE_CODE_RE.finditer(stripped):
        for match in _MAKE_INVOCATION_RE.finditer(inline.group(1)):
            targets.add(match.group(1))
    return targets


def _find_missing_make_targets(doc_text: str, makefile_text: str) -> set[str]:
    return _extract_cited_make_targets(doc_text) - _extract_makefile_targets(makefile_text)


def _repo_top_level_entries(root: Path) -> set[str]:
    return {p.name for p in root.iterdir()}


def _extract_repo_paths(doc_text: str, top_level: set[str]) -> set[str]:
    stripped = _FENCED_BLOCK_RE.sub("", doc_text)
    paths: set[str] = set()
    for match in _INLINE_CODE_RE.finditer(stripped):
        token = match.group(1).strip()
        if not token or any(ch.isspace() for ch in token):
            continue
        if token.startswith("/") or "://" in token or "<" in token or ">" in token:
            continue
        if "/" not in token:
            continue
        first = token.split("/", 1)[0]
        if first in top_level:
            paths.add(token)
    return paths


def _path_exists_on_disk(root: Path, rel_path: str) -> bool:
    if "*" in rel_path:
        return any(root.glob(rel_path))
    return (root / rel_path).exists()


def _find_missing_repo_paths(
    doc_text: str,
    root: Path,
    allowlist: frozenset[str] = _REPO_PATH_ALLOWLIST,
) -> set[str]:
    top_level = _repo_top_level_entries(root)
    cited = _extract_repo_paths(doc_text, top_level)
    return {p for p in cited if p not in allowlist and not _path_exists_on_disk(root, p)}


def _const_str(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _extract_get_parameter_read(kw: dict[str, ast.expr]) -> set[str]:
    name = _const_str(kw.get("name"))
    if name and name.startswith("/"):
        return {name}
    return set()


def _extract_reference_existing_reads(kw: dict[str, ast.expr]) -> set[str]:
    prefix = _const_str(kw.get("name_prefix"))
    param_list = kw.get("parameters")
    if not prefix or not prefix.startswith("/") or not isinstance(param_list, (ast.List, ast.Tuple)):
        return set()
    base = prefix.rstrip("/")
    items = (_const_str(elt) for elt in param_list.elts)
    return {f"{base}/{item}" for item in items if item}


def _extract_ssm_reads_from_call(node: ast.Call) -> set[str]:
    if not isinstance(node.func, ast.Attribute):
        return set()
    attr = node.func.attr
    if attr not in ("get_parameter", "reference_existing"):
        return set()
    kw = {k.arg: k.value for k in node.keywords if k.arg is not None}
    if attr == "get_parameter":
        return _extract_get_parameter_read(kw)
    return _extract_reference_existing_reads(kw)


def _extract_ssm_reads_from_python(text: str) -> set[str]:
    tree = ast.parse(text)
    params: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            params.update(_extract_ssm_reads_from_call(node))
    return params


def _extract_ssm_reads_from_shell_or_yaml(text: str) -> set[str]:
    uncommented = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )
    joined = re.sub(r"\\\n\s*", " ", uncommented)
    params: set[str] = set()
    for rx in (_SSM_GET_PARAM_RE, _SSM_GET_HELPER_RE, _DEPLOY_ONE_OVERRIDE_RE):
        params.update(m.group(1) for m in rx.finditer(joined))
    return params


def _extract_ssm_reads(rel_path: str, text: str) -> set[str]:
    if rel_path.endswith(".py"):
        return _extract_ssm_reads_from_python(text)
    return _extract_ssm_reads_from_shell_or_yaml(text)


def _find_undocumented_ssm_reads(
    sources: dict[str, str],
    doc_text: str,
    allowlist: frozenset[str] = _SSM_PARAM_ALLOWLIST,
) -> dict[str, list[str]]:
    missing: dict[str, list[str]] = {}
    for rel_path, text in sources.items():
        reads = _extract_ssm_reads(rel_path, text)
        undocumented = sorted(p for p in reads if p not in allowlist and p not in doc_text)
        if undocumented:
            missing[rel_path] = undocumented
    return missing


def _normalize_scope(scope: str) -> str:
    return re.sub(r"\s*:\s*", ":", " ".join(scope.split()))


def _extract_cf_scopes_from_deploy_sh(text: str) -> set[str]:
    lines = text.splitlines()
    block: list[str] = []
    collecting = False
    for line in lines:
        if "/grug/cloudflare-api-token" in line and line.lstrip().startswith("#"):
            collecting = True
            block.append(line.split("(", 1)[1] if "(" in line else "")
            continue
        if collecting:
            stripped = line.lstrip()
            if not stripped.startswith("#") or stripped.startswith("#   - SSM"):
                break
            block.append(stripped.lstrip("#").strip())
    joined = " ".join(block)
    # Remove nested parenthetical explanations like "(for the ... binding)"
    joined = re.sub(r"\([^)]*\)", "", joined).rstrip(")")
    return {
        _normalize_scope(part)
        for part in joined.split("+")
        if part.strip() and ":" in part
    }


def _extract_cf_scopes_from_pages_bootstrap_sh(text: str) -> set[str]:
    scopes: set[str] = set()
    in_list = False
    for line in text.splitlines():
        if "The /grug/cloudflare-api-token must have:" in line:
            in_list = True
            continue
        if in_list:
            stripped = line.strip()
            if not stripped.startswith("- "):
                break
            entry = stripped[2:].split("←", 1)[0].strip()
            parts = [p.strip() for p in entry.split("→")]
            if len(parts) != 3:
                continue
            subject, resource, action = parts
            if subject == "Zone" and resource == "Cache Purge":
                scopes.add("Zone:Cache Purge")
            elif subject == "Zone":
                scopes.add(f"Zone:{resource}:{action}")
            elif subject == "User" and resource == "Memberships":
                scopes.add(f"User Memberships:{action}")
            else:
                scopes.add(f"{resource}:{action}")
    return {_normalize_scope(s) for s in scopes}


def _extract_required_cf_scopes(deploy_sh: str, pages_bootstrap_sh: str) -> set[str]:
    return _extract_cf_scopes_from_deploy_sh(deploy_sh) | _extract_cf_scopes_from_pages_bootstrap_sh(
        pages_bootstrap_sh
    )


def _find_missing_cf_scopes(required_scopes: set[str], doc_text: str) -> set[str]:
    normalized_doc = _normalize_scope(doc_text)
    return {s for s in required_scopes if _normalize_scope(s) not in normalized_doc}


def test_self_host_make_targets_exist_in_makefile():
    """Every `make <target>` cited in docs/SELF_HOST.md must exist in Makefile."""
    doc_text = _SELF_HOST_DOC.read_text(encoding="utf-8")
    makefile_text = _MAKEFILE.read_text(encoding="utf-8")
    cited = _extract_cited_make_targets(doc_text)
    assert "seed-admin" in cited, "docs/SELF_HOST.md should cite `make seed-admin`"
    missing = _find_missing_make_targets(doc_text, makefile_text)
    assert not missing, f"Makefile missing target(s) cited in docs/SELF_HOST.md: {sorted(missing)}"
    assert "seed-admin" in _extract_phony_targets(makefile_text), "seed-admin must be in .PHONY"


def test_make_target_parity_catches_missing_target():
    """Mutation test: removing a cited target from Makefile must fail parity."""
    doc_text = _SELF_HOST_DOC.read_text(encoding="utf-8")
    makefile_text = _MAKEFILE.read_text(encoding="utf-8")
    mutated = re.sub(r"^seed-admin:.*$", "", makefile_text, flags=re.M)
    assert "seed-admin" in _find_missing_make_targets(doc_text, mutated)


def test_setup_docs_backticked_repo_paths_exist():
    """Every backticked repo path in docs/SELF_HOST.md and docs/HITL_PREREQUISITES.md must exist."""
    for doc in (_SELF_HOST_DOC, _HITL_DOC):
        text = doc.read_text(encoding="utf-8")
        missing = _find_missing_repo_paths(text, _ROOT)
        assert not missing, f"{doc.relative_to(_ROOT)} cites nonexistent path(s): {sorted(missing)}"
    assert "services/_shared/adapters/pg_base.py" in _SELF_HOST_DOC.read_text(encoding="utf-8")


def test_repo_path_parity_catches_broken_path():
    """Mutation test: injecting a nonexistent repo path must fail parity."""
    doc_text = _SELF_HOST_DOC.read_text(encoding="utf-8")
    mutated = doc_text + "\nBroken path: `services/{api,webhook}/adapters/pg_base.py`.\n"
    assert "services/{api,webhook}/adapters/pg_base.py" in _find_missing_repo_paths(mutated, _ROOT)


def test_ssm_parameter_reads_are_documented_in_self_host():
    """Every SSM parameter read in Pulumi, Cloudflare scripts, and deploy workflows must appear in docs/SELF_HOST.md."""
    sources = {rel: (_ROOT / rel).read_text(encoding="utf-8") for rel in _SSM_SOURCE_FILES}
    doc_text = _SELF_HOST_DOC.read_text(encoding="utf-8")
    all_reads = set().union(*(_extract_ssm_reads(rel, txt) for rel, txt in sources.items()))
    assert all_reads, "expected SSM parameter reads from deploy sources"
    missing = _find_undocumented_ssm_reads(sources, doc_text)
    assert not missing, f"SSM parameter reads missing from docs/SELF_HOST.md: {missing}"


def test_ssm_parity_catches_undocumented_parameter():
    """Mutation test: dropping a read SSM parameter from docs/SELF_HOST.md must fail parity."""
    sources = {rel: (_ROOT / rel).read_text(encoding="utf-8") for rel in _SSM_SOURCE_FILES}
    doc_text = _SELF_HOST_DOC.read_text(encoding="utf-8")
    mutated_doc = doc_text.replace("/grug/cloudflare-zone-id", "/grug/removed-param")
    missing = _find_undocumented_ssm_reads(sources, mutated_doc)
    assert ".github/workflows/web.deploy.yml" in missing
    assert "/grug/cloudflare-zone-id" in missing[".github/workflows/web.deploy.yml"]


def test_cloudflare_token_scopes_are_documented_in_both_guides():
    """Every Cloudflare API token scope listed in deploy.sh and pages-bootstrap.sh must appear in both setup guides."""
    required_scopes = _extract_required_cf_scopes(
        _CF_DEPLOY_SH.read_text(encoding="utf-8"),
        _CF_PAGES_BOOTSTRAP_SH.read_text(encoding="utf-8"),
    )
    assert required_scopes, "expected Cloudflare token scopes from cloudflare scripts"
    for doc in (_SELF_HOST_DOC, _HITL_DOC):
        missing = _find_missing_cf_scopes(required_scopes, doc.read_text(encoding="utf-8"))
        assert not missing, f"{doc.relative_to(_ROOT)} missing Cloudflare scope(s): {sorted(missing)}"


def test_cloudflare_scope_parity_catches_dropped_scope():
    """Mutation test: removing a required Cloudflare scope from a guide must fail parity."""
    required_scopes = _extract_required_cf_scopes(
        _CF_DEPLOY_SH.read_text(encoding="utf-8"),
        _CF_PAGES_BOOTSTRAP_SH.read_text(encoding="utf-8"),
    )
    mutated = _HITL_DOC.read_text(encoding="utf-8").replace("Workers Secrets:Edit", "")
    assert "Workers Secrets:Edit" in _find_missing_cf_scopes(required_scopes, mutated)


def test_seed_admin_target_defaults_are_empty_for_fork_safety():
    """Makefile must keep admin seed variables empty by default (fork-safety rule in Makefile)."""
    makefile_text = _MAKEFILE.read_text(encoding="utf-8")
    for var in ("GRUG_ADMIN_USER_ID", "GRUG_ADMIN_LOGIN", "GRUG_ADMIN_INSTALL_ID", "GRUG_DATABASE_URL"):
        match = re.search(rf"^{var}\s*\?=(.*)$", makefile_text, re.M)
        assert match is not None, f"{var} ?= missing from Makefile"
        assert match.group(1).strip() == "", f"{var} must have an empty default for fork-safety"


def test_rebuild_delegates_to_seed_admin():
    """Makefile `rebuild` target must delegate admin seeding to `$(MAKE) seed-admin`."""
    makefile_text = _MAKEFILE.read_text(encoding="utf-8")
    rebuild_match = re.search(r"^rebuild:.*?(?=^\S|\Z)", makefile_text, re.M | re.S)
    assert rebuild_match is not None
    recipe = rebuild_match.group(0)
    assert "$(MAKE) seed-admin" in recipe
    assert "infra/scripts/seed-admin.py" not in recipe


@needs_make
def test_seed_admin_exits_2_when_database_url_unset():
    """Running `make seed-admin` without GRUG_DATABASE_URL must exit with code 2."""
    make_bin = shutil.which("make")
    assert make_bin is not None
    env = {k: v for k, v in os.environ.items() if not k.startswith("GRUG_")}
    env["GRUG_ADMIN_USER_ID"] = "12345"
    env["GRUG_ADMIN_LOGIN"] = "tester"
    result = subprocess.run(  # noqa: S603 - fixed local make invocation with validated binary path
        [make_bin, "seed-admin"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=_ROOT,
        check=False,
    )
    assert result.returncode == 2
    assert "GRUG_DATABASE_URL" in result.stderr


@needs_make
def test_seed_admin_dry_run_wires_script_and_optional_install_id():
    """`make -n seed-admin` invokes infra/scripts/seed-admin.py and passes --install-id only when set."""
    make_bin = shutil.which("make")
    assert make_bin is not None
    base_env = {k: v for k, v in os.environ.items() if not k.startswith("GRUG_")}
    base_env.update(
        {
            "GRUG_DATABASE_URL": "postgresql://user:pass@example.invalid:5432/grug",
            "GRUG_ADMIN_USER_ID": "12345",
            "GRUG_ADMIN_LOGIN": "tester",
        }
    )
    without_install = subprocess.run(  # noqa: S603 - fixed local make dry-run with validated binary path
        [make_bin, "-n", "seed-admin"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=base_env,
        cwd=_ROOT,
        check=False,
    )
    assert without_install.returncode == 0
    assert "infra/scripts/seed-admin.py" in without_install.stdout
    assert "--install-id" not in without_install.stdout

    with_install = subprocess.run(  # noqa: S603 - fixed local make dry-run with validated binary path
        [make_bin, "-n", "seed-admin"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**base_env, "GRUG_ADMIN_INSTALL_ID": "67890"},
        cwd=_ROOT,
        check=False,
    )
    assert with_install.returncode == 0
    assert "infra/scripts/seed-admin.py" in with_install.stdout
    assert '--install-id "67890"' in with_install.stdout
