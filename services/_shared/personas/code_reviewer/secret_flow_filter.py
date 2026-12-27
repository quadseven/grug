"""Deterministic post-filter for `secret-in-log-or-trace` findings (#1928).

The model raised this rule on code that leaks nothing: a parameter whose
`description` only says what a key is for, and a Pulumi secret written to
a SecureString parameter (the framework redacts it in preview and apply).

This module is the backstop: it runs on the model's findings in the
funnel and drops a `secret-in-log-or-trace` finding on a Python file (a
JSON file is below) only when the flagged statement shows no route for a secret VALUE to reach a
log, a trace, an output or a plain field:

- the flagged line sits in a `description`-like keyword whose value is a
  plain string literal (text naming a purpose carries no value);
- the flagged statement binds a plain string literal, or wraps a value
  with `Output.secret(...)` / `pulumi.secret(...)`;
- the flagged statement is a sink call (`pulumi.export`, `print`, a log
  method) whose every argument is wrapped as a secret;
- the flagged line is the `value` keyword of a resource declared
  `type="SecureString"` (a line on the call opening or another keyword is kept).

On a JSON file (#1943) it drops the finding only when the flagged line is
one whole member of an inventory that maps names to parameter-store paths:
every string value outside a named metadata key is a path reference
such as `/app/llm/example_api_key`, and no key or path segment is shaped
like a credential. The model read a key named `private_key` as the key
itself. A literal value, a credential-shaped segment and a line that is not
one whole member are kept.

On a Python comment (#1956) it drops the finding only when the flagged line
is a full-line comment whose comment block reads as a measurement (an ISO
date, a coordinate triple, or a duration beside an issue reference) and holds nothing shaped like an address, a
private hostname, an e-mail, a device address, a credential or a long
token: a dated test-realm reading or a game-world position is not a secret.

On a YAML file the finding must sit on a full-line comment whose block holds
nothing sensitive and no commented-out setting, and the block must read as a
measurement or as plain prose: ordinary words and sentence marks, with no
digit, colon, quote or oddly cased word. A secret made only of ordinary words
passes for prose. Every other YAML line keeps its finding.

Anything with a sink that takes an unwrapped argument is KEPT, as is a
description built by interpolation, a secret written to any other field
(including a non-secure parameter type), a file that does not parse and a
line that is out of range. Pure: findings in, findings out. No IO.
"""

from __future__ import annotations

import ast
import json
import re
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
# A parameter-store path a sync job reads at runtime: a leading slash and
# plain segments. The path names where the value lives; it is not the value.
_REFERENCE_PATH = re.compile(r"(?:/[A-Za-z0-9_.-]+)+")
# A key or segment shaped like a credential rather than a name: a known
# provider prefix, a PEM header or a long unbroken token run.
_CREDENTIAL_SHAPE = re.compile(
    r"^(?:gh[opsur]_|github_pat_|glpat-|sk-|xox[abeprs]-|AKIA|ASIA|AIza)"
    r"|-----BEGIN"
    r"|^[A-Za-z0-9_+=-]{40,}$",
)
# The inventory's own control keys. Their values name consumers or flags,
# not parameter paths. Any other `_` key is treated as data.
_METADATA_KEYS = frozenset({"_doc", "_restart", "_check_only", "_optional"})


# What makes a comment a measurement: an ISO date, an (x, y, z) position, or
# a duration in a block that names the issue it was read for.
_ISO_DATE = re.compile(r"\b20\d\d-\d\d-\d\d\b")
_COORDINATE = re.compile(r"\(\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*\)")
_ISSUE_REF = re.compile(r"(?<![\w&])#\d{2,}\b")
_DURATION = re.compile(r"\b\d+(?:\.\d+)?\s+(?:#\s*)?(?:seconds?|minutes?|hours?|days?)\b")
# Anything here keeps the finding, measurement or not.
_SENSITIVE_IN_COMMENT = re.compile(
    r"\b(?:\d{1,3}\.){3}\d{1,3}\b"                      # IPv4
    r"|\b(?:[0-9a-f]{1,4}:){3,}[0-9a-f]{1,4}\b"           # IPv6 / MAC
    r"|\b(?:[0-9a-f]{2}-){5}[0-9a-f]{2}\b"                 # MAC, dashed
    r"|[\w.+-]+@[\w-]+\.\w+"                                # e-mail
    r"|\b[\w-]+(?:\.[\w-]+)*\.(?:ts\.net|local|lan|internal|home)\b"
    r"|password|passwd|passphrase|passcode|pwd|secret|token|credential"  # the word alone
    r"|(?:key|serial)\w*\s*(?:[:=]|is\b)"
    r"|(?:gh[opsur]_|github_pat_|glpat-|sk-|xox[abeprs]-|AKIA|ASIA|AIza)[\w-]{8,}"
    r"|-----BEGIN"
    r"|\b(?=[A-Za-z0-9+/=_-]*\d)(?=[A-Za-z0-9+/=_-]*[A-Za-z])[A-Za-z0-9+/=_-]{20,}\b"
    r"|\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{12,}\b"  # a bare hex key
    r"|\b(?:bearer|authorization|webhook)\b|\bapi[ _-]?key\b"
    r"|\bpass\b(?!\s+(?:must|may|can|will|should)\b)"  # "the pass must" is a run
    r"|\b(?:\w*_)?(?:pw|pin|auth)\b"
    r"|\b(?:log[ -]?[io]n|sign[ -]?in|phrase|code[ -]?word)\b"
    r"|::|://|\$[\w{(]",                      # a short IPv6, a URL, a variable
    re.IGNORECASE,
)
# One word, a colon and a value: a setting somebody commented out.
_COMMENTED_SETTING = re.compile(r"^\s*#[\s#-]*[\w.-]+:\s+\S", re.MULTILINE)
# An ordinary word, dotted or hyphenated ones included, and its sentence mark.
_PROSE_WORD = re.compile(r"(?:[A-Z]|[A-Z]?[a-z]{1,15}(?:[.'-][a-z]{1,15})*)[.,;]?")
_PROSE_LINE_WORDS = 3


