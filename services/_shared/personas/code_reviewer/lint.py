"""Deterministic lint evidence for Elder reviews (#681, epic #707).

#707 measured Elder's RECALL at 1.8% against the corpus, and 0 of 24
critical-severity findings. Precision work (#708/#779) removes false
markings but adds no coverage. This module adds coverage the model cannot
reliably reproduce: a real linter over the changed files, whose findings
never hallucinate because they are not generated - they are measured.

Ruff, because it is already the fleet's Python linter (provisioned to every
repo via #995's standard `.pre-commit-config.yaml`) and grug already depends
on the binary - so this adds coverage with no new dependency and nothing
vendored.

WHAT IS SELECTED, AND WHY THAT CHANGED. This module originally ran ruff with
no `--select`, i.e. ruff's defaults. Measured against a file with five
planted vulnerabilities, those defaults caught 1 of 5 - missing SQL
injection, unsafe pickle, non-cryptographic randomness and an insecure hash.
It now selects flake8-bandit (`S`), flake8-bugbear (`B`) and the async checks
(`ASYNC`): 132 rules aimed squarely at the recall gap above, and 5 of 5 on
that same file. See `_SELECT`/`_IGNORE` for the licence position and the
measured basis for every exclusion.

An honest caveat that used to be stated the other way round: the fleet's
pre-commit adopts ruff's DEFAULTS, not `S`/`B`/`ASYNC`. So a finding from
this module is NOT "a rule the repo already adopted" - it is grug asserting
a rule the repo has not opted into. That is defensible because the finding
is MEASURED rather than generated (a `noqa` settles it in one line), but it
is a stronger claim than before and the finding text says so plainly instead
of borrowing authority it does not have.

WHY THIS IS NOT sast.py. `scan_semgrep` produces `Candidate`s that go
through the exploitability judge, which is correct for security findings.
Lint findings are not security claims and must not be judged for
exploitability - they are deterministic and precise by construction. So this
mirrors `scan_complexity` instead: it returns `Finding`s directly, and
dispatch merges them via `with_extra_findings` AFTER the verification pass
and refute gate, both of which exist to police MODEL judgment.

THE RUFF EXIT-CODE TRAP. Ruff exits **1 when it finds violations** - that is
success, not failure. Copying `scan_semgrep`'s `returncode != 0 -> return ()`
would discard every real result and degrade to a permanent silent zero, which
is the exact shape of the semgrep HOME-dir bug found live on 2026-07-13. Only
exit >= 2 is a genuine ruff error. Cache is disabled outright (`--no-cache`)
rather than repointing HOME, since the pods run readOnlyRootFilesystem as uid
10001 with --no-create-home and a cache write is the thing that crashed
semgrep there.

TEST FILES. Bandit-style rules about hardcoded secrets (S105/S106/S107),
`assert` (S101) and non-cryptographic randomness (S311) fire on fixtures,
fake tokens and seeded randomness, which is what test code is made of. A fake
`TOKEN = "abc123"` in a test file once raised a high-severity marking that
alone failed a PR's review check. Those rules are therefore dropped for test
files (see `_is_test_file`). Real committed secrets in tests are still caught
by the separate `secret_scan` source, which matches key SHAPES, not names.
Every other rule, and every rule in non-test files, is unchanged.

Diff-anchored like every other source: only violations on lines THIS PR
ADDED are reported, so Elder flags what the PR introduces rather than
pre-existing debt the author did not touch.

A `noqa` the PR itself added does not hide a finding (#1579): ruff runs with
`--ignore-noqa` and suppression_scope.py honors only the suppressions already
on the base. A finding whose `noqa` the PR added stays advisory and says so.
"""
from __future__ import annotations

import json
import ast
import logging
import os
import subprocess
import tempfile
from dataclasses import replace
from typing import NamedTuple

from personas.code_reviewer.diff_parser import DiffHunk
from personas.code_reviewer.persona import Finding
from personas.code_reviewer.suggestion import ruff_fix_line
from personas.code_reviewer.test_paths import is_test_file
from review_types import Severity  # single source (#250)
# Reuse the canonical added-lines walk rather than a third copy of it
# (standard-pattern-reuse-or-elect): complexity._changed_by_file already
# walks the unified diff body and returns new-side ADDED line numbers.
from personas.code_reviewer.complexity import _changed_by_file
from personas.code_reviewer.repo_ruff_policy import RepoRuffPolicy
from personas.code_reviewer.suppression_scope import (
    PR_ADDED_NOTE, record, ruff_scope,
)
from personas.code_reviewer.analyzer_sandbox import (
    SANDBOX_UNAVAILABLE, AnalyzerSkip, SandboxUnavailable, read_only_tree,
    run_analyzer, sandbox_env,
)

