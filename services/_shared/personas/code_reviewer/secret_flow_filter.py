"""Deterministic post-filter for `secret-in-log-or-trace` findings (#1928).

The model raised this rule on code that leaks nothing: a parameter whose
`description` only says what a key is for, and a Pulumi secret written to
a SecureString parameter (the framework redacts it in preview and apply).

This module is the backstop: it runs on the model's findings in the
funnel and drops a `secret-in-log-or-trace` finding on a Python file only
when the flagged statement shows no route for a secret VALUE to reach a
log, a trace, an output or a plain field:

- the flagged line sits in a `description`-like keyword whose value is a
  plain string literal (text naming a purpose carries no value);
- the flagged statement binds a plain string literal, or wraps a value
  with `Output.secret(...)` / `pulumi.secret(...)`;
- the flagged statement is a sink call (`pulumi.export`, `print`, a log
  method) whose every argument is wrapped as a secret;
- the flagged line is the `value` keyword of a resource declared
  `type="SecureString"` (a line on the call opening or another keyword is kept).

Anything with a sink that takes an unwrapped argument is KEPT, as is a
description built by interpolation, a secret written to any other field
(including a non-secure parameter type), a file that does not parse and a
line that is out of range. Pure: findings in, findings out. No IO.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Mapping

from personas.code_reviewer.persona import Finding

_RULE = "secret-in-log-or-trace"

# Keywords whose string value documents a thing rather than carrying data.
_DESCRIPTION_KEYWORDS = frozenset({
    "description", "help", "label", "comment", "doc", "title", "summary",
})
# Keywords that carry the stored value of a parameter resource.
_VALUE_KEYWORDS = frozenset({"value", "secret_string", "secret_value"})
# Callables whose arguments become log lines, outputs or stdout.
_SINK_NAMES = frozenset({
    "export", "print", "debug", "info", "warning", "warn", "error",
    "exception", "critical", "fatal", "log", "echo", "secho",
})
_SECURE_TYPE_ATTRS = frozenset({"SECURE_STRING", "SecureString"})


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _is_secret_wrapper(node: ast.AST) -> bool:
    """True for `Output.secret(...)`, `pulumi.Output.secret(...)` and
    `pulumi.secret(...)`. A bare method named `secret` proves nothing."""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    func = node.func
    if func.attr != "secret":
        return False
    base = func.value
    if isinstance(base, ast.Name):
        return base.id in {"Output", "pulumi"}
    # `pulumi.Output.secret`: the base must itself be rooted at `pulumi`, so
    # `holder.Output.secret(x)` on an unknown object is not trusted.
    return (
        isinstance(base, ast.Attribute)
        and base.attr == "Output"
        and isinstance(base.value, ast.Name)
        and base.value.id == "pulumi"
    )


def _span(node: ast.AST) -> int:
    return getattr(node, "end_lineno", 0) - getattr(node, "lineno", 0)


def _covers(node: ast.AST, line: int) -> bool:
    start = getattr(node, "lineno", None)
    end = getattr(node, "end_lineno", None)
    return start is not None and end is not None and start <= line <= end


def _is_plain_string(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _contains_wrapper(node: ast.AST) -> bool:
    return any(_is_secret_wrapper(sub) for sub in ast.walk(node))


def _sink_is_wrapped(call: ast.Call) -> bool:
    args = [*call.args, *(kw.value for kw in call.keywords)]
    # `pulumi.export(name, value)`: the name is a literal and carries nothing.
    data = [arg for arg in args if not _is_plain_string(arg)]
    return bool(data) and all(_contains_wrapper(arg) for arg in data)


def _is_secure_string_call(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg != "type":
            continue
        value = kw.value
        if isinstance(value, ast.Constant) and value.value in _SECURE_TYPE_ATTRS:
            return True
        if isinstance(value, ast.Attribute) and value.attr in _SECURE_TYPE_ATTRS:
            return True
    return False


def _innermost(nodes: list[ast.AST], line: int) -> ast.AST | None:
    covering = [n for n in nodes if _covers(n, line)]
    return min(covering, key=_span) if covering else None


def _sinks(stmt: ast.AST) -> list[ast.Call]:
    return [
        n for n in ast.walk(stmt)
        if isinstance(n, ast.Call) and _call_name(n) in _SINK_NAMES
    ]


def _statement_is_safe(stmt: ast.stmt, keyword: ast.keyword | None) -> bool:
    """The statement has no sink and binds a literal, a wrapped secret or a
    SecureString `value`; or every sink it has takes only wrapped data."""
    sinks = _sinks(stmt)
    if any(not _sink_is_wrapped(sink) for sink in sinks):
        return False
    if sinks:
        return True
    value = stmt.value
    if value is not None and (
        _is_plain_string(value) or _is_secret_wrapper(value)
    ):
        return True
    # Only the `value` keyword of a SecureString resource qualifies: a line
    # on the call opening or on another keyword is kept.
    return (
        keyword is not None
        and keyword.arg in _VALUE_KEYWORDS
        and any(
            isinstance(n, ast.Call) and _is_secure_string_call(n)
            for n in ast.walk(stmt)
        )
    )


def _no_leak_route(text: str, line: int) -> bool:
    """True when the statement at 1-based `line` of `text` shows no route
    for a secret value to a log, trace, output or plain field."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return False
    nodes = list(ast.walk(tree))
    keyword = _innermost([n for n in nodes if isinstance(n, ast.keyword)], line)
    if (
        keyword is not None
        and keyword.arg in _DESCRIPTION_KEYWORDS
        and _is_plain_string(keyword.value)
    ):
        return True
    stmt = _innermost([n for n in nodes if isinstance(n, ast.stmt)], line)
    if not isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.Expr)):
        return False
    return _statement_is_safe(stmt, keyword)


def filter_leak_route_findings(
    findings: Iterable[Finding], file_contents: Mapping[str, str],
) -> tuple[tuple[Finding, ...], int]:
    """Drop `secret-in-log-or-trace` findings whose statement shows no leak
    route. Returns (kept, dropped_count)."""
    kept: list[Finding] = []
    dropped = 0
    for finding in findings:
        text = file_contents.get(finding.file)
        if (
            finding.rule_name == _RULE
            and isinstance(text, str)
            and finding.file.endswith(".py")
            and _no_leak_route(text, finding.line)
        ):
            dropped += 1
            continue
        kept.append(finding)
    return tuple(kept), dropped
