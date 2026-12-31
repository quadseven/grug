"""Structured JSON logging configuration, plus the two telemetry seams.

Metrics go through `MetricsBackend` (`emit_gauge`, `emit_count`,
`emit_enforcement_metric`) and traces through `TracingBackend` (#1699). Both
are no-ops unless a backend is installed or GRUG_DATADOG_ENABLED is on
(`datadog_switch`, #1208). No other service module imports the vendor's tracer.

DD Lambda extension layer (added in Slice 9 via Pulumi) auto-ships
stdout/stderr to Datadog. This module configures Python's stdlib logging
to emit JSON lines so DD ingests them as structured events.

Service tag (`grug-webhook`) + env tag are set via Lambda env vars
that DD's extension reads (`DD_SERVICE`, `DD_ENV`).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import secrets
import socket
import sys
from typing import Any

from datadog_switch import datadog_enabled

ENFORCEMENT_METRIC = "grug.enforcement.state"

# Per-process random key for fingerprint(). Stable for the lifetime of a
# warm Lambda container; rotated on every cold start. Identifiers logged
# via fingerprint() correlate within one process but cannot be reversed
# to the underlying value by anyone reading the logs (DD, CloudWatch).
_FP_KEY = secrets.token_bytes(32)


def fingerprint(value: object) -> str:
    """Return a non-reversible per-process correlation id for `value`.

    Use to log identifiers without leaking the underlying value.

        log.info("user_op", extra={"user_fp": fingerprint(github_user_id)})

    The fingerprint is HMAC-style (SHA-256 of a per-process random key +
    the value) truncated to 12 hex chars. Multiple log lines for the same
    value in the same process produce the same fingerprint, so DD/CW
    queries can still correlate. The key never leaves the process.

    Use this for genuinely-secret PII (OAuth tokens, internal user UUIDs,
    email addresses, private keys). github_user_id is logged raw across
    grug today by design — DD is grug's authorized observability sink,
    and the support flow needs the raw id. Migrating to fingerprint() for
    user_id is a deliberate future call, not a blocker.
    """
    return hashlib.sha256(_FP_KEY + str(value).encode("utf-8")).hexdigest()[:12]


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
        }
        # Anything passed via `extra={...}` lands on the record.
        for key, value in record.__dict__.items():
            if key in {
                "name", "msg", "args", "levelname", "levelno", "pathname",
                "filename", "module", "exc_info", "exc_text", "stack_info",
                "lineno", "funcName", "created", "msecs", "relativeCreated",
                "thread", "threadName", "processName", "process", "message",
                "asctime",
            }:
                continue
            payload[key] = value
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging() -> None:
    level = os.getenv("GRUG_LOG_LEVEL", "INFO").upper()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)


def _send_dogstatsd(payload: bytes, host: str) -> None:
    """Fire one DogStatsD UDP datagram at the node-local agent hostPort.
    Raises on socket errors - callers own their never-raise contract and
    their log tokens (tokens are operator-grep landmarks and candidates
    for log monitors, so each emit path keeps its own, distinct and
    stable)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.sendto(payload, (host, 8125))
    finally:
        sock.close()


def _clean_tag(text: str) -> str:
    """Strip the characters that corrupt DogStatsD datagram grammar (field
    separators and the tag-list delimiter). Colons are legal in tag VALUES
    (only the first splits key from value), so they stay."""
    return text.replace("|", "_").replace(",", "_").replace("#", "_").replace("\n", "_")


def _gauge_log(metric: str, tags: dict[str, str] | None) -> tuple[str, dict[str, object]]:
    """The log-token prefix and the extra fields of one gauge. The enforcement
    gauge keeps its own tokens and names the repo, as operators search them."""
    if metric == ENFORCEMENT_METRIC:
        return "enforcement_metric", {"metric": metric, "repo": (tags or {}).get("repo")}
    return "gauge", {"metric": metric}


