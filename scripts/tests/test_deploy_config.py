"""Deployment-specific values come from one place (#1635).

The AWS region and the public domain are read by scripts/deploy_config.sh
(a GRUG_AWS_REGION / GRUG_DOMAIN variable, else the Pulumi stack file), and
the App bot allowlist is a ConfigMap entry. These tests pin that the deploy
workflows, scripts, Makefile and manifests read them instead of carrying
literals, so a stranger's fork deploys with its own values.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "deploy_config.sh"
_WORKFLOWS = _ROOT / ".github" / "workflows"
_DEPLOY_WORKFLOWS = (
    "deploy.k8s.yml",
    "iac.deploy.yml",
    "preview.yml",
    "web.deploy.yml",
    "grugthink.deploy.yml",
)

needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")


def _run(key: str, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    full = {k: v for k, v in os.environ.items() if not k.startswith("GRUG_")}
    full.update(env or {})
    return subprocess.run(
        [shutil.which("bash"), _SCRIPT, key, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=full,
        cwd=_ROOT,
    )


def _stack_file(tmp_path: Path, region: str = "eu-west-1", domain: str = "grug.example.test") -> Path:
    f = tmp_path / "Pulumi.test.yaml"
    f.write_text(f"config:\n  aws:region: {region}\n  grug:domain: {domain}\n")
    return f


@needs_bash
def test_reads_region_and_domain_from_the_stack_file(tmp_path):
    env = {"GRUG_PULUMI_STACK_FILE": _stack_file(tmp_path).as_posix()}
    assert _run("region", env=env).stdout.strip() == "eu-west-1"
    assert _run("domain", env=env).stdout.strip() == "grug.example.test"


@needs_bash
def test_environment_variable_overrides_the_stack_file(tmp_path):
    env = {
        "GRUG_PULUMI_STACK_FILE": _stack_file(tmp_path).as_posix(),
        "GRUG_AWS_REGION": "ap-south-1",
        "GRUG_DOMAIN": "mine.example.org",
    }
    assert _run("region", env=env).stdout.strip() == "ap-south-1"
    assert _run("domain", env=env).stdout.strip() == "mine.example.org"


@needs_bash
def test_missing_value_fails_loudly(tmp_path):
    empty = tmp_path / "Pulumi.empty.yaml"
    empty.write_text("config: {}\n")
    r = _run("domain", env={"GRUG_PULUMI_STACK_FILE": empty.as_posix()})
    assert r.returncode == 1 and r.stdout == ""


@needs_bash
@pytest.mark.parametrize("bad", ["a;b", "x y", "$(id)", "a/b", "-bad", "quote\"d"])
def test_value_that_is_not_a_plain_token_is_rejected(bad):
    r = _run("domain", env={"GRUG_DOMAIN": bad})
    assert r.returncode == 1 and r.stdout == ""


@needs_bash
def test_unknown_key_is_a_usage_error():
    assert _run("bogus").returncode == 2


@needs_bash
def test_prod_stack_resolves_for_the_checked_in_deployment():
    # The hosted stack file is the one place those values live.
    assert _run("region").stdout.strip()
    assert _run("domain").stdout.strip()


def _files_that_must_not_carry_literals() -> list[Path]:
    files = [_WORKFLOWS / n for n in _DEPLOY_WORKFLOWS]
    files += [_ROOT / "Makefile", _ROOT / "k8s" / "webhook-deployment.yaml"]
    files += sorted((_ROOT / "infra" / "cloudflare").glob("*.sh"))
    files += sorted((_ROOT / "k8s").glob("*.yaml"))
    files += sorted((_ROOT / "k8s" / "preview").glob("*.yaml"))
    return files


@needs_bash
def test_no_region_or_domain_literal_in_deploy_surfaces():
    region = _run("region").stdout.strip()
    domain = _run("domain").stdout.strip()
    assert region and domain
    for f in _files_that_must_not_carry_literals():
        text = f.read_text(encoding="utf-8")
        assert region not in text, f"{f.relative_to(_ROOT)} carries the region literal"
        assert domain not in text, f"{f.relative_to(_ROOT)} carries the domain literal"


# grugthink.deploy.yml assumes no AWS role: ssm-secret-sync seeds its Secrets.
_AWS_DEPLOY_WORKFLOWS = tuple(n for n in _DEPLOY_WORKFLOWS if n != "grugthink.deploy.yml")


def test_every_deploy_workflow_resolves_config_before_aws_credentials():
    for name in _AWS_DEPLOY_WORKFLOWS:
        doc = yaml.safe_load((_WORKFLOWS / name).read_text(encoding="utf-8"))
        found = False
        for job in doc["jobs"].values():
            steps = job.get("steps") or []
            aws_at = [
                i
                for i, s in enumerate(steps)
                if "configure-aws-credentials" in str(s.get("uses", ""))
            ]
            for i in aws_at:
                found = True
                before = [s for s in steps[:i] if s.get("id") == "cfg"]
                assert before, f"{name}: AWS credentials configured before the config step"
                cfg = before[0]
                assert "scripts/deploy_config.sh" in cfg["run"]
                assert steps[i]["with"]["aws-region"] == "${{ steps.cfg.outputs.region }}"
        assert found, f"{name}: no configure-aws-credentials step; update this test"


def test_manifest_region_placeholders_are_substituted_by_their_workflows():
    deploy = (_WORKFLOWS / "deploy.k8s.yml").read_text(encoding="utf-8")
    assert "s|AWS_REGION_PLACEHOLDER|" in deploy
    assert "AWS_REGION_PLACEHOLDER" in (_ROOT / "k8s" / "grug-aws-config.yaml").read_text(encoding="utf-8")
    preview = (_WORKFLOWS / "preview.yml").read_text(encoding="utf-8")
    assert "s|PREVIEW_AWS_REGION|" in preview
    assert "PREVIEW_AWS_REGION" in (_ROOT / "k8s" / "preview" / "deployments.yaml").read_text(encoding="utf-8")


def test_webhook_bot_allowlist_is_wired_from_configuration():
    docs = list(yaml.safe_load_all((_ROOT / "k8s" / "webhook-deployment.yaml").read_text(encoding="utf-8")))
    dep = next(d for d in docs if d and d.get("kind") == "Deployment")
    container = next(c for c in dep["spec"]["template"]["spec"]["containers"] if c["name"] == "webhook")
    env = {e["name"]: e for e in container["env"]}
    entry = env["GRUG_ALLOWED_APP_BOT_LOGINS"]
    assert "value" not in entry, "the allowlist must not be an inline literal"
    ref = entry["valueFrom"]["configMapKeyRef"]
    assert ref == {"name": "grug-webhook-config", "key": "allowed_app_bot_logins", "optional": True}

    deploy = (_WORKFLOWS / "deploy.k8s.yml").read_text(encoding="utf-8")
    assert "vars.GRUG_ALLOWED_APP_BOT_LOGINS" in deploy
    assert "create configmap grug-webhook-config" in deploy
    assert "allowed_app_bot_logins=" in deploy


# Files outside the deploy-surface list above that may still hold the AWS
# region literal, each with the reason. These are offline CI lanes that pass a
# dummy region plus dummy credentials so boto3 clients can be constructed at
# import; nothing is deployed or reached with them, and a self-hoster's fork
# runs them unchanged.
_REGION_PLACEHOLDER_ALLOWLIST = {
    ".github/workflows/check.python.yml": "dummy region for moto-backed suites",
    ".github/workflows/check.image-build.yml": "dummy region for the offline import smoke",
    ".github/workflows/benchmark.sast.yml": "dummy region so boto3 imports offline",
    ".github/workflows/benchmark.elder-eval.yml": "dummy region so boto3 imports offline",
}


def _stack_value(key: str) -> str:
    text = (_ROOT / "infra" / "pulumi" / "Pulumi.prod.yaml").read_text(encoding="utf-8")
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(f"{key}:"):
            return stripped[len(key) + 1 :].strip().strip("'\"")
    raise AssertionError(f"{key} missing from the Pulumi prod stack file")


def _deploy_path_files() -> list[Path]:
    files = sorted(_WORKFLOWS.glob("*.yml"))
    files += sorted((_ROOT / ".github" / "actions").rglob("*.yml"))
    files += sorted((_ROOT / "k8s").rglob("*.yaml"))
    files += [_ROOT / "Makefile"]
    files += sorted((_ROOT / "infra" / "cloudflare").glob("*.sh"))
    files += sorted((_ROOT / "scripts").glob("*.sh"))
    return files


def test_no_hosted_instance_literal_in_the_deploy_path():
    """The hosted instance's domain, region and account ids live in the Pulumi
    prod stack file and in repository variables only. A workflow, composite
    action, manifest, deploy script or the Makefile that names them again would
    ship the hosted deployment into every fork (#1635)."""
    domain = _stack_value("grug:domain")
    region = _stack_value("aws:region")
    patterns = {
        "hosted domain": re.compile(re.escape(domain)),
        "tailnet name": re.compile(r"\.ts\.net\b"),
        "AWS account id in an ARN": re.compile(r"arn:aws:[a-z0-9-]*:[a-z0-9-]*:\d{12}:"),
    }
    region_re = re.compile(re.escape(region))
    offenders = []
    for f in _deploy_path_files():
        rel = f.relative_to(_ROOT).as_posix()
        text = f.read_text(encoding="utf-8")
        for label, rx in patterns.items():
            if rx.search(text):
                offenders.append(f"{rel}: {label}")
        if region_re.search(text) and rel not in _REGION_PLACEHOLDER_ALLOWLIST:
            offenders.append(f"{rel}: hosted region")
    assert not offenders, "hosted-instance literal in the deploy path: " + "; ".join(offenders)


def test_region_allowlist_entries_are_still_needed():
    region = re.compile(re.escape(_stack_value("aws:region")))
    for rel, why in _REGION_PLACEHOLDER_ALLOWLIST.items():
        assert why
        text = (_ROOT / rel).read_text(encoding="utf-8")
        assert region.search(text), f"{rel} no longer carries the region; drop it from the allowlist"


def test_api_domain_and_spa_api_base_follow_the_configured_domain():
    docs = list(yaml.safe_load_all((_ROOT / "k8s" / "api-deployment.yaml").read_text(encoding="utf-8")))
    dep = next(d for d in docs if d and d.get("kind") == "Deployment")
    container = next(c for c in dep["spec"]["template"]["spec"]["containers"] if c["name"] == "webhook")
    env = {e["name"]: e.get("value") for e in container["env"]}
    assert env["GRUG_DOMAIN"] == "GRUG_DOMAIN_PLACEHOLDER"
    deploy = (_WORKFLOWS / "deploy.k8s.yml").read_text(encoding="utf-8")
    assert "s|GRUG_DOMAIN_PLACEHOLDER|${GRUG_DOMAIN}|g" in deploy
    assert "GRUG_DOMAIN_PLACEHOLDER' k8s/" in deploy, "the post-sed sentinel must cover the domain placeholder"

    web = yaml.safe_load((_WORKFLOWS / "web.deploy.yml").read_text(encoding="utf-8"))
    builds = [
        s
        for job in web["jobs"].values()
        for s in job.get("steps") or []
        if s.get("run") == "npm run build"
    ]
    assert builds, "web build step not found; update this test"
    for step in builds:
        assert step["env"]["VITE_API_BASE"] == "https://api.${{ steps.cfg.outputs.domain }}"


_HOSTED_FLEET_ENV_VARS = frozenset(
    {
        "GRUG_OPERATOR_ALERT_REPO",
        "GRUG_OPEN_BOX_BLOCKING_OWNERS",
        "GRUG_REVIEW_BACKEND_PRIORITY",
        "GRUG_DISABLED_BACKENDS",
        "GRUG_CAVE_GATEWAY_URL",
        "GRUG_CAVE_JUDGE_MODEL",
        "GRUG_CAVE_TRUSTED_EMPTY_MODELS",
        "GRUG_CAVE_SECOND_LOOK_MODELS",
        "GRUG_CAVE_REVIEW_MODEL",
        "GRUG_CAVE_REASONER_MODEL",
        "GRUG_SUBSCRIPTION_URL",
        "GRUG_APP_AUTHOR_FAMILIES",
        "GRUG_APP_FOOTER_AUTHORS",
        "GRUG_OPENCODE_GO_API_KEY_SSM",
    }
)
_HOSTED_VALUE_RE = re.compile(r"quadseven/|\.svc:|\[bot\]|/infra/llm/")
_WORKLOAD_MANIFESTS = (
    "webhook-deployment.yaml",
    "consumer-deployment.yaml",
    "api-deployment.yaml",
    "poller-cronjob.yaml",
)


def _iter_manifest_containers(doc: dict) -> list[dict]:
    kind = doc.get("kind")
    if kind == "Deployment":
        return doc["spec"]["template"]["spec"]["containers"]
    if kind == "CronJob":
        return doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]
    return []


