"""Elder's review lane, decided from the diff alone (grug#2222, ADR-0029).

A pull request is `fast` when it is low risk: docs-only, tests-only, or a
small diff, and no changed path is sensitive. Everything else is `full`.

The decision reads only the changed paths, their line counts, the base-ref
`.grug.yaml` and the PR's labels. It never reads the title, body or any
other text the author writes, so an author cannot declare their own change
low risk. A label can only raise the lane: `class:sensitive` forces full,
and no label makes a PR fast.

`decide_lane` is pure; `fast_lane_enabled` reads the deployment's switch,
`GRUG_ELDER_FAST_LANE`. The caller passes `file_changes` of the whole base-to-head PR
diff, never a Living Hunt delta, so an earlier commit cannot move a
sensitive change out of view.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from personas.code_reviewer.diff_parser import FileChange
from personas.code_reviewer.quarantine import high_risk_paths, sensitive_paths
from personas.code_reviewer.repo_config import RepoConfig, path_matches

Lane = Literal["fast", "full"]

# A small diff: at most this many changed lines (added plus removed) across
# at most this many files. Fifty lines is about two screens, small enough
# for one shallow pass to read whole and well under the 200 to 400 lines
# past which review studies report defect detection falling off.
SMALL_DIFF_MAX_LINES = 50
SMALL_DIFF_MAX_FILES = 5

SENSITIVE_LABEL = "class:sensitive"

# Agent-guideline files steer Elder and coding agents; they are not plain
# docs. Mirrors llm_client's guideline candidates.
_STEERING_DOCS = frozenset({
    "claude.md", "agents.md", ".cursorrules", "copilot-instructions.md",
    ".windsurfrules", "gemini.md",
})
_DOC_SUFFIXES = (".md", ".mdx", ".markdown", ".rst", ".adoc", ".asciidoc", ".txt")
_DOC_DIRS = frozenset({"docs", "doc"})
_DOC_NAMES = frozenset({"license", "licence", "notice", "authors", "changelog", "readme"})

_TEST_DIRS = frozenset({"test", "tests", "__tests__", "spec", "specs", "testdata"})
_TEST_NAME_RE = re.compile(
    r"(^test_.+\.py$|.+_test\.py$|^conftest\.py$|.+_test\.go$"
    r"|.+\.(test|spec)\.[cm]?[jt]sx?$|.+_spec\.rb$|.+Tests?\.(java|kt|cs|swift)$)"
)

# Globs, matched with `.grug.yaml`'s glob rules (a pattern with no `/`
# matches the file name at any depth).
_SENSITIVE_GLOBS: dict[str, tuple[str, ...]] = {
    "workflow or CI config": (
        ".github/**", ".gitlab-ci.yml", ".gitlab/**", ".circleci/**", ".buildkite/**",
        "Jenkinsfile", "azure-pipelines.yml", ".travis.yml", "bitbucket-pipelines.yml",
        ".drone.yml", ".woodpecker.yml", ".woodpecker/**", ".pre-commit-config.yaml",
        "Makefile", "*.mk", ".loom/**",
    ),
    "deploy or infrastructure": (
        "*.tf", "*.tfvars", "*.hcl", "Pulumi*.yaml", "Pulumi*.yml", "*.bicep",
        "Dockerfile", "Dockerfile.*", "*.dockerfile", "Containerfile",
        "docker-compose*.yml", "docker-compose*.yaml", "compose.yml", "compose.yaml",
        "Chart.yaml", "values*.yaml", "kustomization.yaml", "kustomization.yml",
        "infra/**", "infrastructure/**", "deploy/**", "deployment/**", "k8s/**",
        "kubernetes/**", "helm/**", "charts/**", "terraform/**", "pulumi/**",
        "ansible/**", "playbooks/**", "cloudformation/**", "*.cfn.yaml", "*.cfn.yml",
        "Procfile", "fly.toml", "app.yaml", "serverless.yml", "serverless.yaml",
    ),
    "dependency manifest": (
        "package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock",
        "pnpm-lock.yaml", "pnpm-workspace.yaml", "bun.lockb", ".npmrc", ".yarnrc*",
        "requirements*.txt", "requirements/**", "constraints*.txt", "pyproject.toml",
        "setup.py", "setup.cfg", "poetry.lock", "uv.lock", "Pipfile", "Pipfile.lock",
        "go.mod", "go.sum", "Cargo.toml", "Cargo.lock", "Gemfile", "Gemfile.lock",
        "*.gemspec", "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle",
        "settings.gradle.kts", "gradle.lockfile", "composer.json", "composer.lock",
        "*.csproj", "packages.config", "Directory.Packages.props", "mix.exs", "mix.lock",
        "Package.swift", "Package.resolved", "Podfile", "Podfile.lock", "pubspec.yaml",
        "pubspec.lock", "deno.json", "deno.lock", ".tool-versions", ".python-version",
        ".nvmrc", "renovate.json", ".github/dependabot.yml",
    ),
    "migration": ("*.sql", "alembic/**", "**/alembic/**", "alembic.ini"),
    "review config": (".grug.yaml",),
}
_MIGRATION_WORD_RE = re.compile(r"(^|[/_.-])migrations?([/_.-]|$)", re.IGNORECASE)
# The deep-escalation path markers (llm_client `_DEFAULT_DEEP_PATH_MARKERS`),
# kept here as a copy so this module stays free of the llm_client import.
# Substrings, case-insensitive.
_DEEP_PATH_MARKERS = (
    "auth", "crypto", "oauth", "jwt", "payment", "billing", "password", "secret",
    "kms", "credential", "/iam", "terraform", ".tf", "helm", "k8s/", "kubernetes",
    "dockerfile", "compose.yml", "compose.yaml",
)


_FALSE_VALUES = frozenset({"0", "false", "off", "no"})


def fast_lane_enabled() -> bool:
    """`GRUG_ELDER_FAST_LANE`, the deployment's switch: on unless set to
    0, false, off or no, which puts every review in the full lane."""
    return os.getenv("GRUG_ELDER_FAST_LANE", "on").strip().lower() not in _FALSE_VALUES


@dataclass(frozen=True)
class LaneDecision:
    """The lane, a short machine reason for logs, and one human line."""

    lane: Lane
    reason: str
    summary: str
    changed_lines: int
    files: int

    @property
    def fast(self) -> bool:
        return self.lane == "fast"


def _segments(path: str) -> list[str]:
    return [s.lower() for s in path.strip("/").split("/") if s]


def _is_doc(path: str) -> bool:
    parts = _segments(path)
    if not parts:
        return False
    name = parts[-1]
    if name in _STEERING_DOCS:
        return False
    if name.endswith(_DOC_SUFFIXES):
        # `requirements.txt` and friends are manifests, caught earlier; a
        # `.txt` anywhere else reads as prose.
        return True
    stem = name.split(".", 1)[0]
    return stem in _DOC_NAMES or (
        any(seg in _DOC_DIRS for seg in parts[:-1])
        and name.endswith((".png", ".svg", ".jpg", ".jpeg", ".gif", ".webp"))
    )


def _is_test(path: str) -> bool:
    parts = path.strip("/").split("/")
    if any(seg.lower() in _TEST_DIRS for seg in parts[:-1]):
        return True
    return bool(_TEST_NAME_RE.match(parts[-1]))


def sensitive_reason(path: str, config: RepoConfig) -> str | None:
    """Why `path` forces the full lane, or None when it does not."""
    if sensitive_paths((path,), config) or high_risk_paths((path,), config):
        return "sensitive path"
    for family, globs in _SENSITIVE_GLOBS.items():
        if any(path_matches(path, glob) for glob in globs):
            return family
    if _MIGRATION_WORD_RE.search(path):
        return "migration"
    lowered = path.lower()
    if any(marker in lowered for marker in _DEEP_PATH_MARKERS):
        return "sensitive path"
    return None


def _paths(change: FileChange) -> tuple[str, ...]:
    """Every path a change touches: a rename moves a file out of one path
    and into another, and either can be sensitive."""
    return tuple(p for p in (change.path, change.previous_path) if p)


def _full(reason: str, summary: str, lines: int, files: int) -> LaneDecision:
    return LaneDecision("full", reason, summary, lines, files)


def decide_lane(
    changes: Iterable[FileChange], config: RepoConfig, labels: Iterable[str],
) -> LaneDecision:
    """The review lane for a PR whose whole diff is `changes`."""
    changes = tuple(changes)
    lines = sum(c.added + c.removed for c in changes)
    files = len(changes)
    if not config.elder_fast_lane:
        return _full("config_off", "the repo turned the fast lane off in `.grug.yaml`", lines, files)
    if SENSITIVE_LABEL in {str(label).strip().lower() for label in labels}:
        return _full("label_sensitive", f"the PR carries `{SENSITIVE_LABEL}`", lines, files)
    if not changes:
        return _full("empty_diff", "the diff lists no changed file", lines, files)
    for change in changes:
        for path in _paths(change):
            why = sensitive_reason(path, config)
            if why is not None:
                shown = path.replace("`", "")
                return _full(
                    "sensitive_path", f"`{shown}` is a {why} change", lines, files,
                )
    paths = [p for change in changes for p in _paths(change)]
    size = f"{lines} changed line(s) across {files} file(s)"
    limit = f"{SMALL_DIFF_MAX_LINES} lines across {SMALL_DIFF_MAX_FILES} files"
    if all(_is_doc(p) for p in paths):
        return LaneDecision("fast", "docs_only", f"docs only, {size}", lines, files)
    if all(_is_test(p) for p in paths):
        return LaneDecision("fast", "tests_only", f"tests only, {size}", lines, files)
    if lines <= SMALL_DIFF_MAX_LINES and files <= SMALL_DIFF_MAX_FILES:
        return LaneDecision(
            "fast", "small_diff", f"small diff, {size}, within {limit}", lines, files,
        )
    return _full(
        "large_diff", f"{size} is over the small-diff limit of {limit}, and the change "
        "is not docs or tests only", lines, files,
    )


def lane_line(decision: LaneDecision) -> str:
    """The one summary line every Elder review carries."""
    if decision.fast:
        return (
            f"Review lane: fast ({decision.summary}; no sensitive path). Elder is "
            "advisory on this lane: one shallow pass, and its findings post as "
            "comments to answer but do not fail this check. See ADR-0029."
        )
    return f"Review lane: full ({decision.summary}). See ADR-0029."