log = logging.getLogger("grug.code_reviewer.lint")

# OFF by default. A new finding source fires on EVERY PR fleet-wide, and the
# #707 lesson is that a speculative source is worse than none. Enable per
# environment once the acceptance rate is observed:
#   GRUG_LINT_EVIDENCE=ruff
# Mirrors sast.py's GRUG_SAST_ENGINE gate rather than inventing a new
# mechanism (standard-pattern-reuse-or-elect).
#
# TWO REASONS IT IS STILL OFF, both measured 2026-07-31 - recorded here so the
# next person does not re-run the same experiment:
#
# 1. `ruff` IS NOT IN THE RUNTIME IMAGE. Verified against the live consumer:
#    `exec: "ruff": executable file not found in $PATH`. So setting the env var
#    alone changes nothing - every call would take the FileNotFoundError path
#    below and return (). Shipping the binary is a prerequisite, not a detail.
#
# 2. ON THIS CODEBASE THE SELECTION FOUND NOTHING REAL. Run against
#    `services/` with the exact _SELECT/_IGNORE below: 127 findings, 34 outside
#    tests, and not ONE confirmable true positive on inspection.
#      S105/S106 (72) - fired on NAMES: `SECRET_HEADER` (a header name),
#                       `EXPOSED_SECRET` (one of grug's own SAST rule names).
#                       67 of 72 were in test files.
#      S608 (13)      - "SQL injection" on f-strings interpolating the module
#                       constant `TTL_LIVE`, with every user value bound via
#                       `%s`. Correct, safe code.
#      B023 (2)       - real pattern, but both closures are invoked
#                       SYNCHRONOUSLY inside the same loop iteration.
#      ASYNC (0)      - clean.
#
# The `B` family is the only one worth revisiting (5 source findings, all
# style-grade); `S` measured 0/29 and should be dropped from _SELECT before
# anyone turns this on. Left as-is rather than re-tuned blind: changing the
# selection without a fresh measurement is how the last speculative source got
# to 71% of all output (#767).
_ENABLED = os.getenv("GRUG_LINT_EVIDENCE", "").strip().lower() == "ruff"

_RULE = "lint-violation"

# Advisory, same as complexity: a lint nit must never be the thing that
# blocks a merge on its own.
_SEVERITY: Severity = "medium"

# --- rule selection: the RECALL fix -------------------------------------
#
# Ruff was previously invoked with NO `--select`, so it ran its DEFAULTS.
# MEASURED, not assumed (ruff 0.16, `--isolated`, against a file containing
# five planted vulnerabilities): the defaults caught 1 of the 5, and missed
# SQL injection (S608), unsafe pickle (S301), non-crypto randomness (S311)
# and an insecure hash (S324). Explicit `--select S` caught 5 of 5.
#
# (An earlier draft of this comment claimed the defaults were `E4,E7,E9,F`
# with zero security coverage. That is wrong for ruff 0.16 - the defaults
# are broader and do include some `S` rules, S110 among them. Recorded
# because a file whose premise is "measured, not generated" has no business
# carrying an unverified claim about its own tool.)
#
# Context for why this matters: #707 measured Elder's recall at 1.8% with 0
# of 24 critical findings caught, and grug's entire SAST layer is 10
# hand-written semgrep rules in ONE language.
#
# Ruff already vendors ports of flake8-bandit (73 security rules),
# flake8-bugbear (43 real-bug rules) and its async checks (16) - all under
# ruff's MIT licence, in a binary grug ALREADY depends on. Selecting them
# costs nothing and needs no vendoring.
#
# ATTRIBUTION: rule content originates in ruff (https://github.com/astral-sh/ruff,
# MIT), which ports flake8-bandit (Apache-2.0) and flake8-bugbear (MIT). We
# invoke the tool and map its output; no rule text is copied into this repo.
#
# NOT USED, deliberately: the semgrep community registry. The "Semgrep Rules
# License v1.0" is PROPRIETARY - it grants use for "internal business
# purposes" only, forbids distribution, and forbids making the rules
# "available to others as a service". grug is a public AGPL repo (vendoring
# = distribution) AND a GitHub App reviewing other people's repos (= as a
# service), so that registry is doubly off-limits. grug's own `grug-*` rules
# in services/webhook/sast_rules/ stay hand-written for exactly this reason.
_SELECT = "S,B,ASYNC"

