"""Tests for observability.JsonFormatter + configure_logging.

Covers:
- Standard fields (level, logger, msg, ts)
- extra={} keys lifted into payload
- Reserved LogRecord fields excluded
- exc_info → exc_info string field
- non-JSON-serialisable values stringified via default=str
- configure_logging sets level from GRUG_LOG_LEVEL env
- configure_logging defaults to INFO when env unset
"""

from __future__ import annotations

import io
import json
import logging
import sys
from pathlib import Path

import pytest

from observability import JsonFormatter, configure_logging, emit_enforcement_metric


@pytest.fixture(autouse=True)
def _datadog_switch_on(monkeypatch):
    """These tests pin the Datadog integration's own behavior, which only
    runs with GRUG_DATADOG_ENABLED on (#1208). The off path is pinned in
    test_datadog_switch.py."""
    monkeypatch.setenv("GRUG_DATADOG_ENABLED", "true")


def _format_record(level=logging.INFO, msg="hello", **extra):
    record = logging.LogRecord(
        name="grug.test", level=level, pathname="/tmp/x.py", lineno=1,
        msg=msg, args=(), exc_info=None,
    )
    for k, v in extra.items():
        setattr(record, k, v)
    return JsonFormatter().format(record)


def test_standard_fields_in_output():
    out = json.loads(_format_record(level=logging.INFO, msg="hi"))
    assert out["level"] == "info"
    assert out["logger"] == "grug.test"
    assert out["msg"] == "hi"
    assert "ts" in out


def test_extra_kwargs_lifted_into_payload():
    out = json.loads(_format_record(installation_id=42, owner="myorg"))
    assert out["installation_id"] == 42
    assert out["owner"] == "myorg"


def test_reserved_logrecord_keys_excluded():
    out = json.loads(_format_record())
    # Internal LogRecord plumbing must not leak into payload
    for key in ("pathname", "filename", "module", "lineno", "funcName",
                "process", "thread", "args", "levelname", "levelno"):
        assert key not in out


def test_exc_info_field_when_exception_attached():
    try:
        raise ValueError("oh no")
    except ValueError:
        exc_info = sys.exc_info()
    record = logging.LogRecord(
        name="grug.test", level=logging.ERROR, pathname="/x.py", lineno=1,
        msg="boom", args=(), exc_info=exc_info,
    )
    out = json.loads(JsonFormatter().format(record))
    assert "exc_info" in out
    assert "ValueError" in out["exc_info"]
    assert "oh no" in out["exc_info"]


def test_non_serialisable_extra_values_use_default_str():
    class _Custom:
        def __str__(self):
            return "<custom-repr>"

    out = json.loads(_format_record(blob=_Custom()))
    assert out["blob"] == "<custom-repr>"


def test_configure_logging_uses_env_level(monkeypatch):
    monkeypatch.setenv("GRUG_LOG_LEVEL", "WARNING")
    configure_logging()
    assert logging.getLogger().level == logging.WARNING


def test_configure_logging_defaults_to_info(monkeypatch):
    monkeypatch.delenv("GRUG_LOG_LEVEL", raising=False)
    configure_logging()
    assert logging.getLogger().level == logging.INFO


def test_configure_logging_replaces_existing_handlers():
    """Idempotent re-configure: second call doesn't accumulate handlers."""
    configure_logging()
    handler_count_first = len(logging.getLogger().handlers)
    configure_logging()
    handler_count_second = len(logging.getLogger().handlers)
    assert handler_count_first == handler_count_second == 1


# ── emit_enforcement_metric ─────────────────────────────────────────

def _sent_datagrams(monkeypatch):
    """Route the emit's UDP socket to a capture list; returns the list."""
    from unittest.mock import MagicMock
    sent = []
    sock = MagicMock()
    sock.sendto.side_effect = lambda payload, addr: sent.append((payload, addr))
    monkeypatch.setattr("observability.socket.socket", lambda *a, **k: sock)
    return sent