def _collect_pulumi_hosted_identifiers() -> list[tuple[str, str]]:
    text = (_ROOT / "infra" / "pulumi" / "__main__.py").read_text(encoding="utf-8")
    items: list[tuple[str, str]] = []
    for key in ("repo", "immutable_repo"):
        for val in re.findall(rf'\b{key}="([^"]+)"', text):
            items.append((f"infra/pulumi/__main__.py {key}", val))
    for path in sorted(set(re.findall(r'name="(/infra/llm/[^"]+)"', text))):
        items.append(("infra/pulumi/__main__.py SSM", path))
    return items


def _collect_k8s_workload_identifiers() -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = [("k8s/ omitted bot slug", "GRUG_BOT_SLUG")]
    for name in _WORKLOAD_MANIFESTS:
        rel = f"k8s/{name}"
        docs = yaml.safe_load_all((_ROOT / rel).read_text(encoding="utf-8"))
        for doc in docs:
            if not doc:
                continue
            for container in _iter_manifest_containers(doc):
                for entry in container.get("env") or []:
                    env_name = entry["name"]
                    val = str(entry.get("value", ""))
                    if env_name in _HOSTED_FLEET_ENV_VARS or _HOSTED_VALUE_RE.search(val):
                        items.append((f"{rel} env name", env_name))
                        if val:
                            items.append((f"{rel} {env_name}", val))
    return items


