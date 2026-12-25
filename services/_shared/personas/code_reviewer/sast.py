"""SAST detection tracer for Elder — clear-text-secret-log (#400, ADR-0006).

The vendor-neutral RECALL layer: `scan_candidates` finds candidate vuln sites
in the diff deterministically (a builtin detector for ONE class here — the
heavy Semgrep OSS engine slots in behind this same boundary at #401). The
PRECISION layer (the LLM exploitability judge that keeps/suppresses each
candidate with a reason) lives in `sast_judge.py`; kept candidates become
ordinary `Finding`s that flow through the EXISTING anti-hallucination filter
(`evaluate_diff`) + advisory/blocking publish path — no parallel posting.

Design split (ADR-0006 "SAST recall + LLM precision"): the detector is
deliberately LIBERAL — it flags BOTH a real secret reaching a log sink AND the
#391 public-config-path log (logging an SSM PARAM NAME). Discriminating those
is the judge's job, not the detector's. A detector miss is unrecoverable
(no candidate -> no finding); a detector over-flag is recovered by the judge.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from typing import Callable, Optional, cast

import private_code
from llm_backend import BackendConfig
from llm_client import (
    JUDGE_BATCH_SIZE, FindingJudgement, Hunk, JudgeFindingRepr, PrContext,
    _cave_judge_config, _review_deadline, judge_findings,
)
from review_evidence import assemble_evidence, without_author_text

from .analyzer_sandbox import SandboxUnavailable, read_only_tree, run_analyzer, sandbox_env, without_engine_config
from .complexity import _changed_by_file
from .diff_parser import added_lines, DiffHunk
from .persona import Finding
from .suppression_scope import PR_ADDED_NOTE, opengrep_scope, record

log = logging.getLogger(f"{os.getenv('DD_SERVICE', 'grug')}.persona.code_reviewer.sast")

# The one class this tracer covers. Kept as a constant so the judge + tests +
# the (future) engine share one spelling.
CLEARTEXT_SECRET_LOG = "cleartext-secret-log"

# Committed-secret class (#436). Defined here (not in secret_scan) so the judge
# can special-case it without importing secret_scan, which would cycle
# (secret_scan imports Candidate from this module). secret_scan re-imports it.
EXPOSED_SECRET = "exposed-secret"
# The in-cluster judge's time for all secret findings of one Guard run: the
# scanner's cap of 100 is four calls. With the calls for the other findings
# after it, Guard's job stays inside the queue's 900-second lease.
_SECRET_JUDGE_SECONDS = 300.0

# IaC misconfiguration class (#447). Defined here (not in iac_scan) for the same
# no-cycle reason as EXPOSED_SECRET; iac_scan re-imports it.
IAC_MISCONFIG = "iac-misconfig"

# A logging / print SINK on an added line. Covers the stdlib + common logger
# idioms (`logging.info`, `log.warning`, `logger.debug`, `self.log.error`) and
# bare `print(`. Deliberately broad — the judge filters non-exploitable hits.
_SINK_RE = re.compile(
    r"(?:\b(?:logging|log|logger|_log|self\.log|LOG)\s*\.\s*"
    r"(?:debug|info|warning|warn|error|exception|critical)\s*\()"
    r"|(?:\bprint\s*\()"
)

# A SECRET-ish token: a name/keyword that suggests a credential is in scope on
# the line. Matches identifiers AND substrings inside an f-string/format. The
# judge decides whether the secret VALUE (vs a public name/path) actually
# reaches the sink.
_SECRET_TOKEN_RE = re.compile(
    r"(?i)(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|"
    r"secret[_-]?key|private[_-]?key|credential|client[_-]?secret|auth[_-]?token)"
)


@dataclass(frozen=True, slots=True)
class Candidate:
    """One detected candidate vuln site, pre-judgement. `(file, line)` map to a
    real added diff line (so a kept candidate passes the anti-hallucination
    filter). `snippet` is the offending added line (for the judge + the finding
    message). `vuln_class` groups it (benchmark + future multi-class).
    `pr_added_suppression` marks a candidate whose `nosemgrep` the PR itself
    added: it is still judged, but publishes as advisory (#1579)."""

    vuln_class: str
    file: str
    line: int
    snippet: str
    pr_added_suppression: bool = False


def _added_lines(hunk: DiffHunk) -> list[tuple[int, str]]:
    """[(new_side_line_number, added_text)] for each ADDED line in a hunk:
    the one walk in `diff_parser.added_lines`, so an added line whose
    content starts with `++` is neither dropped nor shifts the numbering of
    everything after it."""
    return added_lines(hunk)


def _is_cleartext_secret_log(text: str) -> bool:
    """True when an added line both calls a log/print SINK and references a
    secret-ish token — the recall heuristic for this class."""
    return bool(_SINK_RE.search(text) and _SECRET_TOKEN_RE.search(text))


def scan_builtin(hunks: tuple[DiffHunk, ...]) -> tuple[Candidate, ...]:
    """Pure builtin detector for clear-text-secret-log over the diff hunks
    (#400). The zero-dependency engine + the fallback when Semgrep is absent.

    Returns one Candidate per added line that looks like a secret reaching a
    log sink. LIBERAL by design — the judge does the exploitability
    discrimination. Line numbers are real new-side numbers in the hunk's
    `new_lines`, so a kept candidate survives `evaluate_diff`'s
    anti-hallucination filter. No IO, no logging — deterministic + unit-tested.
    """
    candidates: list[Candidate] = []
    for hunk in hunks:
        for lineno, text in _added_lines(hunk):
            if _is_cleartext_secret_log(text):
                candidates.append(
                    Candidate(
                        vuln_class=CLEARTEXT_SECRET_LOG,
                        file=hunk.file_path,
                        line=lineno,
                        snippet=text.strip(),
                    )
                )
    return tuple(candidates)


# Engine selection (ADR-0006 vendor-neutral boundary). `opengrep` = the OSS
# engine over the vendored offline rules (#401, full class coverage); `builtin`
# = the #400 zero-dep detector. Config value, never an import — the vendor stays
# swappable. Default `builtin` so a misconfig/absent-engine degrades to the
# safe zero-dep path rather than failing the review.
_ENGINE = os.getenv("GRUG_SAST_ENGINE", "builtin").strip().lower()
# Rules are WEBHOOK-OWNED (vendored under services/webhook/sast_rules/; the
# api never runs the opengrep engine). Post-extraction (#77) this shared module
# can't reach them via __file__, so resolve from the service's working dir
# (pods run WORKDIR /app; tests run from the service dir), with an env escape
# hatch. A missing dir degrades exactly like a missing opengrep binary: () + log.
_RULES_DIR = os.getenv(
    "GRUG_SAST_RULES_DIR", os.path.join(os.getcwd(), "sast_rules")
)
# AC5 cost bound: cap the bytes opengrep scans per review so a huge PR can't blow
# review latency. Files beyond the budget are skipped + logged (never silently).
_MAX_SCAN_BYTES = 1_000_000
_OPENGREP_TIMEOUT_S = 60


def _added_lines_by_file(hunks: tuple[DiffHunk, ...]) -> dict[str, set[int]]:
    """file_path -> the new-side line numbers the PR added/changed (the hunks'
    `new_lines`). Used to keep only Semgrep findings on lines THIS PR touched —
    a PR review flags what the PR introduces, not pre-existing code (and GitHub
    inline comments only attach to diff lines anyway)."""
    out: dict[str, set[int]] = {}
    for h in hunks:
        out.setdefault(h.file_path, set()).update(h.new_lines)
    return out


def _budget_files(file_contents: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """Select files within the byte budget (AC5). Returns (kept, skipped). Sorted
    by size so a few huge files don't starve the rest. Skipped files are returned
    so the caller logs them — a silent truncation reads as 'scanned everything'."""
    kept: dict[str, str] = {}
    skipped: list[str] = []
    total = 0
    for path, content in sorted(file_contents.items(), key=lambda kv: len(kv[1])):
        size = len(content.encode("utf-8", "ignore"))
        if total + size > _MAX_SCAN_BYTES:
            skipped.append(path)
            continue
        kept[path] = content
        total += size
    return kept, skipped


def _write_scan_files(tmp: str, kept_files: dict[str, str]) -> None:
    """Materialize the budgeted head-SHA file contents under `tmp` for the
    opengrep subprocess to scan."""
    tmp_real = os.path.realpath(tmp)
    for path, content in kept_files.items():
        dest = os.path.join(tmp, path)
        # Containment guard: `path` is PR-controlled (from the diff's
        # `+++ b/<path>`). A crafted `../../etc/foo` would escape the
        # temp dir into an arbitrary write — refuse anything that does
        # not resolve to UNDER tmp (defensive even though the pod is
        # readOnlyRootFilesystem + non-root).
        dest_real = os.path.realpath(dest)
        if dest_real != tmp_real and not dest_real.startswith(tmp_real + os.sep):
            log.warning("sast_opengrep_path_escape_skipped", extra={"path": path})
            continue
        os.makedirs(os.path.dirname(dest) or tmp, exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(content)


def _opengrep_home_env(scan_tmp: str) -> dict[str, str]:
    """Writable home for source runs using the upstream opengrep bundle.

    `GRUG_SAST_CACHE_DIR` avoids repeating the runtime extraction (#865).
    The container image ships the extracted runtime and the launcher gives
    each scan its own private home (#1576).
    """
    cache = os.getenv("GRUG_SAST_CACHE_DIR", "").strip()
    if cache:
        try:
            os.makedirs(cache, exist_ok=True)
            if os.access(cache, os.W_OK):
                return {"HOME": cache,
                        "XDG_CACHE_HOME": os.path.join(cache, ".cache")}
            log.warning("sast_cache_dir_not_writable", extra={"dir": cache})
        except OSError:
            log.warning("sast_cache_dir_unusable", extra={"dir": cache},
                        exc_info=True)
    return {"HOME": scan_tmp,
            "XDG_CACHE_HOME": os.path.join(scan_tmp, ".cache")}


def scan_opengrep(
    hunks: tuple[DiffHunk, ...], file_contents: dict[str, str], *,
    scan_report: Callable[[dict, str, set[str]], None] | None = None,
) -> tuple[Candidate, ...]:
    """Semgrep OSS engine over the vendored offline rules (#401). Writes the
    changed files to a temp dir, runs `opengrep scan --config <rules>` (NO
    network — registry refs are refused), maps each result to a Candidate via
    the rule's `metadata.vuln_class`, and keeps only findings on lines THIS PR
    added (so we flag what the PR introduces, not pre-existing code).

    Best-effort: a missing opengrep binary, a non-zero exit, a timeout, or
    unparseable output returns () + logs — SAST is additive and must never
    break the review (the dispatch caller also guards). file_contents is the
    head-SHA content of changed files (#336); without it Semgrep has nothing
    to scan -> ().
    """
    if not file_contents:
        return ()
    kept_files, skipped = _budget_files(without_engine_config(file_contents))
    if skipped:
        log.info("sast_opengrep_files_skipped_over_budget", extra={"skipped": len(skipped)})
    if not kept_files:
        return ()
    # The rules dir is resolved from the service cwd post-#77 (ADR-0014) -
    # a wrong working directory is a REAL misconfiguration class now, and
    # opengrep without rules = the security scanner silently finding
    # nothing. Fail loudly-and-degrade with a dedicated, monitorable line
    # (the missing-BINARY sibling below already has one).
    if not os.path.isdir(_RULES_DIR):
        log.error("sast_opengrep_rules_dir_missing", extra={"rules_dir": _RULES_DIR})
        return ()
    added = _added_lines_by_file(hunks)
    pr_added = _changed_by_file(hunks)
    try:
        with tempfile.TemporaryDirectory(prefix="grug-sast-") as tmp:
            scan_root = os.path.join(tmp, "scan")
            os.makedirs(scan_root)
            _write_scan_files(scan_root, kept_files)
            # Keep the writable home outside the scan tree. The deployed
            # launcher gives it private scratch and an immutable runtime.
            # --disable-nosem: a `nosemgrep` in the scanned files is
            # PR-controlled, so the engine must not honor it on its own;
            # suppression_scope keeps only the ones on the base (#1579).
            home = _opengrep_home_env(os.path.join(tmp, "home"))
            os.makedirs(home["HOME"], exist_ok=True)
            with read_only_tree(scan_root):
                proc = run_analyzer(
                    ["opengrep", "scan", "--config", _RULES_DIR, "--json", "--quiet",
                     "--disable-version-check", "--no-rewrite-rule-ids",
                     "--disable-nosem", "--no-git-ignore", scan_root],
                    scan_root=scan_root, rules_dir=_RULES_DIR, timeout=_OPENGREP_TIMEOUT_S,
                    env=sandbox_env(home["HOME"], home),
                )
            if proc.returncode != 0:
                # Version-dependent, opengrep can exit non-zero AND emit
                # parseable-but-empty JSON - without this check that
                # degrades to a silent zero-findings scan. Keep enough stderr
                # to actually diagnose: the old 200-char cap hid the failing
                # path of the exact home-dir crash this env fix addresses.
                log.warning(
                    "sast_opengrep_run_failed",
                    extra={
                        "kind": "NonZeroExit",
                        "returncode": proc.returncode,
                        "rules_dir": _RULES_DIR,
                        "stderr": (proc.stderr or "")[-2000:],
                    },
                )
                return ()
            data = json.loads(proc.stdout)
            tmp_prefix = scan_root.rstrip("/") + "/"
            # A per-file parse failure lands in `errors` while the process
            # still exits 0 with a well-formed `results` array. Reading only
            # `results` turns "could not scan this file" into "scanned it and
            # it was clean" - opposite facts that look identical, and the
            # failure lands on exactly the files the YAML rules target
            # (Helm-templated manifests, Jinja-templated Ansible: `{{ }}` is
            # not valid YAML). Report it rather than fail the review - those
            # files are legitimately unparseable and blocking on them would
            # make the scanner unusable - but never stay silent about reduced
            # coverage.
            _log_unscanned_files(data, tmp_prefix, set(kept_files))
            if scan_report is not None:
                scan_report(data, tmp_prefix, set(kept_files))
    except SandboxUnavailable:
        # Fail closed (#1576): no scan without the kernel boundary.
        log.warning("sast_opengrep_sandbox_unavailable")
        return ()
    except FileNotFoundError:
        log.warning("sast_opengrep_binary_missing")
        return ()
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as e:
        log.warning("sast_opengrep_run_failed", extra={"kind": type(e).__name__})
        return ()

    return _map_opengrep_results(data, added, tmp_prefix, kept_files, pr_added)


def _log_unscanned_files(data: dict, tmp_prefix: str, staged: set[str]) -> None:
    """Report coverage the engine did not deliver. Two different silences.

    1. `errors` - rule/IO failures the engine does name. Cheap to surface and
       previously dropped on the floor.

    2. Files the engine NEVER SCANNED. This is the serious one, and it is
       invisible without comparing against what we staged. Measured against the
       real engine on 2026-08-15: four files staged, `paths.scanned` came back
       with ONE, `errors` came back EMPTY. A Swift file, an unknown extension
       and an oversized file were all dropped without a word.

       That silence hits whole LANGUAGES, not stray files - a Swift repo gets a
       green review having been scanned not at all - which is the same shape as
       the ruleset that matched nothing, one level further down. "Scanned and
       clean" and "never looked at" are opposite facts and the JSON renders
       them identically unless you do this comparison.

    Neither case fails the review: files legitimately fall outside an engine's
    languages, and blocking on that would make the scanner unusable. But a
    review that covered less than it claims must say so.
    """
    errors = data.get("errors") or []
    if errors:
        detail = []
        for e in errors:
            path = (e.get("path") or "").replace(tmp_prefix, "", 1)
            detail.append(
                f"{path or '<no path>'}: {e.get('message') or e.get('type') or 'unknown'}"
            )
        log.warning(
            "sast_opengrep_files_unscanned",
            extra={"count": len(detail), "files": detail[:20]},
        )

    scanned_raw = (data.get("paths") or {}).get("scanned") or []
    scanned = {str(p).replace(tmp_prefix, "", 1) for p in scanned_raw}
    missed = sorted(staged - scanned)
    if missed:
        log.warning(
            "sast_opengrep_files_not_scanned",
            extra={
                "count": len(missed),
                "staged": len(staged),
                "files": missed[:20],
            },
        )


def _map_opengrep_results(
    data: dict, added: dict[str, set[int]], tmp_prefix: str,
    files: dict[str, str] | None = None,
    pr_added: dict[str, set[int]] | None = None,
) -> tuple[Candidate, ...]:
    """Map raw semgrep JSON results to Candidates: strip the temp-dir prefix
    back to repo-relative paths, require the rule's metadata.vuln_class, and
    keep only findings on lines THIS PR added/changed.

    `files` and `pr_added` (the PR's added lines, not context) scope inline
    `nosemgrep` comments (#1579): a base one drops the candidate, one the PR
    added marks it."""
    candidates: list[Candidate] = []
    for r in data.get("results", []):
        rel = r.get("path", "")
        if rel.startswith(tmp_prefix):
            rel = rel[len(tmp_prefix):]
        line = (r.get("start") or {}).get("line")
        vuln_class = (r.get("extra", {}).get("metadata") or {}).get("vuln_class")
        if not (rel and line and vuln_class):
            continue
        if line not in added.get(rel, set()):
            continue
        rule_id = str(r.get("check_id") or vuln_class)
        scope = opengrep_scope((files or {}).get(rel), line, rule_id,
                               (pr_added or {}).get(rel, set()))
        record("opengrep-sast", rule_id, rel, scope)
        if scope == "base":
            continue
        snippet = (r.get("extra", {}).get("lines") or "").strip()
        candidates.append(Candidate(vuln_class=vuln_class, file=rel, line=line, snippet=snippet,
                                    pr_added_suppression=scope == "pr_added"))
    return tuple(candidates)


def scan_candidates(
    hunks: tuple[DiffHunk, ...],
    file_contents: dict[str, str] | None = None,
    engine: str | None = None,
    *, scan_report: Callable[[dict, str, set[str]], None] | None = None,
) -> tuple[Candidate, ...]:
    """The vendor-neutral detection boundary (ADR-0006). Dispatches to the
    configured engine: Semgrep OSS over the vendored rules (`engine="semgrep"`,
    the #401 full-class engine — needs `file_contents`) or the #400 zero-dep
    builtin (default). `engine` defaults to `GRUG_SAST_ENGINE`. The judge +
    merge + publish downstream are engine-agnostic, so swapping the engine here
    is the only change #401 makes."""
    eng = (engine or _ENGINE).strip().lower()
    # "semgrep" kept as an accepted alias (#858): the engine was renamed, and a
    # manifest that still says semgrep must keep scanning rather than silently
    # degrade to the builtin engine - a quiet downgrade of a security control is
    # exactly the failure mode this file already warns about elsewhere.
    if eng in ("opengrep", "semgrep") and file_contents:
        if scan_report is not None:
            return scan_opengrep(hunks, file_contents, scan_report=scan_report)
        return scan_opengrep(hunks, file_contents)
    return scan_builtin(hunks)


# Secret-leak severity. "high" lives in the blocking partition, so an operator
# who flips code_reviewer_blocking gets it as a merge gate; advisory by default.
_SAST_SEVERITY = "high"


# Human-readable label per vuln class for the judge prompt + the published
# finding message. Generic fallback so a new class (or a Semgrep rule whose
# metadata.vuln_class we haven't enumerated) still reads sensibly instead of
# being mislabeled. (Pre-#401/#434 these messages were hardcoded to
# clear-text-secret-log, mislabeling every other class - fixed here.)
_CLASS_LABELS: dict[str, str] = {
    CLEARTEXT_SECRET_LOG: "Clear-text logging of a secret",
    "sql-injection": "SQL injection",
    "command-injection": "Command injection",
    "template-injection": "Template injection",
    "ssrf": "Server-side request forgery (SSRF)",
    "path-traversal": "Path traversal",
    "unsafe-deserialization": "Unsafe deserialization",
    "weak-crypto": "Weak or misused cryptography",
    "xxe": "XML external entity (XXE)",
    "hardcoded-credential": "Hardcoded credential",
    "vulnerable-dependency": "Vulnerable dependency",
    "exposed-secret": "Exposed secret or credential",
    "iac-misconfig": "Infrastructure-as-code misconfiguration",
}


def _label(vuln_class: str) -> str:
    return _CLASS_LABELS.get(vuln_class, vuln_class.replace("-", " ").capitalize())


def _candidate_to_repr(c: Candidate) -> JudgeFindingRepr:
    """Provisional finding handed to the exploitability judge. The message
    states the candidate hypothesis; the judge decides if the secret VALUE
    (vs a public name/path, the #391 case) actually reaches the sink."""
    return {
        "rule_name": c.vuln_class,
        "file": c.file,
        "line": c.line,
        "severity": _SAST_SEVERITY,
        "message": f"Possible {_label(c.vuln_class)}: {c.snippet}",
    }


def judge_candidates(
    candidates: tuple[Candidate, ...],
    hunks: tuple[DiffHunk, ...],
    installation_id: int,
    *,
    pr_context: Optional[PrContext] = None,
    file_contents: dict[str, str] | None = None,
    judge_status: Callable[[bool], None] | None = None,
    secrets_unjudged: Callable[[int], None] | None = None,
) -> tuple[Finding, ...]:
    """Precision layer: LLM-judge each candidate for real exploitability and
    return Findings for the KEPT (exploitable) ones, suppressing the rest.

    Reuses the existing `llm_client.judge_findings` (is_real_bug) as the
    exploitability gate — `reasoning` becomes the finding's source->sink
    rationale. A judged-FALSE candidate (e.g. the #391 public-config-path log)
    is suppressed (dropped), so the FP never reaches the PR.

    FAIL-CLOSED on a judge outage: if the judge can't run (LLM down, parse
    error, count mismatch), candidates are SUPPRESSED, not posted raw — an
    un-triaged candidate flood is exactly the noisy-SAST failure precision
    exists to prevent (a real vuln re-surfaces on the next push's re-review).
    """
    if not candidates:
        return ()

    # #439 (ADR-0009): the exposed-secret class goes to the in-cluster Cave
    # judge and nowhere else, so its raw value never leaves the boundary. The
    # remaining classes go to the SaaS judge with REDACTED input (2d). A
    # secret candidate without a verdict (no Cave configured, no answer, or
    # an answer that skips it) is counted for `secrets_unjudged`: Guard says
    # so on its check and Elder's approval waits (`secret_wait`).
    cave = _cave_judge_config()
    secrets = tuple(c for c in candidates if c.vuln_class == EXPOSED_SECRET)
    others = tuple(c for c in candidates if c.vuln_class != EXPOSED_SECRET)

    kept: tuple[Finding, ...] = ()
    if secrets:
        kept = _judge_secrets(
            secrets, hunks, installation_id, cave,
            pr_context=pr_context, file_contents=file_contents,
            judge_status=judge_status, secrets_unjudged=secrets_unjudged,
        )
    others_kept, others_ok, _ = _judge_batch(
        others, hunks, installation_id,
        pr_context=pr_context, file_contents=file_contents,
        config=None, redact=True,
    )
    if judge_status is not None and others:
        judge_status(others_ok)
    return kept + others_kept


def _judge_secrets(
    secrets: tuple[Candidate, ...],
    hunks: tuple[DiffHunk, ...],
    installation_id: int,
    cave: BackendConfig | None,
    *,
    pr_context: Optional[PrContext],
    file_contents: dict[str, str] | None,
    judge_status: Callable[[bool], None] | None,
    secrets_unjudged: Callable[[int], None] | None,
) -> tuple[Finding, ...]:
    """The secret candidates' findings, from the in-cluster judge only.

    The evidence holds the raw value, so the call is private work whatever the
    repository: the last bar and the gateway's self-hosted-only route hold it."""
    pr_context = cast(PrContext, {**(pr_context or {}), "engine_private": True})
    if cave is None:
        log.warning(
            "secrets_await_judge_unconfigured",
            extra={"installation_id": installation_id, "secrets": len(secrets)},
        )
        kept, cave_ok, unjudged = (), False, len(secrets)
    else:
        kept, cave_ok, unjudged = (), True, 0
        # The judge takes a bounded number of findings per call. All calls of
        # a run share one limit, so a silent judge cannot hold Guard's job
        # past the queue's lease.
        with _review_deadline(time.monotonic() + _SECRET_JUDGE_SECONDS):
            for start in range(0, len(secrets), JUDGE_BATCH_SIZE):
                batch_kept, batch_ok, batch_unjudged = _judge_batch(
                    secrets[start:start + JUDGE_BATCH_SIZE], hunks, installation_id,
                    pr_context=pr_context, file_contents=file_contents,
                    config=cave, redact=False,
                )
                kept += batch_kept
                cave_ok = cave_ok and batch_ok
                unjudged += batch_unjudged
    if judge_status is not None:
        judge_status(cave_ok)
    if unjudged and secrets_unjudged is not None:
        secrets_unjudged(unjudged)
    if cave is None:
        return ()
    if not cave_ok:
        # The Cave judge FAILED (transport/config/parse - NOT an
        # all-suppressed verdict, which returns judged_ok=True with an
        # empty kept). FAIL-CLOSED (codex PR #486 round 2): once the
        # in-cluster boundary is CONFIGURED, a raw secret batch never
        # falls back to SaaS - the outage moment is exactly when the
        # privacy control matters most. The secret candidates are
        # not published for THIS pass (same fail-closed shape as any judge
        # outage) and wait for a later push or rerun; the monitored log
        # line below is the alerting channel.
        log.warning(
            "cave_judge_failed_secrets_suppressed",
            extra={"installation_id": installation_id, "secrets": len(secrets),
                   "unjudged": unjudged, "kept": len(kept)},
        )
    else:
        log.info(
            "cave_judge_used",
            extra={"installation_id": installation_id, "secrets": len(secrets),
                   "kept": len(kept)},
        )
    return kept


def _judge_batch(
    candidates: tuple[Candidate, ...],
    hunks: tuple[DiffHunk, ...],
    installation_id: int,
    *,
    pr_context: Optional[PrContext],
    file_contents: dict[str, str] | None,
    config,
    redact: bool,
) -> tuple[tuple[Finding, ...], bool, int]:
    """One judge call over one candidate batch - the pre-#439 body of
    judge_candidates, parameterized by backend config + redaction.

    Returns (kept_findings, judged_ok, unjudged): `unjudged` counts the
    candidates that got no verdict of their own. `judged_ok` distinguishes "the
    judge RAN and returned verdicts" (kept may legitimately be empty -
    every candidate suppressed) from "the judge FAILED" (error or the
    ()-on-failure shape) - codex PR #486 HIGH: conflating the two made a
    legitimately all-suppressed Cave batch retry on SaaS unredacted,
    leaking exactly the benign/example credentials the in-cluster judge
    had correctly suppressed."""
    if not candidates:
        return (), True, 0
    reprs = [_candidate_to_repr(c) for c in candidates]
    # grug#1569: author prose must never talk the judge out of a detection.
    evidence = assemble_evidence(
        (Hunk(path=h.file_path, body=h.body) for h in hunks),
        pr_context=without_author_text(pr_context), file_contents=file_contents,
    ).scoped_to(c.file for c in candidates)
    def call_judge(config, redact: bool) -> tuple[FindingJudgement, ...]:
        try:
            return judge_findings(
                reprs, evidence, installation_id, config=config, redact=redact,
            )
        except Exception as e:  # noqa: BLE001 — judge failure must not crash the review
            log.warning(
                "sast_judge_unavailable_candidates_suppressed",
                extra={"installation_id": installation_id, "candidates": len(candidates),
                       "backend": config.backend.value if config is not None else None,
                       "kind": type(e).__name__},
            )
            return ()

    judgements = call_judge(config, redact)
    # Non-secret SAST candidates normally use the per-install SaaS judge with
    # redacted evidence. If that pick is disabled or unavailable, the Cave is
    # the unpaid, in-cluster fallback. Private reviews already use only Cave
    # inside judge_findings, so do not issue a duplicate Cave request there.
    # Exposed-secret batches are never eligible: their separate routing above
    # keeps their raw value off SaaS and fails closed when Cave is unavailable.
    if (
        not judgements
        and config is None
        and redact
        and not private_code.private_or_unknown(pr_context)
    ):
        cave = _cave_judge_config()
        if cave is not None:
            log.info(
                "sast_judge_falling_back_to_cave",
                extra={"installation_id": installation_id, "candidates": len(candidates)},
            )
            judgements = call_judge(cave, False)
    if not judgements:
        # judge_findings' ()-on-failure shape for a non-empty batch.
        return (), False, len(candidates)

    by_index = {j.finding_index: j for j in judgements}
    kept: list[Finding] = []
    unjudged = 0
    for i, c in enumerate(candidates):
        j = by_index.get(i)
        if j is None:
            unjudged += 1
            # The judge returned no verdict for this candidate -> can't confirm
            # exploitability -> suppress (fail-closed, same as an outage).
            log.info(
                "sast_candidate_unjudged_suppressed",
                extra={"installation_id": installation_id, "file": c.file, "line": c.line},
            )
            continue
        if not j.is_real_bug:
            log.info(
                "sast_candidate_suppressed_not_exploitable",
                extra={"file": c.file, "line": c.line, "reason": _safe_reason(c, j)},
            )
            continue
        message = _finding_message(c, j)
        if c.pr_added_suppression:
            message = f"{message} {PR_ADDED_NOTE}"
        kept.append(
            Finding(
                file=c.file,
                line=c.line,
                # Advisory until the false-flag rate is sampled (#1579).
                severity="medium" if c.pr_added_suppression else _SAST_SEVERITY,
                rule_name=c.vuln_class,
                message=message,
                suggestion=None,
            )
        )
    return tuple(kept), True, unjudged


# The judge sees the full raw file content (#336), so its free-text `reasoning`
# can quote the very secret an exposed-secret candidate is about. That reasoning
# is published in the finding message and logged, which would defeat the
# scanner's no-echo invariant. For exposed-secret findings we therefore NEVER
# publish or log the judge's free text - the judge's keep/suppress DECISION is
# still honored; only its prose is withheld and replaced with a fixed rationale.
_SECRET_FINDING_RATIONALE = (
    "A committed credential was detected on this line. Treat it as compromised: "
    "rotate it, and remove it from the diff (and from history if already pushed)."
)


def _finding_message(c: Candidate, j: FindingJudgement) -> str:
    if c.vuln_class == EXPOSED_SECRET:
        return f"{_label(c.vuln_class)}. {_SECRET_FINDING_RATIONALE} (line: `{c.snippet}`)"
    return f"{_label(c.vuln_class)}. {j.reasoning} (line: `{c.snippet}`)"


def _safe_reason(c: Candidate, j: FindingJudgement) -> str:
    """Judge reasoning is safe to log EXCEPT for exposed-secret, where it could
    quote the raw value the judge read from full-file context."""
    return "<redacted: exposed-secret>" if c.vuln_class == EXPOSED_SECRET else j.reasoning