def test_emit_enforcement_metric_sends_dogstatsd_datagram(monkeypatch):
    monkeypatch.setenv("DD_AGENT_HOST", "192.0.2.99")
    monkeypatch.setenv("GRUG_ENV", "prod")
    monkeypatch.delenv("DD_ENV", raising=False)
    sent = _sent_datagrams(monkeypatch)
    emit_enforcement_metric("quadseven/infra", "grug_managed")
    assert sent == [(
        b"grug.enforcement.state:1.0|g|#repo:quadseven/infra,persona:tpm,"
        b"enforcement_type:grug_managed,env:prod",
        ("192.0.2.99", 8125),
    )]


def test_emit_enforcement_metric_value_mapping(monkeypatch):
    monkeypatch.setenv("DD_AGENT_HOST", "192.0.2.99")
    monkeypatch.setenv("GRUG_ENV", "prod")
    monkeypatch.delenv("DD_ENV", raising=False)
    sent = _sent_datagrams(monkeypatch)
    emit_enforcement_metric("o/r", "grug_managed")
    emit_enforcement_metric("o/r", "external")
    emit_enforcement_metric("o/r", "none")
    # #518: detection failure is its own state with a NEGATIVE value so an
    # auth/rate-limit outage can never masquerade as a real "none".
    emit_enforcement_metric("o/r", "error")
    # grug#1001: a permission-denied check is its own state, distinct from
    # both `none` and `error`, so the monitor group says why it is red.
    emit_enforcement_metric("o/r", "permission_denied")
    values = [p.split(b":")[1].split(b"|")[0] for p, _ in sent]
    assert values == [b"1.0", b"0.5", b"0.0", b"-1.0", b"-2.0"]
    assert b"enforcement_type:permission_denied" in sent[-1][0]


def test_emit_enforcement_metric_skips_without_agent_host(monkeypatch, caplog):
    monkeypatch.delenv("DD_AGENT_HOST", raising=False)
    sent = _sent_datagrams(monkeypatch)
    with caplog.at_level("WARNING", logger="grug.observability"):
        emit_enforcement_metric("o/r", "grug_managed")
    assert sent == []
    assert "enforcement_metric_skipped_no_agent_host" in caplog.text


def test_emit_enforcement_metric_does_not_raise_on_socket_failure(monkeypatch, caplog):
    monkeypatch.setenv("DD_AGENT_HOST", "192.0.2.99")

    def _boom(*a, **k):
        raise OSError("network unreachable")

    monkeypatch.setattr("observability.socket.socket", _boom)
    with caplog.at_level("WARNING", logger="grug.observability"):
        emit_enforcement_metric("o/r", "grug_managed")
    assert "enforcement_metric_emit_failed" in caplog.text


# ── emit_gauge (#379 owned queue telemetry) ──────────────────────────

def test_emit_gauge_sends_datagram_with_env_tag(monkeypatch):
    from observability import emit_gauge

    monkeypatch.setenv("DD_AGENT_HOST", "192.0.2.99")
    monkeypatch.setenv("GRUG_ENV", "prod")
    monkeypatch.delenv("DD_ENV", raising=False)
    sent = _sent_datagrams(monkeypatch)
    emit_gauge("grug.sqs.messages_visible", 3.0, {"queue": "grug-rerun-jobs.fifo"})
    assert sent == [(
        b"grug.sqs.messages_visible:3.0|g|#queue:grug-rerun-jobs.fifo,env:prod",
        ("192.0.2.99", 8125),
    )]


def test_emit_gauge_skips_without_agent_host(monkeypatch, caplog):
    from observability import emit_gauge

    monkeypatch.delenv("DD_AGENT_HOST", raising=False)
    sent = _sent_datagrams(monkeypatch)
    with caplog.at_level("WARNING", logger="grug.observability"):
        emit_gauge("grug.sqs.messages_visible", 1.0, {"queue": "q.fifo"})
    assert sent == []
    assert "gauge_skipped_no_agent_host" in caplog.text


def test_emit_gauge_never_raises_on_socket_failure(monkeypatch, caplog):
    from observability import emit_gauge

    monkeypatch.setenv("DD_AGENT_HOST", "192.0.2.99")

    def _boom(*a, **k):
        raise OSError("network unreachable")

    monkeypatch.setattr("observability.socket.socket", _boom)
    with caplog.at_level("WARNING", logger="grug.observability"):
        emit_gauge("grug.sqs.messages_visible", 1.0, {"queue": "q.fifo"})
    assert "gauge_emit_failed" in caplog.text


