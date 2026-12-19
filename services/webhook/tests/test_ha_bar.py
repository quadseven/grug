"""Tests for the HA bar check on Kubernetes workloads.

A Deployment or StatefulSet a PR adds or changes in a repo whose owner is in
`ha_bar.HA_OWNERS` gets one advisory finding naming each gap in the HA bar,
unless its document carries a ticketed `ha-exempt` comment. The corpus in
`elder_eval/fixtures/ha_bar/corpus.json` pins recall on the damaging cases
and silence on the clean controls.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from personas.code_reviewer.diff_parser import added_lines, parse_diff
from personas.code_reviewer.ha_bar import RULE, applies, scan_ha_bar
from personas.code_reviewer.lane_work import lane_work_findings

_CORPUS_DIR = Path(__file__).resolve().parents[1] / "elder_eval" / "fixtures" / "ha_bar"
_CORPUS = json.loads((_CORPUS_DIR / "corpus.json").read_text())
_REPO = "quadseven/example"


def _new_file_contents(diff: str) -> dict[str, str]:
    """Head contents of the new files in a diff: their added lines."""
    out: dict[str, list[str]] = {}
    for hunk in parse_diff(diff):
        out.setdefault(hunk.file_path, []).extend(t for _, t in added_lines(hunk))
    return {p: "\n".join(lines) + "\n" for p, lines in out.items()}


def _scan(diff: str, contents: dict[str, str] | None = None, repo: str = _REPO):
    return scan_ha_bar(
        parse_diff(diff), _new_file_contents(diff) if contents is None else contents, repo=repo,
    )


def _changed(path: str, before: list[str], added: list[str], after: list[str]) -> str:
    old = len(before) + len(after)
    new = old + len(added)
    return (
        f"diff --git a/{path} b/{path}\nindex 2222222..3333333 100644\n"
        f"--- a/{path}\n+++ b/{path}\n@@ -1,{old} +1,{new} @@\n"
        + "".join(f" {ln}\n" for ln in before)
        + "".join(f"+{ln}\n" for ln in added)
        + "".join(f" {ln}\n" for ln in after)
    )


@pytest.mark.parametrize("case", _CORPUS["cases"], ids=lambda c: c["fixture"])
def test_corpus_case(case):
    found = _scan((_CORPUS_DIR / case["fixture"]).read_text())
    if case["label"] == "clean":
        assert found == ()
        return
    assert len(found) == 1
    f = found[0]
    assert (f.rule_name, f.severity, f.category) == (RULE, "medium", "stability")
    for phrase in case["expected"]:
        assert phrase in f.message
    assert "ha-exempt: <reason> (infra#N)" in f.message


def test_the_corpus_has_damaging_and_clean_cases():
    labels = {c["label"] for c in _CORPUS["cases"]}
    assert labels == {"damaging", "clean"}


def test_findings_sit_on_an_added_line():
    diff = (_CORPUS_DIR / "damaging_singleton_deployment.diff").read_text()
    hunks = parse_diff(diff)
    f = _scan(diff)[0]
    assert (f.file, f.line) in {(h.file_path, n) for h in hunks for n in h.new_lines}


def test_other_owners_are_not_checked():
    diff = (_CORPUS_DIR / "damaging_singleton_deployment.diff").read_text()
    assert _scan(diff, repo="someone/else") == ()
    assert not applies("")
    assert applies("QuadSeven/infra")


_EXISTING = [
    "apiVersion: apps/v1", "kind: Deployment", "metadata:", "  name: web", "spec:",
    "  replicas: 1", "  selector:", "    matchLabels:", "      app: web", "  template:",
    "    metadata:", "      labels:", "        app: web", "    spec:", "      containers:",
    "        - name: web",
]


def _edit_existing(old: str, new: str, extra: list[str] | None = None):
    """Scan a diff that replaces one line of `_EXISTING` (plus `extra` tail
    lines) with `new`; the head file holds the edited workload."""
    lines = _EXISTING + (extra or [])
    i = lines.index(old)
    head = [*lines[:i], new, *lines[i + 1:]]
    path = "k8s/web.yaml"
    diff = (
        f"diff --git a/{path} b/{path}\nindex 2222222..3333333 100644\n"
        f"--- a/{path}\n+++ b/{path}\n@@ -1,{len(lines)} +1,{len(head)} @@\n"
        + "".join(f" {ln}\n" for ln in lines[:i])
        + f"-{old}\n+{new}\n"
        + "".join(f" {ln}\n" for ln in lines[i + 1:])
    )
    return _scan(diff, {path: "\n".join(head) + "\n"})


def test_a_changed_existing_workload_is_checked_without_the_pdb_gap():
    found = _edit_existing("  replicas: 1", "  replicas: 1  # still one")
    assert len(found) == 1
    assert "replicas 1" in found[0].message
    assert "PodDisruptionBudget in this PR" not in found[0].message


_WITH_IMAGE_AND_ENV = [
    "          image: registry.example/web@sha256:aaaa",
    "          env:",
    "            - name: MODELS",
    "              value: one,two",
    "      nodeSelector:",
    "        pool: general",
]


@pytest.mark.parametrize(("old", "new"), [
    ("          image: registry.example/web@sha256:aaaa", "          image: registry.example/web@sha256:bbbb"),
    ("              value: one,two", "              value: one"),
], ids=["image-digest-only", "env-value-only"])
def test_an_existing_workload_whose_diff_touches_no_ha_property_is_not_checked(old, new):
    # A singleton with no spread, but the PR only bumps an image or an env value.
    assert _edit_existing(old, new, _WITH_IMAGE_AND_ENV) == ()


def test_an_existing_workload_whose_diff_touches_a_scheduling_key_is_checked():
    found = _edit_existing("        pool: general", "        pool: large", _WITH_IMAGE_AND_ENV)
    assert len(found) == 1
    assert "replicas 1" in found[0].message


def test_a_new_singleton_deployment_is_still_checked():
    found = _scan(_changed("k8s/new.yaml", [], _EXISTING, []))
    assert len(found) == 1
    assert "replicas 1" in found[0].message


_HA_POD = [
    "      affinity:",
    "        podAntiAffinity:",
    "          requiredDuringSchedulingIgnoredDuringExecution:",
    "            - topologyKey: kubernetes.io/hostname",
    "              labelSelector:",
    "                matchLabels: {app: web}",
]


def _node_affinity(*exprs: str) -> list[str]:
    return [
        "        nodeAffinity:",
        "          requiredDuringSchedulingIgnoredDuringExecution:",
        "            nodeSelectorTerms:",
        *exprs,
    ]


def _pin_gaps(pod_extra: list[str]) -> bool:
    head = [ln.replace("replicas: 1", "replicas: 2") for ln in _EXISTING] + _HA_POD[:1] + pod_extra + _HA_POD[1:]
    found = _scan(_changed("k8s/new.yaml", [], head, []))
    return any("pinned to one hostname" in f.message for f in found)


_TERM = "              - matchExpressions:"


def _expr(op: str, values: str | None) -> list[str]:
    out = [_TERM, "                  - key: kubernetes.io/hostname", f"                    operator: {op}"]
    if values is not None:
        out.append(f"                    values: {values}")
    return out


@pytest.mark.parametrize(("pod_extra", "pinned"), [
    (_node_affinity(*_expr("NotIn", "[node-a]")), False),
    (_node_affinity(*_expr("In", "[node-a, node-b]")), False),
    (_node_affinity(*_expr("Exists", None)), False),
    (_node_affinity(*_expr("In", "[node-a]")), True),
    (_node_affinity(*_expr("In", "[node-a]"), *_expr("In", "[node-b]")), False),
    (_node_affinity(*_expr("In", "[node-a]"), *_expr("In", "[node-a]")), True),
], ids=["not-in", "in-two", "exists", "in-one", "two-terms-two-hosts", "two-terms-one-host"])
def test_only_a_single_hostname_in_term_is_a_pin(pod_extra, pinned):
    assert _pin_gaps(pod_extra) is pinned


def test_node_name_and_hostname_node_selector_are_still_pins():
    head_node_name = ["      nodeName: node-a"]
    head_selector = ["      nodeSelector:", "        kubernetes.io/hostname: node-a"]
    for extra in (head_node_name, head_selector):
        head = [ln.replace("replicas: 1", "replicas: 2") for ln in _EXISTING] + extra + _HA_POD
        found = _scan(_changed("k8s/new.yaml", [], head, []))
        assert any("pinned to one hostname" in f.message for f in found)


def test_an_untouched_workload_in_a_changed_file_is_not_checked():
    service = ["---", "apiVersion: v1", "kind: Service", "metadata:", "  name: web"]
    diff = (
        "diff --git a/k8s/web.yaml b/k8s/web.yaml\nindex 2222222..3333333 100644\n"
        "--- a/k8s/web.yaml\n+++ b/k8s/web.yaml\n"
        f"@@ -{len(_EXISTING) + 1},4 +{len(_EXISTING) + 1},5 @@\n"
        + "".join(f" {ln}\n" for ln in service[:4])
        + f"+{service[4]}\n"
    )
    contents = {"k8s/web.yaml": "\n".join(_EXISTING + service) + "\n"}
    assert _scan(diff, contents) == ()


def test_a_file_without_content_or_that_does_not_parse_is_skipped():
    diff = (_CORPUS_DIR / "damaging_singleton_deployment.diff").read_text()
    path = parse_diff(diff)[0].file_path
    assert _scan(diff, {}) == ()
    assert _scan(diff, {path: "key: [unclosed\n"}) == ()


def test_lane_work_runs_the_check_for_the_named_repo_only():
    diff = (_CORPUS_DIR / "damaging_singleton_deployment.diff").read_text()

    def rules(repo: str) -> list[str]:
        return [f.rule_name for f in lane_work_findings(
            diff_text=diff, hunks=parse_diff(diff), file_contents=_new_file_contents(diff),
            base_line_counts={}, boxes=(), pr_title="Add web", pr_body="## Why\nAdds web.\n",
            repo=repo,
        )]

    assert RULE in rules(_REPO)
    assert RULE not in rules("someone/else")
    assert RULE not in rules("")
