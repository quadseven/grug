"""Dependency-aware readiness for /readyz (#404).

`/readyz` must mean "this pod can do its job", not just "the process is up".
A pod whose AWS credentials are broken (the 2026-06-14 deleted-key incident)
still answered /livez 200, so k8s kept routing to it and a bad rollout
completed. This module probes the CRITICAL dependencies - AWS auth (an
UNDECRYPTED SSM parameter read, which exercises credentials, IAM and SSM
reachability without billing a KMS request - see `_check_ssm_auth`) and
Postgres (SELECT 1) - and the /readyz handlers return 503 when any is
unreachable.

Effect: a dependency-broken pod fails readiness, so k8s stops routing to it
AND a rollout of broken pods never completes (the last-good ReplicaSet keeps
serving). A silent cluster-wide outage becomes a self-limiting deploy.

Results are TTL-cached (a few seconds) so frequent kubelet probes don't hammer
the backends, and the check FAILS CLOSED: any unexpected error -> not ready
(never falsely ready).
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field

import boto3
import psycopg
from botocore.config import Config

log = logging.getLogger("grug.readiness")

# 5.0 -> 60.0 (the private tracker). The old value was SHORTER than the kubelet's
# 10s readinessProbe period, so the cache could never hit: every probe on
# every pod did a fresh SecureString read, and the check decrypted, so each
# one billed a KMS request. Six pods x 6 probes/min was ~800k KMS decrypts
# a month - measured as the single largest line on the AWS bill, and
# CloudTrail attributed it to this role.
#
# A cache TTL below the probe period is not a cache; it is a rename of
# "no cache". Keep this ABOVE the probe period in the deployment manifests
# if that period ever changes.
#
# The TTL is no longer what protects the bill: `_check_ssm_auth` stopped
# decrypting (the private tracker), so probes cost nothing at any TTL. Tuning this
# number was never able to fit inside the KMS free tier anyway - see that
# function's docstring for the arithmetic. It stays at 60s purely to keep
# probe latency and SSM call volume sane.
_TTL_SECONDS = float(os.environ.get("GRUG_READYZ_TTL_SECONDS", "60"))
# Module-level single-slot cache. Mutated under uvicorn's effectively
# serial probe cadence; a benign duplicate check at a TTL boundary is fine.
_cache: dict = {"at": -1.0e9, "report": None}

# A readiness probe must fail FAST. A fast not-ready that recovers on the next
# TTL is fine, but a SLOW probe that blows the kubelet timeoutSeconds drops the
# replica and turns a blip / load-spike into an outage. So the probe's SSM
# client uses tight timeouts + no retries (botocore defaults are ~60s + several
# retries), and it is module-scoped for warm reuse (matches the cf_auth /
# secrets_loader module-client pattern).
_SSM_PROBE_CONFIG = Config(
    connect_timeout=1, read_timeout=2, retries={"max_attempts": 1, "mode": "standard"}
)
_ssm = boto3.client("ssm", config=_SSM_PROBE_CONFIG)
# Bound the Postgres reachability probe well under the kubelet probe timeout.
_PG_CONNECT_TIMEOUT_S = 2


@dataclass(frozen=True)
class ReadinessReport:
    ready: bool
    deps: dict  # dependency name -> reachable bool
    # Informational state that never gates readiness: a pod whose analyzer
    # sandbox cannot start still serves everything else (#1576).
    advisory: dict = field(default_factory=dict)


def _sandbox_advisory() -> dict:
    """Analyzer-sandbox state for /readyz. Never raises, never gates."""
    try:
        from personas.code_reviewer.analyzer_sandbox import sandbox_state

        st = sandbox_state()
        return {"analyzer_sandbox": {
            "required": st.required, "available": st.available, "detail": st.detail,
        }}
    except Exception as e:  # noqa: BLE001 - advisory only
        log.warning("analyzer_sandbox_probe_failed", extra={"err": str(e)})
        return {}


def _check_ssm_auth() -> None:
    """Exercises AWS credentials, IAM and SSM reachability - WITHOUT decrypting.

    `WithDecryption=False` is the entire point (the private tracker). Reading a
    SecureString with decryption bills a KMS request per call, and this runs on
    every kubelet probe on every pod. The KMS free tier is 20,000 requests a
    MONTH; 13 pods on a 10s probe with a 60s cache is ~19,000 a DAY, so the
    probe alone was ~11x the entire monthly allowance. No cache TTL fixes that -
    staying inside the free tier by tuning the TTL would need ~47 minutes, which
    is not a readiness probe any more. So the decryption is removed instead of
    tuned.

    Reading the same SecureString with `WithDecryption=False` still returns the
    (encrypted) parameter, so this continues to exercise exactly what the check
    was built for after the 2026-06-14 incident: valid AWS credentials, the
    `ssm:GetParameter` grant, and network reachability to SSM. It costs nothing -
    Parameter Store standard reads are not metered.

    What it deliberately NO LONGER catches: a deleted or disabled KMS key, since
    that is the part that cost money to ask about. That failure is rare, is not
    worth 13 pods asking every 10 seconds, and surfaces on the first real token
    decrypt; alarm on KMS error metrics if it needs its own signal.
    """
    name = os.environ.get("GRUG_READYZ_SSM_PROBE") or os.environ["GITHUB_APP_ID_SSM"]
    _ssm.get_parameter(Name=name, WithDecryption=False)


def _check_postgres() -> None:
    """Probe DB REACHABILITY with a SEPARATE short-lived connection, NOT the
    request pool: a pod serving at max pool is busy, not unready, so readiness
    must not be held hostage by an exhausted/contended pool. `connect_timeout`
    bounds it under the kubelet probe timeout."""
    url = os.environ["GRUG_DATABASE_URL"]
    with psycopg.connect(url, connect_timeout=_PG_CONNECT_TIMEOUT_S) as conn:
        conn.execute("SELECT 1")


def check_readiness(*, now=time.monotonic) -> ReadinessReport:
    """Probe the critical dependencies (TTL-cached, fail-closed). Returns a
    ReadinessReport; never raises."""
    t = now()
    cached = _cache["report"]
    if cached is not None and t - _cache["at"] < _TTL_SECONDS:
        return cached
    # Built per call so tests can monkeypatch the module-level check fns.
    # A preview pod (#500) has no SSM/KMS access by design - its /readyz
    # gates on its own Postgres schema only. The namespace-gated
    # preview_mode() cannot engage in the prod namespace, so this never
    # weakens prod readiness.
    from preview_mode import preview_mode  # local import: _shared is on PYTHONPATH
    if preview_mode():
        checks = {"postgres": _check_postgres}
    else:
        checks = {"ssm_auth": _check_ssm_auth, "postgres": _check_postgres}
    deps: dict[str, bool] = {}
    for name, fn in checks.items():
        try:
            fn()
            deps[name] = True
        except Exception as e:  # noqa: BLE001 - fail CLOSED on ANY error
            log.warning(
                "readyz_dependency_unreachable",
                extra={"dependency": name, "err": str(e)},
            )
            deps[name] = False
    report = ReadinessReport(
        ready=all(deps.values()), deps=deps, advisory=_sandbox_advisory())
    _cache["at"] = t
    _cache["report"] = report
    return report


def _reset_cache() -> None:
    """Test hook - clears the TTL cache between tests."""
    _cache["at"] = -1.0e9
    _cache["report"] = None