def test_emit_gauge_empty_or_none_tags_emit_env_only(monkeypatch):
    """No leading comma / malformed tag list when only the auto env tag
    remains - DogStatsD drops malformed datagrams silently."""
    from observability import emit_gauge

    monkeypatch.setenv("DD_AGENT_HOST", "192.0.2.99")
    monkeypatch.setenv("GRUG_ENV", "prod")
    monkeypatch.delenv("DD_ENV", raising=False)
    sent = _sent_datagrams(monkeypatch)
    emit_gauge("m", 1.0)
    emit_gauge("m", 1.0, {})
    assert [p for p, _ in sent] == [b"m:1.0|g|#env:prod", b"m:1.0|g|#env:prod"]


def test_emit_gauge_prefers_dd_env_over_grug_env(monkeypatch):
    from observability import emit_gauge

    monkeypatch.setenv("DD_AGENT_HOST", "192.0.2.99")
    monkeypatch.setenv("DD_ENV", "staging")
    monkeypatch.setenv("GRUG_ENV", "prod")
    sent = _sent_datagrams(monkeypatch)
    emit_gauge("m", 1.0)
    assert sent[0][0].endswith(b"#env:staging")


def test_emit_gauge_sanitizes_tags_and_reserves_env_key(monkeypatch):
    """Datagram-grammar characters in tags are neutralized and a caller
    env key cannot shadow the auto env tag."""
    from observability import emit_gauge

    monkeypatch.setenv("DD_AGENT_HOST", "192.0.2.99")
    monkeypatch.setenv("GRUG_ENV", "prod")
    monkeypatch.delenv("DD_ENV", raising=False)
    sent = _sent_datagrams(monkeypatch)
    emit_gauge("m", 1.0, {"queue": "a|b,c#d", "env": "evil"})
    assert sent == [(b"m:1.0|g|#queue:a_b_c_d,env:prod", ("192.0.2.99", 8125))]


def test_emit_gauge_skips_non_finite_values(monkeypatch, caplog):
    from observability import emit_gauge

    monkeypatch.setenv("DD_AGENT_HOST", "192.0.2.99")
    sent = _sent_datagrams(monkeypatch)
    with caplog.at_level("WARNING", logger="grug.observability"):
        emit_gauge("m", float("nan"))
        emit_gauge("m", float("inf"))
    assert sent == []
    assert sum(1 for r in caplog.records
               if r.msg == "gauge_skipped_non_finite") == 2


# --- #1699: vendor-neutral seam + kept-signal cardinality -------------------


def test_kept_signals_carry_no_unbounded_tag():
    import observability as o

    assert o.KEPT_SIGNALS
    for name, spec in o.KEPT_SIGNALS.items():
        assert spec["type"] in {"gauge", "count"}, name
        bad = set(spec["tags"]) & o.FORBIDDEN_TAG_KEYS
        assert not bad, f"{name} carries unbounded tag(s): {sorted(bad)}"


def test_runbook_lists_every_kept_signal():
    import pathlib

    import observability as o

    text = (pathlib.Path(__file__).resolve().parents[3] / "docs" / "RUNBOOK.md").read_text()
    for name in o.KEPT_SIGNALS:
        assert f"`{name}`" in text, name


def test_default_backend_is_noop_when_switch_off(monkeypatch):
    import observability as o

    monkeypatch.setenv("GRUG_DATADOG_ENABLED", "false")
    assert type(o.get_metrics_backend()) is o.NoopBackend


def test_default_backend_is_dogstatsd_when_switch_on():
    import observability as o

    assert isinstance(o.get_metrics_backend(), o.DogStatsDBackend)


def test_emitters_route_through_installed_backend():
    import observability as o

    calls = []

    class Rec(o.MetricsBackend):
        def gauge(self, metric, value, tags=None):
            calls.append(("g", metric, value, tags))

        def count(self, metric, value=1, tags=None):
            calls.append(("c", metric, value, tags))

    o.set_metrics_backend(Rec())
    try:
        o.emit_gauge("grug.sqs.stalled", 1.0, {"queue": "q"})
        o.emit_count("grug.elder.tier_served", 1, {"tier": "t"})
    finally:
        o.set_metrics_backend(None)
    assert calls == [
        ("g", "grug.sqs.stalled", 1.0, {"queue": "q"}),
        ("c", "grug.elder.tier_served", 1, {"tier": "t"}),
    ]