def _dogstatsd_gauge(
    metric: str,
    value: float,
    tags: dict[str, str] | None = None,
) -> None:
    """Generic DogStatsD gauge over UDP (#379 owned queue telemetry).

    The k8s emission path (#460): datagram to DD_AGENT_HOST:8125. The env tag is appended automatically (a caller
    `env` key is reserved and dropped) so every owned gauge is env-scoped
    without each caller re-deriving it. Tag keys/values are sanitized
    against datagram-grammar corruption. Never raises: everything past
    the host check runs inside the try; failures log a WARNING carrying
    the metric name and exception class.
    """
    if not datadog_enabled():
        return  # #1208: switch off = no datagram and no log line
    host = os.getenv("DD_AGENT_HOST", "")
    lg = logging.getLogger("grug.observability")
    token, fields = _gauge_log(metric, tags)
    if not host:
        lg.warning(f"{token}_skipped_no_agent_host", extra=fields)
        return
    try:
        if not math.isfinite(value):
            lg.warning(f"{token}_skipped_non_finite", extra=fields)
            return
        env = os.getenv("DD_ENV") or os.getenv("GRUG_ENV", "prod")
        parts = [
            f"{_clean_tag(str(k))}:{_clean_tag(str(v))}"
            for k, v in (tags or {}).items()
            if str(k) != "env"
        ] + [f"env:{env}"]
        payload = f"{metric}:{value}|g|#{','.join(parts)}".encode()
        _send_dogstatsd(payload, host)
    except Exception as e:  # noqa: BLE001 - the never-raise contract is load-bearing
        lg.warning(
            f"{token}_emit_failed",
            extra={**fields, "kind": type(e).__name__},
        )


def _dogstatsd_count(
    metric: str,
    value: float = 1,
    tags: dict[str, str] | None = None,
) -> None:
    """DogStatsD count over UDP; same path, tagging and never-raise contract
    as `emit_gauge`, for events a gauge would under-count."""
    if not datadog_enabled():
        return  # #1208: switch off = no datagram and no log line
    host = os.getenv("DD_AGENT_HOST", "")
    lg = logging.getLogger("grug.observability")
    if not host:
        lg.warning("count_skipped_no_agent_host", extra={"metric": metric})
        return
    try:
        env = os.getenv("DD_ENV") or os.getenv("GRUG_ENV", "prod")
        parts = [
            f"{_clean_tag(str(k))}:{_clean_tag(str(v))}"
            for k, v in (tags or {}).items()
            if str(k) != "env"
        ] + [f"env:{env}"]
        payload = f"{metric}:{value}|c|#{','.join(parts)}".encode()
        _send_dogstatsd(payload, host)
    except Exception as e:  # noqa: BLE001 - the never-raise contract is load-bearing
        lg.warning(
            "count_emit_failed",
            extra={"metric": metric, "kind": type(e).__name__},
        )


# Kept signals (#1699): the few metrics worth keeping, with the only tags
# each may carry. Every tag set is a small closed or configured set; a
# per-request, per-runner, per-branch or per-PR tag (unbounded cardinality)
# is never allowed. docs/RUNBOOK.md "Kept signals" mirrors this table.
# `emitted` is False for a signal the runbook keeps but no code emits yet.
KEPT_SIGNALS: dict[str, dict[str, object]] = {
    "grug.elder.tier_served": {
        "type": "count", "tags": ("tier", "backend", "model"), "emitted": True,
    },
    "grug.github_api.error": {"type": "gauge", "tags": (), "emitted": True},
    "grug.sqs.messages_visible": {"type": "gauge", "tags": ("queue",), "emitted": True},
    "grug.sqs.stalled": {"type": "gauge", "tags": ("queue",), "emitted": True},
    "grug.elder.degenerate_empty_review": {
        "type": "count", "tags": ("backend", "model"), "emitted": True,
    },
    "grug.review.outcome": {"type": "count", "tags": ("outcome",), "emitted": True},
    "grug.review.latency_ms": {"type": "gauge", "tags": ("backend",), "emitted": True},
    "grug.review.degraded": {"type": "count", "tags": ("reason",), "emitted": True},
}

# Tag keys that are unbounded by construction. Never allowed on a kept signal.
FORBIDDEN_TAG_KEYS = frozenset({
    "request_id", "delivery_id", "runner", "runner_id", "branch", "ref",
    "pr", "pr_number", "pull_number", "sha", "commit", "repo", "install_id",
    "user", "user_id",
})