# Measured against grug's own tree before choosing (4425 raw violations ->
# 125 after these exclusions, a 98% cut) - every entry here earned its place
# with a number, not a hunch:
#   S101 - `assert` used. 4284 of the 4425, and 4269 of those in tests,
#          where assert IS the idiom. On its own it is 97% of the noise.
#   B008 - function call in an argument default. FastAPI's `Depends()` is
#          exactly that and is the FRAMEWORK'S REQUIRED form, so this fires
#          on correct code across every route in services/api.
#   S603/S607 - subprocess call / partial executable path. Whether input is
#          trusted is not decidable from a diff, and grug shells out to
#          ruff/semgrep/gh on purpose. A known recurring false-positive
#          class; re-enable only with a trust model behind it.
_IGNORE = "S101,B008,S603,S607"

# Severity per rule family. A string-concatenated SQL query and a missing
# `strict=` on zip() are not the same event, and flattening both to "medium"
# is what makes a finding source easy to ignore wholesale.
_HIGH_PREFIXES = (
    "S1",   # hardcoded secrets/passwords (S105-S107), try-except-pass (S110)
    "S3",   # weak crypto / insecure hash / unsafe URL scheme (S31x, S32x)
    "S5",   # unsafe deserialisation + weak SSL/TLS defaults
    "S6",   # injection: SQL (S608), shell, Jinja autoescape off
    "S7",   # XML/XXE
)


# Rules that are idiomatic noise in test code: assert (S101), hardcoded
# password/token constants and arguments (S105-S107), seeded non-crypto
# random (S311). Dropped for test files only.
_TEST_NOISE_RULES = frozenset({"S101", "S102", "S105", "S106", "S107", "S311"})
_is_test_file = is_test_file  # kept: lint tests and callers use this name


def _severity_for(code: str) -> Severity:
    """`high` for the security families, `medium` for the rest.

    Deliberately prefix-based rather than an exhaustive per-code table: a
    ruff upgrade that adds S6xx rules should inherit the right severity
    automatically instead of silently defaulting to medium, which is the
    direction that loses a real finding.
    """
    if code.startswith("S") and any(code.startswith(p) for p in _HIGH_PREFIXES):
        return "high"
    return _SEVERITY


def _rule_name_for(code: str) -> str:
    """Machine-readable finding class, so the #595 scoreboard can measure
    precision PER CLASS. Everything used to be `lint-violation`, which made
    'security findings are accurate, style nits are noisy' impossible to
    see in the data - and therefore impossible to act on."""
    if code.startswith("ASYNC"):
        return "lint-async"
    if code.startswith("S"):
        return "lint-security"
    if code.startswith("B"):
        return "lint-bug"
    return _RULE


_TIMEOUT_S = 30
_MAX_SCAN_BYTES = 1_000_000
_MAX_FINDINGS = 20

# Ruff exit codes: 0 = clean, 1 = violations found (SUCCESS for us),
# >= 2 = ruff itself failed. See the module docstring.
_RUFF_ERROR_EXIT = 2


def _budget(file_contents: dict[str, str]) -> dict[str, str]:
    """Python files only, under a total byte budget, no path escapes."""
    kept: dict[str, str] = {}
    total = 0
    for path, text in sorted(file_contents.items()):
        if not path.endswith(".py"):
            continue
        if os.path.isabs(path) or ".." in path.split("/"):
            log.warning("lint_path_escape_skipped", extra={"path": path})
            continue
        size = len(text.encode("utf-8", "replace"))
        if total + size > _MAX_SCAN_BYTES:
            continue
        kept[path] = text
        total += size
    return kept


def _write(tmp: str, files: dict[str, str]) -> None:
    for path, text in files.items():
        dest = os.path.join(tmp, path)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "w", encoding="utf-8") as fh:
            fh.write(text)