# ── everything Datadog sits behind the two seams (#1699) ─────────────


def test_enforcement_gauge_reaches_an_installed_backend_with_the_switch_off(monkeypatch):
    import observability as o

    monkeypatch.delenv("GRUG_DATADOG_ENABLED", raising=False)
    monkeypatch.delenv("DD_AGENT_HOST", raising=False)
    seen = []

    class Rec(o.MetricsBackend):
        def gauge(self, metric, value, tags=None):
            seen.append((metric, value, tags))

    o.set_metrics_backend(Rec())
    try:
        emit_enforcement_metric("o/r", "external", persona="elder")
    finally:
        o.set_metrics_backend(None)
    assert seen == [(
        "grug.enforcement.state", 0.5,
        {"repo": "o/r", "persona": "elder", "enforcement_type": "external"},
    )]


def test_default_tracing_is_a_noop_when_switch_off(monkeypatch):
    import observability as o

    monkeypatch.delenv("GRUG_DATADOG_ENABLED", raising=False)
    tracing = o.get_tracing_backend()
    assert type(tracing) is o.TracingBackend
    tracing.warmup("x")
    tracing.flush()
    with tracing.llm_span(name="x") as span:
        tracing.annotate(span=span, metrics={"n": 1})
        assert tracing.export_span(span) is None
    tracing.submit_evaluation(label="l")


def test_tracing_is_datadog_when_switch_on(monkeypatch):
    import observability as o

    monkeypatch.setenv("GRUG_DATADOG_ENABLED", "true")
    assert isinstance(o.get_tracing_backend(), o.DatadogTracing)


def test_model_call_spans_reach_an_installed_tracing_backend(monkeypatch):
    import llm_client as lc
    import observability as o

    monkeypatch.delenv("GRUG_DATADOG_ENABLED", raising=False)
    seen = []

    class Rec(o.TracingBackend):
        def llm_span(self, **kw):
            seen.append(("llm_span", kw["name"]))
            return super().llm_span(**kw)

        def annotate(self, **kw):
            seen.append(("annotate", kw["metrics"]))

        def export_span(self, span):
            return {"span_id": "1", "trace_id": "2"}

        def submit_evaluation(self, **kw):
            seen.append(("submit_evaluation", kw["label"]))

    o.set_tracing_backend(Rec())
    try:
        with lc._llmobs_llm(name="n") as span:
            lc._llmobs_annotate(span=span, metrics={"t": 1})
        assert lc._llmobs_export(span) == {"span_id": "1", "trace_id": "2"}
        lc._llmobs_submit_evaluation(label="l")
    finally:
        o.set_tracing_backend(None)
    assert seen == [("llm_span", "n"), ("annotate", {"t": 1}), ("submit_evaluation", "l")]


def test_missing_tracer_is_a_noop_with_one_warning(monkeypatch, caplog):
    """Switched on without the package: spans do nothing, and the log says so
    once instead of on every model call."""
    import observability as o

    monkeypatch.setitem(sys.modules, "ddtrace", None)
    monkeypatch.setitem(sys.modules, "ddtrace.llmobs", None)
    tracing = o.DatadogTracing()
    with caplog.at_level("WARNING", logger="grug.observability"):
        for _ in range(2):
            with tracing.llm_span(name="x") as span:
                tracing.annotate(span=span)
            assert tracing.export_span(span) is None
            tracing.submit_evaluation(label="l")
            tracing.warmup("x")
            tracing.flush()
    assert [r.getMessage() for r in caplog.records] == [
        "llmobs_import_failed_falling_back_to_noop",
    ]


def test_only_observability_imports_the_vendor_tracer():
    """The one place that may import it. `datadog_switch` starts the process
    under its launcher and imports nothing."""
    import ast

    services = Path(__file__).resolve().parents[2]
    hits = set()
    for path in services.rglob("*.py"):
        if "tests" in path.parts or any(part.startswith(".") for part in path.parts):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = (
                [a.name for a in node.names] if isinstance(node, ast.Import)
                else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            )
            if any(n.split(".")[0] in {"ddtrace", "datadog"} for n in names):
                hits.add(path.relative_to(services).as_posix())
    assert hits == {"_shared/observability.py"}
