"""A guide beside the code changes no image and no manifest, so it starts no rollout.

`services/.dockerignore` keeps `**/*.md` out of both images and no Markdown file
is a resource in `k8s/kustomization.yaml`. The path filters say the same: GitHub
reads a `paths:` list from top to bottom and the last pattern that matches a file
decides, so a `!` line below the include takes the file out again.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS = _ROOT / ".github" / "workflows"
_FILTERS = {"deploy.k8s.yml": "push", "check.image-build.yml": "pull_request"}


def _globs(workflow: str) -> list[str]:
    parsed = yaml.safe_load((_WORKFLOWS / workflow).read_text(encoding="utf-8"))
    # YAML 1.1 reads the bare key `on` as True.
    return parsed[True][_FILTERS[workflow]]["paths"]


def _matches(glob: str, path: str) -> bool:
    """`**/` spans any number of folders, `**` any text, `*` stops at a slash."""
    parts = re.split(r"(\*\*/|\*\*|\*)", glob)
    wild = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*"}
    return re.fullmatch("".join(wild.get(p, re.escape(p)) for p in parts), path) is not None


def _starts(globs: list[str], path: str) -> bool:
    started = False
    for glob in globs:
        if _matches(glob.removeprefix("!"), path):
            started = not glob.startswith("!")
    return started


@pytest.mark.parametrize("workflow", sorted(_FILTERS))
@pytest.mark.parametrize("path", [
    "services/webhook/AGENTS.md",
    "services/_shared/personas/CLAUDE.md",
])
def test_a_guide_under_services_starts_nothing(workflow, path):
    assert not _starts(_globs(workflow), path)


def test_a_guide_beside_the_manifests_deploys_nothing():
    assert not _starts(_globs("deploy.k8s.yml"), "k8s/AGENTS.md")


@pytest.mark.parametrize("workflow", sorted(_FILTERS))
@pytest.mark.parametrize("path", [
    "services/webhook/main.py",
    "services/_shared/personas/code_reviewer/dispatch.py",
    "services/Dockerfile",
])
def test_code_under_services_still_starts_it(workflow, path):
    assert _starts(_globs(workflow), path)


def test_a_manifest_still_deploys():
    assert _starts(_globs("deploy.k8s.yml"), "k8s/consumer-deployment.yaml")


def test_the_images_hold_no_markdown():
    ignored = (_ROOT / "services" / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "**/*.md" in ignored
    kustomization = yaml.safe_load((_ROOT / "k8s" / "kustomization.yaml").read_text(encoding="utf-8"))
    assert not [name for name in kustomization["resources"] if name.endswith(".md")]


def test_no_document_beside_the_manifests_spells_a_placeholder():
    """The deploy fills the placeholders in the manifests, then searches the whole
    folder for one it missed and stops. A document that spells one stops every deploy."""
    workflow = (_WORKFLOWS / "deploy.k8s.yml").read_text(encoding="utf-8")
    guard = re.search(r"if grep -rn '([^']+)' k8s/; then", workflow)
    assert guard, "the deploy's placeholder search has a new form: read it again here"
    # grep's basic syntax writes an alternation as \|.
    placeholder = re.compile(guard.group(1).replace(r"\|", "|"))
    assert placeholder.search("image: REGISTRY_PLACEHOLDER/webhook:TAG_PLACEHOLDER")
    documents = sorted((_ROOT / "k8s").rglob("*.md"))
    assert documents
    spelled = [str(d.relative_to(_ROOT)) for d in documents if placeholder.search(d.read_text(encoding="utf-8"))]
    assert spelled == []