def _collect_k8s_prereq_identifiers() -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    pki = yaml.safe_load((_ROOT / "k8s" / "pki-certificate.yaml").read_text(encoding="utf-8"))
    items.append(("k8s/pki-certificate.yaml apiVersion", pki["apiVersion"]))
    items.append(("k8s/pki-certificate.yaml issuerRef.kind", pki["spec"]["issuerRef"]["kind"]))
    items.append(("k8s/pki-certificate.yaml issuerRef.name", pki["spec"]["issuerRef"]["name"]))

    netpols = yaml.safe_load_all((_ROOT / "k8s" / "networkpolicy.yaml").read_text(encoding="utf-8"))
    for doc in netpols:
        if not doc or doc.get("kind") != "NetworkPolicy":
            continue
        spec = doc.get("spec") or {}
        for direction, peer_key in (("ingress", "from"), ("egress", "to")):
            for rule in spec.get(direction) or []:
                for peer in rule.get(peer_key) or []:
                    ns = ((peer.get("namespaceSelector") or {}).get("matchLabels") or {}).get(
                        "kubernetes.io/metadata.name"
                    )
                    if ns and ns != "kube-system":
                        items.append(("k8s/networkpolicy.yaml namespace", ns))
    return items


def _collect_workflow_hosted_identifiers() -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    iac = (_WORKFLOWS / "iac.deploy.yml").read_text(encoding="utf-8")
    for stack in re.findall(r'\bstack=([a-z0-9_-]+)\b', iac):
        items.append((".github/workflows/iac.deploy.yml stack", f"stack={stack}"))
    for wf in sorted(set(re.findall(r"(quadseven/infra-public/\.github/workflows/[^\s@]+)", iac))):
        items.append((".github/workflows/iac.deploy.yml reusable", wf))

    web = (_WORKFLOWS / "web.deploy.yml").read_text(encoding="utf-8")
    for proj in re.findall(r"--project-name\s+([a-z0-9_-]+)", web):
        items.append((".github/workflows/web.deploy.yml Pages project", proj))
    for repo_ref in sorted(set(re.findall(r'contains:\s*"(quadseven/[^"]+)"', web))):
        items.append((".github/workflows/web.deploy.yml smoke assertion", repo_ref))
    for wf in sorted(set(re.findall(r"(quadseven/infra-public/\.github/workflows/[^\s@]+)", web))):
        items.append((".github/workflows/web.deploy.yml reusable", wf))
    return items