def _comment_block(lines: list[str], index: int) -> str:
    """The run of full-line comments around `lines[index]`."""
    start = end = index
    while start > 0 and lines[start - 1].lstrip().startswith("#"):
        start -= 1
    while end + 1 < len(lines) and lines[end + 1].lstrip().startswith("#"):
        end += 1
    return "\n".join(lines[start:end + 1])


def _is_measurement_comment(text: str, line: int) -> bool:
    """True when 1-based `line` of `text` is a comment whose block reads as a
    measurement and holds nothing sensitive (#1956)."""
    lines = text.split("\n")
    if not 1 <= line <= len(lines) or not lines[line - 1].lstrip().startswith("#"):
        return False
    block = _comment_block(lines, line - 1)
    if _SENSITIVE_IN_COMMENT.search(block):
        return False
    if _ISO_DATE.search(block) or _COORDINATE.search(block):
        return True
    return bool(_ISSUE_REF.search(block) and _DURATION.search(block))


def _is_harmless_yaml_comment(text: str, line: int) -> bool:
    """True when 1-based `line` is a YAML comment that is a measurement or
    plain prose, in a block with no commented-out setting (#2376)."""
    lines = text.split("\n")
    if not 1 <= line <= len(lines) or not lines[line - 1].lstrip().startswith("#"):
        return False
    block = _comment_block(lines, line - 1)
    if _COMMENTED_SETTING.search(block) or _SENSITIVE_IN_COMMENT.search(block):
        return False
    return _is_measurement_comment(text, line) or all(
        len(words) >= _PROSE_LINE_WORDS and all(map(_PROSE_WORD.fullmatch, words))
        for words in (row.lstrip().lstrip("#").split() for row in block.split("\n"))
    )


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


def _credential_shaped(text: str) -> bool:
    return bool(_CREDENTIAL_SHAPE.search(text))


def _is_reference(value: str) -> bool:
    return bool(_REFERENCE_PATH.fullmatch(value)) and not any(
        _credential_shaped(segment) for segment in value.split("/")
    )


def _plain_metadata(node: object) -> bool:
    """A metadata value holds no credential-shaped string at any depth."""
    if isinstance(node, dict):
        return all(
            not _credential_shaped(k) and _plain_metadata(v)
            for k, v in node.items()
        )
    if isinstance(node, list):
        return all(_plain_metadata(item) for item in node)
    if isinstance(node, str):
        return not _credential_shaped(node)
    return True


def _references_only(node: object, found: list[str]) -> bool:
    """Walk one parsed JSON member. A value under a named metadata key
    (`_restart`, `_doc`) need not be a path but may hold no credential
    shape; every other string, including one under any other `_` key, must
    be a path reference, and no key may be credential-shaped."""
    if isinstance(node, dict):
        for key, value in node.items():
            if _credential_shaped(key):
                return False
            if key in _METADATA_KEYS:
                if not _plain_metadata(value):
                    return False
                continue
            if not _references_only(value, found):
                return False
        return True
    if isinstance(node, list):
        return all(_references_only(item, found) for item in node)
    if isinstance(node, str):
        found.append(node)
        return _is_reference(node)
    return True


def _json_line_is_reference_only(text: str, line: int) -> bool:
    """True when 1-based `line` of `text` is one whole JSON member whose
    string values are all parameter-store path references."""
    lines = text.split("\n")
    if not 1 <= line <= len(lines):
        return False
    body = lines[line - 1].strip().rstrip(",").strip()
    for candidate in ("{" + body + "}", body):
        try:
            parsed = json.loads(candidate)
        except (ValueError, RecursionError):
            continue
        found: list[str] = []
        return _references_only(parsed, found) and bool(found)
    return False


def _no_leak_route_in(path: str, text: str, line: int) -> bool:
    if path.endswith(".py"):
        return _is_measurement_comment(text, line) or _no_leak_route(text, line)
    if path.endswith(".json"):
        return _json_line_is_reference_only(text, line)
    if path.endswith((".yaml", ".yml")):
        return _is_harmless_yaml_comment(text, line)
    return False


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
            and _no_leak_route_in(finding.file, text, finding.line)
        ):
            dropped += 1
            continue
        kept.append(finding)
    return tuple(kept), dropped