class RuffHit(NamedTuple):
    """One ruff violation, with no diff anchoring applied."""

    path: str
    row: int
    code: str
    message: str


def scan_ruff(
    hunks: tuple[DiffHunk, ...], file_contents: dict[str, str],
    policy: RepoRuffPolicy | None = None,
    policy_dropped: list[int] | None = None,
    *,
    enabled: bool | None = None,
    timeout_s: float | None = None,
    strict: bool = False,
) -> tuple[Finding, ...]:
    """Ruff over the changed Python files, diff-anchored to added lines.

    Best-effort by contract: a missing binary, a real ruff error, a timeout or
    unparseable output all return () and log. Lint evidence is additive and
    must never break a review. `strict` (the analyzers.py runner, #1254)
    raises `AnalyzerSkip` with the reason instead, so the runner can record a
    skip rather than mistake a failed run for a clean one.

    `enabled` overrides the GRUG_LINT_EVIDENCE switch (the analyzer set in
    analyzers.py decides for itself); `timeout_s` lowers the time cap.
    """
    if not (_ENABLED if enabled is None else enabled):
        return ()
    if not file_contents:
        return ()
    kept = _budget(file_contents)
    if not kept:
        return ()
    added = _changed_by_file(hunks)
    if not added:
        return ()

    timeout = _TIMEOUT_S if timeout_s is None else min(_TIMEOUT_S, timeout_s)
    ran = _run_ruff(kept, timeout, strict)
    if ran is None:
        return ()
    results, prefix = ran
    return _map_results(results, prefix, added, file_contents, policy, policy_dropped)


def ruff_hits(
    file_contents: dict[str, str],
    timeout_s: float | None = None,
) -> tuple[RuffHit, ...]:
    """Every violation in the given Python files, whatever the diff touched.

    The deferred-finding re-check (#1477) measures a named file at the head,
    where the violation is on a line no PR added. Raises `AnalyzerSkip` when
    ruff could not run: that caller must not read a failed run as a clean one.
    A file over the byte budget is not scanned, so it raises the same way."""
    kept = _budget(file_contents)
    if len(kept) < len([p for p in file_contents if p.endswith(".py")]):
        raise AnalyzerSkip("over-budget")
    if not kept:
        return ()
    if timeout_s is not None and timeout_s < 5.0:
        raise AnalyzerSkip("budget")
    timeout = _TIMEOUT_S if timeout_s is None else min(_TIMEOUT_S, timeout_s)
    ran = _run_ruff(kept, timeout, strict=True)
    if ran is None:
        raise AnalyzerSkip("error")
    results, prefix = ran
    if not isinstance(results, list):
        raise AnalyzerSkip("unparseable")
    parsed = (_parse_result(r, prefix) for r in results)
    # Ruff runs with --ignore-noqa (#1579). With no PR here, every noqa at
    # the head is the repo's own, so it is honored as before.
    return tuple(
        RuffHit(*hit) for hit in parsed
        if hit is not None
        and ruff_scope(file_contents.get(hit[0]), hit[1], hit[2], set()) != "base"
    )


