"""Deterministic check for a Kubernetes workload that ships without the HA bar.

The fleet that runs on this cluster set one availability bar for every
Deployment or StatefulSet a pull request adds or changes: at least two
replicas, required hostname anti-affinity or a `DoNotSchedule` hostname
topology spread, a PodDisruptionBudget, and no hostname pin or node-local
state. A workload that cannot meet it carries a ticketed exemption comment
in its own document: `# ha-exempt: <reason> (infra#N)`.

One medium `ha-bar` finding per workload document the diff adds, or adds a
line to at or under a key the bar reads (`HA_KEYS`), naming each gap. A
change to only an image, env value or annotation is not a change to the
workload's availability, so it raises nothing. Advisory: medium never
blocks. The PDB gap is reported only for a workload this PR adds, because a
PDB for an existing workload may live in a file the PR does not touch, and
reading it would cost an API call.
Leader election for a single writer cannot be seen in a manifest, so the
message names it and the review does not check it.

Applies to repositories whose owner is in `HA_OWNERS`. Reads only the head
contents of the changed files the review already fetched; a file without
content, or one that does not parse as YAML, is skipped, never guessed at.

Pure: hunks and file contents in; findings out.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

import yaml

from personas.code_reviewer.diff_parser import DiffHunk, added_lines
from personas.code_reviewer.persona import Finding

RULE = "ha-bar"
HA_OWNERS: frozenset[str] = frozenset({"quadseven"})
WORKLOAD_KINDS = frozenset({"Deployment", "StatefulSet"})
HOSTNAME_KEY = "kubernetes.io/hostname"
# `matchFields` selects a node by `metadata.name`, the same pin as the label.
_NODE_KEYS = frozenset({HOSTNAME_KEY, "metadata.name"})
# Keys the HA bar reads. A diff to an existing workload that adds no line at
# or under one of these (an image, env or annotation change) leaves its
# availability as it was, so the check stays silent.
HA_KEYS = frozenset({
    "replicas", "affinity", "topologySpreadConstraints", "nodeSelector", "nodeName",
    "volumes", "volumeClaimTemplates",
})
MIN_REPLICAS = 2
# Bounds, so one crafted file cannot make the check costly.
MAX_FILE_BYTES = 512_000
MAX_DOCS = 200

_DOC_SEPARATOR_RE = re.compile(r"^---\s*(?:#.*)?$")
_EXEMPT_RE = re.compile(r"#\s*ha-exempt:\s*(?P<rest>.*)$")
# A ticket: `#N`, `name#N` or `owner/name#N`.
_TICKET_RE = re.compile(r"(?:\b(?:[\w.-]+/)?[\w.-]+)?#\d+\b")


@dataclass(frozen=True, slots=True)
class _Doc:
    """One YAML document of a file: its parsed value and 1-based line span."""

    value: object
    start: int
    end: int
    text: str


def applies(repo: str) -> bool:
    """The check runs for `owner/name` repositories in `HA_OWNERS`."""
    owner = (repo or "").partition("/")[0].lower()
    return owner in HA_OWNERS


def _is_yaml(path: str) -> bool:
    return path.lower().endswith((".yaml", ".yml"))


def _split_docs(text: str) -> list[_Doc]:
    """The documents of a multi-document YAML file, with their line spans.
    Raises `yaml.YAMLError` on a document that does not parse."""
    lines = text.splitlines()
    spans: list[tuple[int, int]] = []
    start = 1
    for i, line in enumerate(lines, start=1):
        if _DOC_SEPARATOR_RE.match(line):
            if i > start:
                spans.append((start, i - 1))
            start = i + 1
    if start <= len(lines):
        spans.append((start, len(lines)))
    docs: list[_Doc] = []
    for lo, hi in spans[:MAX_DOCS]:
        body = "\n".join(lines[lo - 1:hi])
        docs.append(_Doc(yaml.safe_load(body), lo, hi, body))
    return docs


def _get(obj: object, *keys: str) -> object:
    for key in keys:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _as_list(obj: object) -> list:
    return obj if isinstance(obj, list) else []


def _labels_match(selector: object, labels: object) -> bool:
    match = _get(selector, "matchLabels")
    if not isinstance(match, dict) or not match or not isinstance(labels, dict):
        return False
    return all(labels.get(k) == v for k, v in match.items())


def _spread(pod: object) -> bool:
    anti = _get(pod, "affinity", "podAntiAffinity", "requiredDuringSchedulingIgnoredDuringExecution")
    if any(_get(t, "topologyKey") == HOSTNAME_KEY for t in _as_list(anti)):
        return True
    return any(
        _get(c, "topologyKey") == HOSTNAME_KEY and _get(c, "whenUnsatisfiable") == "DoNotSchedule"
        for c in _as_list(_get(pod, "topologySpreadConstraints"))
    )


def _hostname_pin(pod: object) -> bool:
    if _get(pod, "nodeName"):
        return True
    selector = _get(pod, "nodeSelector")
    if isinstance(selector, dict) and HOSTNAME_KEY in selector:
        return True
    # Terms are ORed, so required node affinity pins only when every term
    # names the same single host with `In`. `NotIn`, `Exists` and a list of
    # hosts leave the pod free to move.
    terms = _as_list(_get(pod, "affinity", "nodeAffinity", "requiredDuringSchedulingIgnoredDuringExecution", "nodeSelectorTerms"))
    hosts: set[str] = set()
    for term in terms:
        single = [
            str(values[0])
            for expr in _as_list(_get(term, "matchExpressions")) + _as_list(_get(term, "matchFields"))
            if _get(expr, "key") in _NODE_KEYS and _get(expr, "operator") == "In"
            and len(values := _as_list(_get(expr, "values"))) == 1
        ]
        if not single:
            return False
        hosts.update(single)
    return len(hosts) == 1


def _node_local_state(workload: dict, pod: object) -> bool:
    if any(isinstance(v, dict) and "hostPath" in v for v in _as_list(_get(pod, "volumes"))):
        return True
    return any(
        "local" in str(_get(t, "spec", "storageClassName") or "").lower()
        for t in _as_list(_get(workload, "spec", "volumeClaimTemplates"))
    )


def _hpa_min(name: str, all_docs: Iterable[object]) -> int:
    best = 0
    for doc in all_docs:
        if _get(doc, "kind") != "HorizontalPodAutoscaler":
            continue
        if _get(doc, "spec", "scaleTargetRef", "name") != name:
            continue
        low = _get(doc, "spec", "minReplicas")
        best = max(best, low if isinstance(low, int) else 1)
    return best


def _has_pdb(labels: object, all_docs: Iterable[object]) -> bool:
    return any(
        _get(doc, "kind") == "PodDisruptionBudget" and _labels_match(_get(doc, "spec", "selector"), labels)
        for doc in all_docs
    )


def _gaps(workload: dict, all_docs: list[object], *, new: bool) -> list[str]:
    spec = _get(workload, "spec")
    pod = _get(spec, "template", "spec")
    name = str(_get(workload, "metadata", "name") or "")
    gaps: list[str] = []
    replicas = _get(spec, "replicas")
    count = replicas if isinstance(replicas, int) else (1 if replicas is None else MIN_REPLICAS)
    if max(count, _hpa_min(name, all_docs)) < MIN_REPLICAS:
        gaps.append(f"replicas {count}, under {MIN_REPLICAS}")
    if not _spread(pod):
        gaps.append("no required hostname anti-affinity or DoNotSchedule hostname topology spread")
    if new and not _has_pdb(_get(spec, "template", "metadata", "labels"), all_docs):
        gaps.append("no PodDisruptionBudget in this PR selects its pods")
    if _hostname_pin(pod):
        gaps.append("pinned to one hostname")
    if _node_local_state(workload, pod):
        gaps.append("node-local state (hostPath or a local storage class)")
    return gaps


def _exemption(doc_text: str) -> str | None:
    """'ticketed', 'unticketed', or None for no `ha-exempt` comment."""
    for line in doc_text.splitlines():
        m = _EXEMPT_RE.search(line)
        if m:
            return "ticketed" if _TICKET_RE.search(m.group("rest")) else "unticketed"
    return None


def _message(kind: str, name: str, gaps: list[str], exemption: str | None) -> str:
    listed = "; ".join(gaps)
    head = f"{kind} `{name}` does not meet the HA bar: {listed}."
    if exemption == "unticketed":
        head += " Its `ha-exempt` comment names no ticket."
    return (
        head + " Every new or changed workload runs at least two replicas spread across "
        "nodes, has a PodDisruptionBudget, keeps state in a replicated store rather than "
        "on a node, and runs a single writer behind a leader lease. A pod-delete "
        "continuity probe with zero failed requests belongs in its acceptance. If the "
        "workload cannot meet the bar, say why in its manifest as "
        "`# ha-exempt: <reason> (infra#N)` with a ticket that tracks it."
    )


def _added_yaml_lines(hunks: tuple[DiffHunk, ...]) -> dict[str, dict[int, str]]:
    added: dict[str, dict[int, str]] = {}
    for hunk in hunks:
        if _is_yaml(hunk.file_path):
            added.setdefault(hunk.file_path, {}).update(added_lines(hunk))
    return added


def _parse_yaml_files(file_contents: dict[str, str]) -> dict[str, list[_Doc]]:
    parsed: dict[str, list[_Doc]] = {}
    for path, text in file_contents.items():
        if not _is_yaml(path) or not text or len(text) > MAX_FILE_BYTES:
            continue
        try:
            parsed[path] = _split_docs(text)
        except yaml.YAMLError:
            continue
    return parsed


def _content_lines(doc: _Doc) -> list[int]:
    return [
        n for n, ln in enumerate(doc.text.splitlines(), start=doc.start)
        if ln.strip() and not ln.lstrip().startswith("#")
    ]


_KEY_RE = re.compile(r"""^(?P<key>[^\s:#'"][^:#]*?|"[^"]*"|'[^']*')\s*:(?:\s|$)""")


def _ha_lines(doc: _Doc) -> set[int]:
    """Line numbers of `doc` that sit at or under a key in `HA_KEYS`, read
    from indentation. Erring wide only keeps a finding the check would have
    raised before, so a flow-style or odd layout cannot hide one."""
    out: set[int] = set()
    stack: list[tuple[int, str]] = []  # (column, key) of open mappings
    for n, line in enumerate(doc.text.splitlines(), start=doc.start):
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        col = len(line) - len(stripped)
        dash = stripped.startswith("- ") or stripped == "-"
        # A list item belongs to the key at its own column or left of it.
        while stack and (stack[-1][0] > col or (stack[-1][0] == col and not dash)):
            stack.pop()
        if dash:
            body = stripped[1:].lstrip()
            col += len(stripped) - len(body)
            stripped = body
        m = _KEY_RE.match(stripped)
        if m:
            stack.append((col, m.group("key").strip("\"'")))
        if any(k in HA_KEYS for _, k in stack):
            out.add(n)
    return out


def _doc_finding(
    path: str, doc: _Doc, lines: dict[int, str], all_docs: list[object],
) -> Finding | None:
    """The finding for one YAML document, or None when it is not a whole
    workload, the diff does not touch it, the diff to an existing workload
    touches no key in `HA_KEYS`, it carries a ticketed exemption, or it
    meets the bar."""
    value = doc.value
    if not isinstance(value, dict) or value.get("kind") not in WORKLOAD_KINDS:
        return None
    if not isinstance(_get(value, "spec", "template", "spec"), dict):
        return None  # a partial patch, not a whole workload
    touched = sorted(n for n in lines if doc.start <= n <= doc.end)
    exemption = _exemption(doc.text)
    if not touched or exemption == "ticketed":
        return None
    new = all(n in lines for n in _content_lines(doc))
    if not new and not _ha_lines(doc).intersection(touched):
        return None
    gaps = _gaps(value, all_docs, new=new)
    if not gaps:
        return None
    return Finding(
        file=path,
        line=touched[0],
        severity="medium",
        rule_name=RULE,
        message=_message(str(value["kind"]), str(_get(value, "metadata", "name") or "?"), gaps, exemption),
        suggestion=None,
        effort="moderate",
        category="stability",
    )


def scan_ha_bar(
    hunks: tuple[DiffHunk, ...], file_contents: dict[str, str], *, repo: str,
) -> tuple[Finding, ...]:
    """One advisory finding per added or changed workload missing the HA bar."""
    if not applies(repo):
        return ()
    added = _added_yaml_lines(hunks)
    if not added:
        return ()
    parsed = _parse_yaml_files(file_contents)
    all_docs = [d.value for docs in parsed.values() for d in docs]
    findings = (
        _doc_finding(path, doc, lines, all_docs)
        for path, lines in added.items()
        for doc in parsed.get(path, ())
    )
    return tuple(f for f in findings if f is not None)