class MetricsBackend:
    """The vendor-neutral metrics seam (#1699): one interface, one method per
    metric kind. Callers never name a vendor; `get_metrics_backend()` picks
    the implementation. Implementations must never raise into the caller.

    The base class is the no-op (the default): every method does nothing."""

    def reachable(self) -> bool:
        """False when every emit would be dropped, so a caller that must first
        collect values (the queue-depth sweep) can skip the work."""
        return True

    def gauge(self, metric: str, value: float, tags: dict[str, str] | None = None) -> None:
        return None

    def count(self, metric: str, value: float = 1, tags: dict[str, str] | None = None) -> None:
        return None


class NoopBackend(MetricsBackend):
    """Explicit name for the default: emits nothing, logs nothing."""


class DogStatsDBackend(MetricsBackend):
    """The existing DogStatsD-over-UDP client, unchanged in what it sends,
    as one implementation of the seam."""

    def reachable(self) -> bool:
        return bool(os.getenv("DD_AGENT_HOST", ""))

    def gauge(self, metric: str, value: float, tags: dict[str, str] | None = None) -> None:
        _dogstatsd_gauge(metric, value, tags)

    def count(self, metric: str, value: float = 1, tags: dict[str, str] | None = None) -> None:
        _dogstatsd_count(metric, value, tags)


_NOOP = NoopBackend()
_DOGSTATSD = DogStatsDBackend()
_override: MetricsBackend | None = None


def set_metrics_backend(backend: MetricsBackend | None) -> None:
    """Install a backend explicitly (None restores the default selection).
    A future real backend plugs in here; none is wired today."""
    global _override
    _override = backend


def get_metrics_backend() -> MetricsBackend:
    """Explicit override, else DogStatsD when the Datadog switch is on
    (#1208), else the no-op. Read per call so the env is always current."""
    if _override is not None:
        return _override
    return _DOGSTATSD if datadog_enabled() else _NOOP


class NoopSpan:
    """What `llm_span` opens when no tracer receives it."""

    def __enter__(self) -> "NoopSpan":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


class TracingBackend:
    """The vendor-neutral tracing seam (#1699), beside `MetricsBackend`.

    The base class is the no-op (the default). `llm_span` returns a context
    manager; the other methods take what it opened. Unlike metrics these may
    raise: the callers log a failure under their own tokens."""

    def warmup(self, name: str) -> None:
        """Start the exporter from the calling thread with one short span."""

    def flush(self) -> None:
        """Send the buffered spans now."""

    def enable_agentless(self, *, ml_app: str, site: str, api_key: str) -> bool:
        """Export model spans without a node agent. False = cannot."""
        return False

    def llm_span(self, **kwargs: Any) -> Any:
        return NoopSpan()

    def annotate(self, **kwargs: Any) -> None:
        return None

    def export_span(self, span: Any) -> dict[str, Any] | None:
        return None

    def submit_evaluation(self, **kwargs: Any) -> None:
        return None

    def flush_llm(self) -> None:
        """Send the buffered model spans now."""


