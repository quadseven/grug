"""Workflow hygiene invariants from #1626.

Each test pins one gap the audit found, so a later edit cannot reopen it:

1. web.deploy.yml publishes to production, so a manual dispatch must not
   choose an arbitrary ref and must run only from main (deploy.k8s.yml's
   guard).
2. No workflow triggers on a `feat/*` push: those runs die at the OIDC step
   today and would be a non-PR path to prod if the trust ever widened.
3. wrangler runs with the Cloudflare token in its env, so it is pinned to an
   exact version, like every other dependency in the repo.
4. One configure-aws-credentials SHA, the join-tailnet composite wherever
   the tailnet is joined, and one source for AWS_ACCOUNT_ID.
5. check.attesters.yml's path filter reaches every path an attester reads;
   the old list drifted and PRs touching unlisted files skipped the run.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS = _ROOT / ".github" / "workflows"


def _load(name: str) -> dict:
    return yaml.safe_load((_WORKFLOWS / name).read_text())


def _on(doc: dict) -> dict:
    on = doc.get("on", doc.get(True))  # YAML 1.1 reads a bare `on:` key as True
    return on or {}


def _all_workflows() -> list[Path]:
    files = sorted(_WORKFLOWS.glob("*.yml"))
    assert files, "no workflows found; the glob is wrong"
    return files


def test_web_deploy_dispatch_has_no_free_form_ref():
    doc = _load("web.deploy.yml")
    dispatch = _on(doc).get("workflow_dispatch") or {}
    assert "ref" not in (dispatch.get("inputs") or {})
    for job in doc["jobs"].values():
        for step in job.get("steps", []):
            assert "inputs.ref" not in str(step.get("with", {}).get("ref", ""))


def test_web_deploy_dispatch_runs_only_from_main():
    doc = _load("web.deploy.yml")
    guard = doc["jobs"]["build-and-deploy"].get("if", "")
    assert "github.event_name != 'workflow_dispatch'" in guard
    assert "github.ref == 'refs/heads/main'" in guard


def test_no_workflow_triggers_on_feat_push():
    offenders = []
    for path in _all_workflows():
        push = _on(yaml.safe_load(path.read_text())).get("push") or {}
        for branch in push.get("branches") or []:
            if str(branch).startswith("feat/"):
                offenders.append(f"{path.name}: {branch}")
    assert offenders == []


def test_iac_pulumi_up_has_no_empty_config_map():
    doc = _load("iac.deploy.yml")
    for step in doc["jobs"]["pulumi-up"]["steps"]:
        assert "config-map" not in (step.get("with") or {}), step.get("name")


def test_wrangler_is_pinned_exactly():
    text = (_WORKFLOWS / "web.deploy.yml").read_text()
    pins = re.findall(r"wrangler@(\S+)", text)
    assert pins, "web.deploy.yml no longer runs wrangler; update this test"
    for pin in pins:
        assert re.fullmatch(r"\d+\.\d+\.\d+", pin), pin


def test_configure_aws_credentials_uses_one_sha():
    shas = set()
    for path in _all_workflows():
        shas.update(
            re.findall(r"aws-actions/configure-aws-credentials@([0-9a-f]{40})", path.read_text())
        )
    assert len(shas) == 1, shas


# The weekly fleet drift report lists any pin behind the fleet majority. These
# floors hold the pins it last flagged here, so a copy-pasted old step cannot
# bring one back. Raise a floor when the fleet majority moves; a newer pin
# always passes.
_ACTION_VERSION_FLOORS = {
    "actions/upload-artifact": (7, 0, 2),
    "aws-actions/configure-aws-credentials": (6, 3, 0),
}


def _version(comment: str) -> tuple[int, ...]:
    parts = [int(p) for p in comment.lstrip("v").split(".")]
    return tuple(parts + [0] * (3 - len(parts)))


def test_action_pins_meet_the_fleet_floor():
    pattern = re.compile(r"uses:\s*([\w.-]+/[\w.-]+)@[0-9a-f]{40}\s*#\s*(v[\d.]+)")
    seen = set()
    offenders = []
    for path in _all_workflows():
        for action, comment in pattern.findall(path.read_text()):
            floor = _ACTION_VERSION_FLOORS.get(action)
            if floor is None:
                continue
            seen.add(action)
            if _version(comment) < floor:
                offenders.append(f"{path.name}: {action} {comment}")
    assert seen == set(_ACTION_VERSION_FLOORS), seen
    assert offenders == []


def test_tailnet_join_goes_through_the_composite():
    offenders = [
        path.name
        for path in _all_workflows()
        if "uses: tailscale/github-action@" in path.read_text()
    ]
    assert offenders == []


def test_aws_account_id_has_one_source():
    offenders = [
        path.name for path in _all_workflows() if "vars.AWS_ACCOUNT_ID" in path.read_text()
    ]
    assert offenders == []


def _glob_re(glob: str) -> re.Pattern[str]:
    """A GitHub `paths:` glob as a regex: `**` crosses `/`, `*` and `?` do not."""
    out = []
    i = 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


# Paths an attester reads that are not plain existing-path literals in its
# source: attest_no_vendor_names.py's SCAN_ROOTS (directory roots, probed
# with a file inside) and the files attest_mirror_policy_consistency.py
# asserts stay deleted (so they are not on disk to be found).
_EXTRA_READ_PATHS = (
    "services/probe.py",
    "web/src/probe.ts",
    "infra/probe.py",
    "specs/probe.md",
    "scripts/check-mirrored-files.sh",
    ".github/workflows/check.drift-lint.yml",
)

# Literals that name a path an attester skips rather than reads:
# attest_no_vendor_names.py's EXEMPT_PATHS entry outside its scan roots.
_NOT_READ = frozenset({"docs/research/probe.py"})

# The filter before #1626. The falsification test asserts the coverage
# check rejects it, naming the files the ticket listed.
_PRE_1626_FILTER = [
    "infra/scripts/attest_*.py", "services/**/personas/tpm/**",
    "services/**/adapters/**", "services/**/github_checks_client.py",
    "services/**/github_reviews_client.py",
    "services/**/personas/code_reviewer/**", "services/**/llm_client.py",
    "services/**/crypto/**", "services/**/github_app_auth/**",
    "services/**/dispatcher.py", "web/public/**", "web/index.html",
    "web/app.html", "web/vite.config.ts", "web/src/main.tsx",
    "web/src/rum.ts", "web/package.json",
    ".github/workflows/check.attesters.yml",
]


def _attester_read_paths() -> set[str]:
    """Each repo path an attester names as a string literal and that exists,
    plus the attesters themselves and _EXTRA_READ_PATHS. A directory is
    probed with a synthetic file inside it."""
    paths = set(_EXTRA_READ_PATHS)
    scripts = sorted((_ROOT / "infra" / "scripts").glob("attest_*.py"))
    assert scripts, "no attesters found; the glob is wrong"
    for script in scripts:
        paths.add(script.relative_to(_ROOT).as_posix())
        for node in ast.walk(ast.parse(script.read_text())):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            text = node.value.strip().rstrip("/")
            if "/" not in text or " " in text or "{" in text:
                continue
            target = _ROOT / text
            if target.is_file():
                paths.add(text)
            elif target.is_dir():
                paths.add(f"{text}/probe.py")
    return paths - _NOT_READ


def _uncovered(filters: list[str]) -> list[str]:
    rxs = [_glob_re(g) for g in filters]
    return sorted(p for p in _attester_read_paths() if not any(rx.match(p) for rx in rxs))


def test_attesters_filter_covers_every_path_they_read():
    pr = _on(_load("check.attesters.yml")).get("pull_request") or {}
    assert "paths-ignore" not in pr
    filters = pr.get("paths")
    if filters is None:
        return  # no filter: the attesters run on every PR
    assert _uncovered(filters) == []


def test_coverage_check_rejects_the_pre_1626_filter():
    missed = _uncovered(_PRE_1626_FILTER)
    for path in (
        "services/_shared/cf_auth.py",
        "services/api/main.py",
        "services/webhook/main.py",
        "services/api/installations.py",
        "services/_shared/personas/review_publish.py",
        "web/src/routes/Dashboard.tsx",
        "infra/cloudflare/deploy.sh",
    ):
        assert path in missed, path


def test_deploy_never_applies_a_generated_bare_namespace():
    # #1893: `kubectl create namespace X --dry-run=client | kubectl apply -f -`
    # renders a Namespace with no labels, so apply strips the labels the last
    # apply recorded, grug-trial's restricted Pod Security enforcement among
    # them. Apply the labelled manifest, selected to the Namespace alone (its
    # file's CronJob still holds an image placeholder at that step).
    text = (_WORKFLOWS / "deploy.k8s.yml").read_text()
    assert not re.search(r"kubectl create namespace [\w-]+ --dry-run", text)
    assert "kubectl apply -f k8s/smasher-trial-namespace.yaml -l grug-trial-namespace=true" in text


# The weekly fleet drift report (infra-public#190) flagged the two settings
# below as judgment calls. Both are now aligned to the fleet and held here.
#
# Node: check.web.yml gates the build that web.deploy.yml publishes, so they
# must run one Node major, and Node 20 left support in April 2026. The floor
# is the newest major the fleet runs.
_NODE_MAJOR_FLOOR = 24
_NODE_WORKFLOWS = ("check.web.yml", "web.deploy.yml")

# The shared leak-scan reusable workflow: both guards (PR diff and full tree)
# pin one SHA, the fleet majority the drift report names. Raise it with the
# fleet; the drift report flags a pin that falls behind again.
_LEAK_SCAN_REUSABLE = "quadseven/infra-public/.github/workflows/_reusable.leak-scan.yml"
_LEAK_SCAN_PIN = "2c9a73b6d5e4af8f4c0fb9e0e9b8bbebc257daaf"
_LEAK_SCAN_GUARDS = ("guard.private-leaks.yml", "guard.private-leaks-full-tree.yml")


def test_the_web_gate_and_the_deploy_run_one_supported_node_major():
    versions = {}
    for name in _NODE_WORKFLOWS:
        found = re.findall(r"node-version:\s*'?(\d+)'?", (_WORKFLOWS / name).read_text())
        assert found, f"{name} sets no node-version"
        versions[name] = {int(v) for v in found}
    majors = set().union(*versions.values())
    assert len(majors) == 1, versions
    assert majors.pop() >= _NODE_MAJOR_FLOOR, versions


def test_both_leak_scan_guards_pin_the_fleet_reusable_sha():
    pins = {}
    for name in _LEAK_SCAN_GUARDS:
        pins[name] = re.findall(
            re.escape(_LEAK_SCAN_REUSABLE) + r"@([0-9a-f]{40})", (_WORKFLOWS / name).read_text()
        )
    assert all(pins.values()), pins
    assert {sha for shas in pins.values() for sha in shas} == {_LEAK_SCAN_PIN}, pins


# The deploy jobs read their tag:ci tailnet key from the parameter store at
# run time, because nothing can renew a GitHub secret. Every job that joins
# the tailnet from the k8s-prod or k8s-preview environment asks for it; the
# environment secret stays as the fallback until deploys have run on the
# parameter-store key.
_DEPLOY_TAILNET_JOBS = {
    ("deploy.k8s.yml", "deploy"),
    ("grugthink.deploy.yml", "deploy"),
    ("deploy.rollback.yml", "rollback"),
    ("preview.yml", "deploy"),
    ("preview.yml", "teardown"),
    ("report.guard-sast.yml", "measure"),
}
_COMPOSITE = _ROOT / ".github" / "actions" / "join-tailnet" / "action.yml"

# The image-build check reads its OWN key through its OWN role,
# trusted only from pull_request runs of that workflow. It has no fallback.
_IMAGE_BUILD_JOIN = ("check.image-build.yml", "image-build")
_IMAGE_BUILD_ROLE = "grug-image-build-tailscale"
_IMAGE_BUILD_PARAM = "/infra/tailscale/ci_grug_image_build_authkey"


def _tailnet_joins() -> dict[tuple[str, str], dict]:
    joins = {}
    for path in _all_workflows():
        doc = yaml.safe_load(path.read_text())
        for job_name, job in (doc.get("jobs") or {}).items():
            for step in job.get("steps", []):
                if step.get("uses") == "./.github/actions/join-tailnet":
                    joins[(path.name, job_name)] = {"job": job, "doc": doc, "step": step}
    return joins


def test_deploy_jobs_read_the_tailnet_key_from_the_parameter_store():
    joins = _tailnet_joins()
    assert _DEPLOY_TAILNET_JOBS <= set(joins), set(joins)
    for key, found in joins.items():
        env = found["job"].get("environment")
        with_ = found["step"].get("with") or {}
        if key == _IMAGE_BUILD_JOIN:
            continue  # its own role and key, pinned in the test below
        if env not in ("k8s-prod", "k8s-preview"):
            # Other keys (benchmark): no role trusts them, so they must not
            # ask for the parameter store.
            assert "aws-account-id" not in with_, key
            continue
        assert key in _DEPLOY_TAILNET_JOBS, f"{key}: new deploy join, add it here"
        # Deploys use the composite's defaults: the deploy role and key.
        assert "role-name" not in with_ and "parameter" not in with_, key
        assert with_.get("aws-account-id") == "${{ secrets.AWS_ACCOUNT_ID }}", key
        assert with_.get("aws-region") == "${{ vars.GRUG_AWS_REGION }}", key
        # The fallback stays until a later change removes it on purpose.
        assert with_.get("authkey") == "${{ secrets.TS_AUTHKEY }}", key
        perms = found["job"].get("permissions", found["doc"].get("permissions")) or {}
        assert perms.get("id-token") == "write", f"{key}: OIDC needs id-token: write"


def test_image_build_reads_its_own_key_with_no_repository_secret():
    found = _tailnet_joins()[_IMAGE_BUILD_JOIN]
    with_ = found["step"].get("with") or {}
    assert with_.get("aws-account-id") == "${{ secrets.AWS_ACCOUNT_ID }}"
    assert with_.get("aws-region") == "${{ vars.GRUG_AWS_REGION }}"
    assert with_.get("role-name") == _IMAGE_BUILD_ROLE
    assert with_.get("parameter") == _IMAGE_BUILD_PARAM
    # No repository-secret fallback: a revoked secret failed both legs on #1959.
    assert "authkey" not in with_
    assert "CI_TS_AUTHKEY" not in (_ROOT / ".github/workflows/check.image-build.yml").read_text()
    # The join runs only on a same-repo head, via the seeding step's guard.
    assert found["step"].get("if") == "steps.seeding.outputs.seeded == 'true'"
    seeding = next(s for s in found["job"]["steps"] if s.get("id") == "seeding")
    assert seeding["if"] == "github.event.pull_request.head.repo.full_name == github.repository"
    perms = found["job"].get("permissions") or {}
    assert perms.get("id-token") == "write"
    assert found["doc"]["permissions"] == {"contents": "read"}


def test_join_tailnet_prefers_the_parameter_store_key():
    steps = {s.get("id") or s["name"]: s for s in yaml.safe_load(_COMPOSITE.read_text())["runs"]["steps"]}
    aws = steps["aws"]
    assert aws["uses"].startswith("aws-actions/configure-aws-credentials@")
    assert aws["with"]["role-to-assume"].endswith(":role/${{ inputs.role-name }}")
    inputs = yaml.safe_load(_COMPOSITE.read_text())["inputs"]
    # The defaults are the deploy role and key, so existing deploy callers
    # are unchanged.
    assert inputs["role-name"]["default"] == "grug-deploy-tailscale"
    assert inputs["parameter"]["default"] == "/infra/tailscale/ci_grug_deploy_authkey"
    # Credentials stay in step outputs: nothing later in the job runs as
    # this role, and the deploy's own AWS step is unaffected.
    assert str(aws["with"]["output-env-credentials"]).lower() == "false"
    assert str(aws["with"]["output-credentials"]).lower() == "true"
    read = steps["ssm"]
    assert '--name "$PARAMETER"' in read["run"]
    assert read["env"]["PARAMETER"] == "${{ inputs.parameter }}"
    script = read["run"]
    # Masked before anything else can print it, and only then written out.
    assert script.index("::add-mask::") < script.index('>> "$GITHUB_OUTPUT"')
    # Only a single-line auth key reaches GITHUB_OUTPUT: a value carrying a
    # newline could otherwise forge another step output.
    check = '[[ "$key" =~ ^tskey-auth-[A-Za-z0-9]+-[A-Za-z0-9-]+$ ]]'
    assert check in script
    assert script.index(check) < script.index('>> "$GITHUB_OUTPUT"')
    for optional in ("region", "aws", "ssm"):
        assert steps[optional].get("continue-on-error") is True, optional
    join = next(s for s in steps.values() if str(s.get("uses", "")).startswith("tailscale/github-action@"))
    assert join["with"]["authkey"] == "${{ steps.ssm.outputs.authkey || inputs.authkey }}"
    assert join["with"]["tags"] == "tag:ci"


def test_composite_actions_use_the_same_aws_credentials_sha():
    pattern = r"aws-actions/configure-aws-credentials@([0-9a-f]{40})"
    shas = set()
    for path in [*_all_workflows(), *sorted((_ROOT / ".github" / "actions").glob("*/action.yml"))]:
        shas.update(re.findall(pattern, path.read_text()))
    assert len(shas) == 1, shas