# Independently maintained baseline of hosted-fleet identifiers audited under
# #1143 from infra/pulumi/__main__.py, k8s/*.yaml, .github/workflows/iac.deploy.yml,
# and .github/workflows/web.deploy.yml. Checking the collectors against this
# baseline prevents a broken collector regex from silently passing the drift test.
_EXPECTED_HOSTED_FLEET_IDENTIFIERS = frozenset(
    {
        "quadseven/grug",
        "quadseven@59060157/grug@1227364190",
        "/infra/llm/openrouter_api_key",
        "/infra/llm/poolside_api_key",
        "/infra/llm/opencode_go_api_key",
        "GRUG_BOT_SLUG",
        "GRUG_OPERATOR_ALERT_REPO",
        "GRUG_REVIEW_BACKEND_PRIORITY",
        "subscription",
        "GRUG_DISABLED_BACKENDS",
        "openrouter,poolside,free-pool",
        "GRUG_CAVE_GATEWAY_URL",
        "http://spark-gateway.spark-gateway.svc:8080",
        "GRUG_CAVE_JUDGE_MODEL",
        "GRUG_CAVE_TRUSTED_EMPTY_MODELS",
        "GRUG_CAVE_SECOND_LOOK_MODELS",
        "GRUG_CAVE_REVIEW_MODEL",
        "GRUG_CAVE_REASONER_MODEL",
        "nemotron-3.5-super-vl",
        "nvidia/GLM-5.3-Flash-FP4-Local",
        "GRUG_SUBSCRIPTION_URL",
        "http://forward.subscription-lane.svc:8080/v1/chat/completions",
        "GRUG_APP_AUTHOR_FAMILIES",
        "agent-anthropic-claude-code[bot]:claude;agent-openai-codex[bot]:gpt;agent-zai-glm[bot]:glm;agent-nvidia-spark[bot]:nemotron;agent-google-gemini[bot]:gemini",
        "GRUG_APP_FOOTER_AUTHORS",
        "loom-lanes[bot],loom-brain[bot]",
        "GRUG_OPENROUTER_API_KEY_SSM",
        "GRUG_POOLSIDE_API_KEY_SSM",
        "GRUG_OPENCODE_GO_API_KEY_SSM",
        "cert-manager.io/v1",
        "ClusterIssuer",
        "pki-intermediate",
        "cloudflared",
        "databases",
        "spark-gateway",
        "subscription-lane",
        "stack=prod",
        "grug-web",
        "quadseven/infra-public/.github/workflows/_reusable.smoke-test.yml",
    }
)


