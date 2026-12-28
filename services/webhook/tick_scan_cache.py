"""Per-tick in-memory installation scan snapshot cache for the poller.

Constructed once per poller tick in `poller_handler.handler` and shared across
`reconcile_installs`, `self_heal_installs`, and `_enforcement_reemission_pass`
so repeated passes reuse the same installation config map, repository list,
open pull-request list (sorted by `updated` descending), and head check-runs.

Strict in-memory, single-tick lifetime:
- No cross-tick persistence.
- Failed database or GitHub lookups are never cached, so a transient error in
  one pass never poisons a later pass.
- Mutating a PR's checks invalidates `(owner, repo, head_sha)` so subsequent
  passes observe fresh GitHub state.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from adapters import install_store


class TickScanCache:
    """In-memory snapshot of installation configs and GitHub scan reads for one tick."""

    def __init__(self) -> None:
        self._repo_configs: dict[int, dict[int, dict[str, Any]]] = {}
        self._installation_repos: dict[int, list[dict[str, Any]]] = {}
        self._open_prs: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._check_runs: dict[tuple[str, str, str], list[dict[str, Any]]] = {}

    def get_install_repo_configs(self, install_id: int) -> dict[int, dict[str, Any]]:
        """Batch-load all stored repo configs for `install_id` once per tick."""
        cached = self._repo_configs.get(install_id)
        if cached is not None:
            return cached
        loaded = install_store.get_repo_configs(install_id)
        self._repo_configs[install_id] = loaded
        return loaded

    def get_repo_config(self, install_id: int, repo_id: int) -> dict[str, Any]:
        """Return the repo config from the cached install map, or defaults."""
        configs = self.get_install_repo_configs(install_id)
        cfg = configs.get(repo_id)
        if cfg is not None:
            return cfg
        return install_store.default_repo_config()

    def is_persona_enabled(self, install_id: int, repo_id: int, persona: str) -> bool:
        """Evaluate persona enablement against the cached installation config map."""
        cfg = self.get_repo_config(install_id, repo_id)
        return install_store.is_persona_enabled_in_config(cfg, persona)

    def get_installation_repos(
        self,
        install_id: int,
        loader: Callable[[], list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        """Return cached installation repositories or fetch via `loader`."""
        cached = self._installation_repos.get(install_id)
        if cached is not None:
            return list(cached)
        repos = list(loader())
        self._installation_repos[install_id] = repos
        return list(repos)

    def get_open_prs(
        self,
        owner: str,
        repo: str,
        loader: Callable[[], list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        """Return cached open PRs (sorted by `updated` desc) or fetch via `loader`."""
        key = (owner, repo)
        cached = self._open_prs.get(key)
        if cached is not None:
            return list(cached)
        prs = list(loader())
        self._open_prs[key] = prs
        return list(prs)

    def get_check_runs(
        self,
        owner: str,
        repo: str,
        head_sha: str,
        loader: Callable[[], list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        """Return cached check runs for `(owner, repo, head_sha)` or fetch via `loader`."""
        key = (owner, repo, head_sha)
        cached = self._check_runs.get(key)
        if cached is not None:
            return list(cached)
        runs = list(loader())
        self._check_runs[key] = runs
        return list(runs)

    def invalidate_check_runs(self, owner: str, repo: str, head_sha: str) -> None:
        """Evict cached check runs after a mutation so later passes read fresh state."""
        self._check_runs.pop((owner, repo, head_sha), None)