class DatadogTracing(TracingBackend):
    """ddtrace as one implementation. It is imported on first use, so a
    process with the switch off never loads it."""

    def __init__(self) -> None:
        self._warned = False

    def _missing(self) -> None:
        if not self._warned:
            self._warned = True
            logging.getLogger("grug.observability").warning(
                "llmobs_import_failed_falling_back_to_noop",
            )

    def _tracer(self) -> Any:
        try:
            import ddtrace
        except ImportError:
            self._missing()
            return None
        return ddtrace.tracer  # type: ignore[attr-defined]

    def _llmobs(self) -> Any:
        try:
            from ddtrace.llmobs import LLMObs
        except ImportError:
            self._missing()
            return None
        return LLMObs

    def warmup(self, name: str) -> None:
        tracer = self._tracer()
        if tracer is not None:
            with tracer.trace(name):
                pass

    def flush(self) -> None:
        tracer = self._tracer()
        if tracer is not None:
            tracer.flush()

    def enable_agentless(self, *, ml_app: str, site: str, api_key: str) -> bool:
        sdk = self._llmobs()
        if sdk is None:
            return False
        sdk.enable(ml_app=ml_app, agentless_enabled=True, site=site, api_key=api_key)
        return True

    def llm_span(self, **kwargs: Any) -> Any:
        sdk = self._llmobs()
        return NoopSpan() if sdk is None else sdk.llm(**kwargs)

    def annotate(self, **kwargs: Any) -> None:
        sdk = self._llmobs()
        if sdk is not None:
            sdk.annotate(**kwargs)

    def export_span(self, span: Any) -> dict[str, Any] | None:
        sdk = self._llmobs()
        if sdk is None or isinstance(span, NoopSpan):
            return None
        return sdk.export_span(span=span)

    def submit_evaluation(self, **kwargs: Any) -> None:
        # `submit_evaluation` (NOT the deprecated `submit_evaluation_for`,
        # removed in ddtrace 4.0). The `span=` param takes the
        # `{'span_id','trace_id'}` dict returned by `export_span` - the
        # documented out-of-band attach: it lands the eval on the prior
        # (closed) review span, no active-context requirement.
        sdk = self._llmobs()
        if sdk is not None:
            sdk.submit_evaluation(**kwargs)

    def flush_llm(self) -> None:
        sdk = self._llmobs()
        if sdk is not None:
            sdk.flush()


_NOOP_TRACING = TracingBackend()
_DATADOG_TRACING = DatadogTracing()
_tracing_override: TracingBackend | None = None


def set_tracing_backend(backend: TracingBackend | None) -> None:
    """Install a tracing backend explicitly (None restores the default)."""
    global _tracing_override
    _tracing_override = backend


def get_tracing_backend() -> TracingBackend:
    """Explicit override, else Datadog when its switch is on (#1208), else the
    no-op. Read per call so the env is always current."""
    if _tracing_override is not None:
        return _tracing_override
    return _DATADOG_TRACING if datadog_enabled() else _NOOP_TRACING


def emit_gauge(
    metric: str,
    value: float,
    tags: dict[str, str] | None = None,
) -> None:
    """Emit a gauge through the active metrics backend."""
    get_metrics_backend().gauge(metric, value, tags)


def emit_count(
    metric: str,
    value: float = 1,
    tags: dict[str, str] | None = None,
) -> None:
    """Emit a count through the active metrics backend."""
    get_metrics_backend().count(metric, value, tags)


def emit_enforcement_metric(
    repo: str,
    enforcement_type: str,
    *,
    persona: str = "tpm",
) -> None:
    """Emit the grug.enforcement.state gauge through the active backend.

    It is no kept signal: it carries a `repo` tag on purpose (ADR-0022).

    Tags: repo, persona, enforcement_type (grug_managed|external|none|error|
    permission_denied),
    env. Value: 1.0 grug_managed, 0.5 external, 0.0 none, -1.0 error, -2.0
    permission_denied (grug#1001: 403 that is not a rate limit) (#518:
    a detection FAILURE must be distinguishable from a real "none" - the
    negative value makes an auth/rate-limit outage visually unmistakable on
    the gauge instead of masquerading as "nothing enforced").
    Never raises into the enforcement path; failures log a WARNING (not
    debug - a silent emit path is how this metric died the first time).
    """
    # `opted_out` is 1.0 - deliberately NOT gated is a healthy, decided state,
    # not a gap. It exists so a repo leaving the enforcement denominator keeps
    # REPORTING instead of going silent (#716): Datadog holds a silent
    # multi-alert group in its last state for 24h, so a repo that stopped
    # emitting while red stayed red long after the decision was made. A repo
    # that reports 1.0 resolves its group on the next evaluation.
    value_map = {
        "grug_managed": 1.0,
        "opted_out": 1.0,
        "external": 0.5,
        "none": 0.0,
        "error": -1.0,
        # grug#1001: GitHub denied the check (App grant lacks access). Its own
        # negative value so the gap monitor's group says WHY it is red.
        "permission_denied": -2.0,
    }
    value = value_map.get(enforcement_type, 0.0)
    get_metrics_backend().gauge(
        ENFORCEMENT_METRIC, value,
        {"repo": repo, "persona": persona, "enforcement_type": enforcement_type},
    )