def test_self_host_doc_covers_all_hosted_fleet_identifiers():
    """Every hosted-fleet identifier in infra/pulumi/__main__.py, k8s/*.yaml,
    .github/workflows/iac.deploy.yml, and .github/workflows/web.deploy.yml
    must be extracted by the collectors (verified against the #1143 baseline)
    and documented in docs/SELF_HOST.md."""
    self_host = (_ROOT / "docs" / "SELF_HOST.md").read_text(encoding="utf-8")
    all_items = (
        _collect_pulumi_hosted_identifiers()
        + _collect_k8s_workload_identifiers()
        + _collect_k8s_prereq_identifiers()
        + _collect_workflow_hosted_identifiers()
    )
    collected_tokens = {token for _, token in all_items}
    missing_from_collectors = sorted(_EXPECTED_HOSTED_FLEET_IDENTIFIERS - collected_tokens)
    assert not missing_from_collectors, (
        "hosted-fleet baseline identifier(s) no longer extracted by collectors: "
        + "; ".join(missing_from_collectors)
    )
    missing = sorted({f"{src}: {token}" for src, token in all_items if token not in self_host})
    assert not missing, "undocumented hosted-fleet identifier(s) in docs/SELF_HOST.md: " + "; ".join(missing)


def test_self_host_doc_documents_private_gateway_route():
    """ADR-0030 and services/_shared/private_code.py route private repository
    calls to {GRUG_CAVE_GATEWAY_URL}/private/v1/chat/completions; docs/SELF_HOST.md
    must document that path so self-hosters configure their gateway for it (#2335)."""
    self_host = (_ROOT / "docs" / "SELF_HOST.md").read_text(encoding="utf-8")
    assert "/private/v1/chat/completions" in self_host, (
        "docs/SELF_HOST.md must document the ADR-0030 /private/v1/chat/completions gateway route"
    )




def test_self_host_doc_names_each_cave_model_in_its_own_row():
    """Two variables can hold two documented models the wrong way round, and a
    search of the whole page would not see it. So each value is looked for in
    the hosted-value column of its own variable's row (#2335)."""
    self_host = (_ROOT / "docs" / "SELF_HOST.md").read_text(encoding="utf-8")
    hosted = {
        cells[2]: cells[3]
        for line in self_host.splitlines()
        if len(cells := [cell.strip() for cell in line.split("|")]) > 4
    }
    live = [
        (src, name, value)
        for src, value in _collect_k8s_workload_identifiers()
        if (name := src.split()[-1]).startswith("GRUG_CAVE_") and name.endswith(("_MODEL", "_MODELS"))
    ]
    assert len(live) == 10, "five Cave model variables in two manifests; update this test"
    wrong = [f"{src} is {value}" for src, name, value in live if hosted.get(f"`{name}`") != f"`{value}`"]
    assert not wrong, "docs/SELF_HOST.md names another value in the row of: " + "; ".join(wrong)