def _run_ruff(
    kept: dict[str, str], timeout: float, strict: bool,
) -> tuple[object, str] | None:
    """(parsed ruff JSON, temp dir prefix), or None when ruff did not finish.
    `strict` raises `AnalyzerSkip` with the reason instead of returning None."""
    try:
        with tempfile.TemporaryDirectory(prefix="grug-lint-") as tmp:
            _write(tmp, kept)
            # Read-only tree, scrubbed environment (#1254): ruff only parses
            # the copied files, and no pod secret reaches the child process.
            # --isolated stops ruff's walk up the tree finding a config above
            # the temp directory (#1574). --ignore-noqa stops a `noqa` the
            # PR wrote from hiding its own finding; suppression_scope puts
            # back the ones already on the base (#1579).
            with read_only_tree(tmp):
                proc = run_analyzer(
                    ["ruff", "check", "--isolated", "--select", _SELECT,
                     "--ignore", _IGNORE, "--ignore-noqa", "--output-format",
                     "json", "--no-cache", tmp],
                    scan_root=tmp, timeout=timeout, env=sandbox_env(tmp),
                )
            # ONLY >= 2 is an error. Exit 1 means violations were found and
            # stdout carries them - see the module docstring.
            if proc.returncode >= _RUFF_ERROR_EXIT:
                log.warning(
                    "lint_ruff_run_failed",
                    extra={
                        "returncode": proc.returncode,
                        "stderr": (proc.stderr or "")[-2000:],
                    },
                )
                return _degrade(strict, "error")
            return json.loads(proc.stdout or "[]"), tmp.rstrip("/") + "/"
    except SandboxUnavailable:
        # The kernel boundary cannot start here; the launcher already logged
        # why. Never run ruff without it (#1576).
        return _degrade(strict, SANDBOX_UNAVAILABLE)
    except FileNotFoundError:
        # WARNING, not info: reaching here means someone set
        # GRUG_LINT_EVIDENCE=ruff and is getting silent nothing, because the
        # binary is not in the image (measured 2026-07-31). An operator who
        # deliberately enabled a finding source deserves to see why it produced
        # none, rather than reading an info line nobody greps for.
        log.warning("lint_ruff_binary_missing_but_enabled")
        return _degrade(strict, "missing")
    except subprocess.TimeoutExpired:
        log.warning("lint_ruff_timeout", extra={"timeout_s": timeout})
        return _degrade(strict, "timeout")
    except (json.JSONDecodeError, ValueError) as e:
        log.warning("lint_ruff_unparseable", extra={"kind": type(e).__name__})
        return _degrade(strict, "unparseable")


def _degrade(strict: bool, reason: str) -> None:
    """None for the best-effort caller; a recorded skip for the strict one."""
    if strict:
        raise AnalyzerSkip(reason)


def _is_reportable(
    path: str, row: int, code: str, added: dict[str, set[int]]
) -> bool:
    """False for test-file noise rules and for pre-existing violations on
    lines this PR did not add."""
    if code in _TEST_NOISE_RULES and _is_test_file(path):
        return False
    return row in added.get(path, set())


def _map_results(
    results: object, prefix: str, added: dict[str, set[int]],
    file_contents: dict[str, str] | None = None,
    policy: RepoRuffPolicy | None = None,
    policy_dropped: list[int] | None = None,
) -> tuple[Finding, ...]:
    """Map ruff JSON to diff-anchored Findings. Tolerant of shape drift: a
    result missing a field is skipped, never fatal.

    `file_contents` (path -> scanned text) lets ruff's own fix ride along as the
    finding's suggestion when it is safe and confined to the flagged line
    (#1149); dispatch still checks it before offering a committable block."""
    if not isinstance(results, list):
        return ()
    findings: list[Finding] = []
    dropped_policy = 0
    for r in results:
        parsed = _parse_result(r, prefix)
        if parsed is None:
            continue
        path, row, code, msg = parsed
        if not _is_reportable(path, row, code, added):
            continue
        scope = ruff_scope((file_contents or {}).get(path), row, code,
                           added.get(path, set()))
        record("ruff", code, path, scope)
        if scope == "base":
            continue
        if policy and policy.drops(code, path):
            dropped_policy += 1
            continue
        finding = _finding(path, row, code, msg, file_contents, r.get("fix"))
        if scope == "pr_added":
            finding = replace(finding, severity="medium",
                              message=f"{finding.message} {PR_ADDED_NOTE}")
        findings.append(finding)
        if len(findings) >= _MAX_FINDINGS:
            log.info("lint_ruff_findings_capped", extra={"cap": _MAX_FINDINGS})
            break
    if dropped_policy:
        log.info("lint_ruff_policy_dropped", extra={"count": dropped_policy})
        if policy_dropped is not None:
            policy_dropped.append(dropped_policy)
    return tuple(findings)


def _fix_suggestion(fix: object, row: int, text: str | None) -> str | None:
    """Ruff's fix applied to line `row` of `text`, when it is one-line safe."""
    if text is None:
        return None
    lines = text.splitlines()
    if not 1 <= row <= len(lines):
        return None
    return ruff_fix_line(fix, row, lines[row - 1])


def _parse_result(r: object, prefix: str) -> tuple[str, int, str, str] | None:
    """(path, row, code, message) from one ruff JSON result, or None when a
    field is missing."""
    if not isinstance(r, dict):
        return None
    path = str(r.get("filename") or "")
    if path.startswith(prefix):
        path = path[len(prefix):]
    loc = r.get("location") or {}
    row = loc.get("row") if isinstance(loc, dict) else None
    code = r.get("code")
    msg = r.get("message")
    if not path or not isinstance(row, int) or not code or not msg:
        return None
    return path, row, code, msg


def _finding(
    path: str, row: int, code: str, msg: str,
    file_contents: dict[str, str] | None,
    fix: object = None,
) -> Finding:
    severity = _severity_for(code)
    if code == "S608" and file_contents and _s608_is_constant(file_contents.get(path, ""), row, path, file_contents):
        severity = "medium"
    if code == "S105" and file_contents and _s105_is_sql(file_contents.get(path, ""), row):
        severity = "medium"
    return Finding(
        file=path,
        line=row,
        severity=severity,
        rule_name=_rule_name_for(code),
        message=(
            f"ruff `{code}`: {msg}. Deterministic finding - MEASURED by "
            f"ruff (MIT), not generated by a model, so it cannot be a "
            f"hallucination. Disagree with the rule rather than with "
            f"whether the code matches it. Silence it with "
            f"`# noqa: {code}` and a reason if it is wrong here."
        ),
        suggestion=_fix_suggestion(fix, row, (file_contents or {}).get(path)),
        effort=None,
        check_output=f"{path}:{row}: {code} {msg}",
    )


def _s105_is_sql(source: str, row: int) -> bool:
    """True when the string assigned on `row` reads as a SQL statement: it
    opens with a statement keyword and also carries a clause keyword, so a
    passphrase that merely starts with a word like "with" keeps high
    severity. Repository code is parsed, never evaluated."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return False

    literals = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.lineno == row
    ]
    if len(literals) != 1:
        return False
    literal = literals[0]
    parts = literal.value.split(maxsplit=1)
    if len(parts) != 2 or parts[0].lower() not in {
        "select", "insert", "update", "delete", "with", "create", "alter", "drop",
        "merge", "upsert", "replace",
    }:
        return False
    if not {"from", "into", "set", "table", "as", "values", "where", "index", "view"} & set(
        parts[1].lower().replace("(", " ").replace(")", " ").split()
    ):
        return False
    return any(
        isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is literal
        for node in ast.walk(tree)
    )


def _s608_is_constant(
    source: str, row: int, path: str = "",
    file_contents: dict[str, str] | None = None,
) -> bool:
    """True when an expression ruff flagged on `row` is constant SQL by the
    rules of `_literal_sql`. This function only gathers the module-level
    assignments those rules may resolve names through (including one hop
    through `from module import NAME`), and picks the candidate expressions
    on `row`. Repository code is parsed, never evaluated."""
    tree = _parse(source)
    if tree is None:
        return False
    constants = _module_constants(tree)
    constants.update(_imported_constants(tree, path, file_contents or {}))
    for name in _rebound_names(tree):
        constants.pop(name, None)
    candidates = _s608_candidates(tree, row)
    return any(_literal_sql(candidate, constants) for candidate in candidates)


def _parse(source: str) -> ast.Module | None:
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError):
        # ValueError: text ast.parse cannot encode (a lone surrogate raises
        # UnicodeEncodeError). Unknown SQL keeps the high severity.
        return None


def _module_constants(tree: ast.Module) -> dict[str, ast.expr]:
    """Module-level assignments of `tree`, minus names bound more than once."""
    constants: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            value = node.value
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if isinstance(value, ast.expr):
                for target in targets:
                    if isinstance(target, ast.Name):
                        constants[target.id] = value
    for name in _rebound_names(tree):
        constants.pop(name, None)
    return constants


def _module_candidates(path: str, level: int, module: str | None) -> list[str]:
    """Paths the imported module may have in the scanned files: under each
    package root above the flagged file (absolute import) or relative to
    its directory (relative import)."""
    parts = path.split("/")[:-1]
    rel = (module or "").replace(".", "/")
    if level:
        base = parts[: len(parts) - (level - 1)] if level - 1 <= len(parts) else None
        roots = [base] if base is not None else []
    else:
        roots = [parts[:i] for i in range(len(parts) + 1)]
    found: list[str] = []
    for root in roots:
        stem = "/".join([*root, rel] if rel else root)
        found += [f"{stem}.py", f"{stem}/__init__.py"]
    return found


def _imported_constants(
    tree: ast.Module, path: str, file_contents: dict[str, str]
) -> dict[str, ast.expr]:
    """Names bound by `from <module> import NAME` whose module source is in
    `file_contents` and defines NAME as constant SQL there. One hop only: the
    value is replaced by a literal placeholder, since its own names mean
    nothing in the importing file. Star imports and missing sources yield
    nothing, so the finding stays high."""
    resolved: dict[str, ast.expr] = {}
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom):
            continue
        source = next((file_contents[c] for c in _module_candidates(path, node.level, node.module)
                       if c in file_contents), None)
        other = _parse(source) if source is not None else None
        if other is None:
            continue
        theirs = _module_constants(other)
        for alias in node.names:
            value = theirs.get(alias.name)
            if value is not None and _literal_sql(value, theirs):
                resolved[alias.asname or alias.name] = ast.Constant(value="")
    return resolved


def _binding_names(node: ast.AST) -> list[str]:
    """Every name `node` itself binds, by any statement or pattern form."""
    if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
        return [node.id]
    if isinstance(node, (ast.arg, ast.alias)):
        name = node.arg if isinstance(node, ast.arg) else (node.asname or node.name.split(".")[0])
        return [name]
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler,
                         ast.MatchAs, ast.MatchStar)):
        return [node.name] if node.name else []
    if isinstance(node, ast.MatchMapping):
        return [node.rest] if node.rest else []
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return list(node.names)
    return []


def _rebound_names(tree: ast.Module) -> set[str]:
    """Names bound more than once anywhere in the file (parameters, other
    scopes, augmented assignment, imports, ...). A module constant sharing
    such a name may be shadowed or rebound at the flagged row, so it is never
    resolved as constant (conservative: high severity)."""
    counts: dict[str, int] = {}
    for node in ast.walk(tree):
        for name in _binding_names(node):
            counts[name] = counts.get(name, 0) + 1
    return {name for name, n in counts.items() if n > 1}


def _s608_candidates(tree: ast.Module, row: int) -> list[ast.expr]:
    """The outermost expressions that start on `row`, plus the arguments of
    calls there. Sub-expressions are not candidates: the literal "SELECT " in
    `"SELECT " + table` or in an f-string is not the SQL ruff flagged."""
    candidates: list[ast.expr] = []

    def visit(node: ast.AST, inside: bool) -> None:
        # `node.lineno` is safe: the AST grammar makes lineno a required
        # attribute of every `ast.expr`, so `ast.parse` sets it on implicit
        # concatenations and f-string parts too. Nodes without a position
        # (contexts, operators) are not exprs and never reach this read.
        on_row = isinstance(node, ast.expr) and node.lineno == row
        assigned = isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
        if on_row and not inside and not assigned and isinstance(
            node, (ast.BinOp, ast.Constant, ast.Name, ast.JoinedStr)
        ):
            candidates.append(node)
        for child in ast.iter_child_nodes(node):
            visit(child, on_row and not isinstance(node, ast.Call))

    visit(tree, False)
    return candidates


def _literal_sql(
    node: ast.AST, constants: dict[str, ast.expr], seen: frozenset[str] = frozenset()
) -> bool:
    """True for literals, names in `constants` (module-level assignments)
    whose value is itself constant, `+` of constants, f-strings whose
    interpolated values are constant, and tuple, list, set or
    dict displays of constants. Calls never count, even with literal
    arguments: their return value is unknown."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (str, bytes, int, float, bool, type(None)))
    if isinstance(node, ast.Name):
        return node.id in constants and node.id not in seen and _literal_sql(
            constants[node.id], constants, seen | {node.id}
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _literal_sql(node.left, constants, seen) and _literal_sql(node.right, constants, seen)
    if isinstance(node, ast.JoinedStr):
        return all(_literal_sql(part, constants, seen) for part in node.values)
    if isinstance(node, ast.FormattedValue):
        return node.format_spec is None and _literal_sql(node.value, constants, seen)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_literal_sql(item, constants, seen) for item in node.elts)
    if isinstance(node, ast.Dict):
        return all(key is not None and _literal_sql(key, constants, seen) and
                   _literal_sql(value, constants, seen)
                   for key, value in zip(node.keys, node.values, strict=True))
    return False
