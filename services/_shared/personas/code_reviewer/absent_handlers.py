"""A finding about error handling that its own file refutes (#1143).

Live instances of 2026-12-28, all high and all wrong:

- "remove the try/except that swallows exceptions", on a file without one;
- "`except CalledProcessError: return None` in `x.py` swallows the failure",
  where no handler of that file catches this error or returns None;
- a missing `await` whose suggested line is the very line that stands there,
  with the other kind of quote marks.

The proof is the parsed Python file, never a model's answer, and the result is
a note, never a drop. Anything short of proof keeps the finding: a file that
does not parse, a handler that could catch the quoted error or has the same
body, a caught name the file does not explain, any other way to lose an error
(`finally`, `suppress`), a call that is awaited in one place and not in
another, advice instead of a claim, or a claim that may be about another file.
"""

from __future__ import annotations

import ast
import builtins
import json
import re
import subprocess
from collections.abc import Iterator
from dataclasses import replace

from personas.code_reviewer.absent_names import (
    _ELSEWHERE_RE,
    _PATH_RE,
    _SENTENCE_END_RE,
    _SPAN_RE,
    AbsentName,
)
from personas.code_reviewer.persona import Finding
from personas.code_reviewer.verify import _BLOCKING, _DOWNGRADED_SEVERITY

_SWALLOW_RULE = "silent-exception-swallow"
_AWAIT_RULE = "missing-await"
_REMOVE_TRY_RE = re.compile(
    r"\s*(?:remove|delete|drop|unwrap)\s+(?:the\s+|this\s+)?`?(?:try|except)\b", re.IGNORECASE,
)
# Words before a quote that make it advice, not a claim about the file.
_ADVICE_RE = re.compile(
    r"\b(?:use|add|write|catch|name|narrow|prefer|replace|should|must|needs?|wants?|like|instead)\b",
    re.IGNORECASE,
)
_NO_HANDLER_NOTE = (
    " [Unverified: the reviewed head of this file has no `try` to remove, "
    "so this is a note and does not block.]"
)
_NO_SUCH_HANDLER_NOTE = (
    " [Unverified: no handler in the reviewed head of this file can catch "
    "this error or has this body, so this is a note and does not block.]"
)
_FIX_STANDS_NOTE = (
    " [Unverified: the suggested line already stands in this function, "
    "which awaits every call of that name, so this is a note and does not block.]"
)


# Library errors a finding may quote, beside the builtins.
_LIBRARY_ERRORS: dict[str, type[BaseException]] = {
    "CalledProcessError": subprocess.CalledProcessError,
    "JSONDecodeError": json.JSONDecodeError,
    "SubprocessError": subprocess.SubprocessError,
    "TimeoutExpired": subprocess.TimeoutExpired,
}
_LIBRARY_HOME = {name: error.__module__.split(".")[0] for name, error in _LIBRARY_ERRORS.items()}


def _handlers(tree: ast.AST) -> list[ast.ExceptHandler]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler)]


def _may_lose_an_error(tree: ast.AST, *, tries: bool) -> bool:
    """Whether the file can drop an error by other means than a handler; with
    `tries`, any `try` counts, else one whose `finally` leaves early."""
    for node in ast.walk(tree):
        name = getattr(node, "id", None) or getattr(node, "attr", None) or getattr(node, "name", None)
        if name in ("suppress", "__exit__", "__aexit__", "contextmanager", "asynccontextmanager"):
            return True
        if getattr(node, "arg", None) == "return_exceptions":
            return True
        if isinstance(node, (ast.Try, ast.TryStar)) and (tries or any(
            isinstance(n, (ast.Return, ast.Break, ast.Continue))
            for statement in node.finalbody for n in ast.walk(statement)
        )):
            return True
    return False


def _parts(expression: ast.expr | None) -> list[ast.expr]:
    return list(expression.elts) if isinstance(expression, ast.Tuple) else [expression] if expression else []


def _name(expression: ast.expr) -> str:
    return getattr(expression, "attr", None) or getattr(expression, "id", None) or ""


def _bound_names(tree: ast.AST) -> set[str]:
    """Names the file gives a meaning of its own: assigned, or imported from
    a module that is not the home of the listed error. `*` when it imports
    names it does not spell out."""
    bound = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            bound |= {a.asname for a in node.names if a.asname}
        elif isinstance(node, ast.ImportFrom):
            bound |= {
                a.asname or a.name for a in node.names
                if a.asname or node.level or _LIBRARY_HOME.get(a.name) != node.module
            }
    return bound


def _known_error(expression: ast.expr, tree: ast.AST) -> type[BaseException] | None:
    """The class an error name stands for in this file, or None when the file
    leaves that open."""
    name, bound = _name(expression), _bound_names(tree)
    if isinstance(expression, ast.Attribute):
        module = ast.unparse(expression.value)
        return _LIBRARY_ERRORS[name] if module not in bound and _LIBRARY_HOME.get(name) == module else None
    if name in bound or "*" in bound:
        return None
    found = _LIBRARY_ERRORS.get(name) or getattr(builtins, name, None)
    return found if isinstance(found, type) and issubclass(found, BaseException) else None


def _may_catch(caught: ast.expr, quoted: type[BaseException], tree: ast.AST, depth: int = 0) -> bool:
    """Whether a handler of `caught` could be the quoted one. False only when
    the class is known and neither is a kind of the other: a builtin, a listed
    library error, or a class this file defines from such classes."""
    own = _own_class(caught, tree)
    if own is None or depth > 5:
        known = _known_error(caught, tree)
        return known is None or issubclass(quoted, known) or issubclass(known, quoted)
    # A class of the file catches only its own kind, so a parent matters only
    # when it is the quoted error or a kind of it.
    for base in own.bases:
        known = _known_error(base, tree)
        if _own_class(base, tree) is not None:
            if _may_catch(base, quoted, tree, depth + 1):
                return True
        elif known is None or issubclass(known, quoted):
            return True
    return False


def _own_class(expression: ast.expr, tree: ast.AST) -> ast.ClassDef | None:
    """The one class of that name the file defines, if nothing else has it."""
    if not isinstance(expression, ast.Name) or _bound_names(tree) & {expression.id, "*"}:
        return None
    own = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == expression.id]
    return own[0] if len(own) == 1 else None


def _body(handler: ast.ExceptHandler) -> str:
    return "\n".join(ast.unparse(statement) for statement in handler.body)


def _claimed_handlers(finding: Finding) -> Iterator[tuple[str, ast.ExceptHandler]] | None:
    """Every handler the message quotes with its body, or None when one of
    them may be advice or may stand in another file."""
    claimed: list[tuple[str, ast.ExceptHandler]] = []
    message = finding.message
    for match in _SPAN_RE.finditer(message):
        span = match.group(1).strip()
        if not re.match(r"except\b.*:\s*\S", span):
            continue
        before = _SENTENCE_END_RE.split(message[: match.start()])[-1]
        after = _SENTENCE_END_RE.split(message[match.end():])[0]
        if _ADVICE_RE.search(before) or _ELSEWHERE_RE.search(f"{before} {after}"):
            return None
        try:
            claimed.append((span, _handlers(ast.parse(f"try:\n    pass\n{span}"))[0]))
        except SyntaxError:  # shortened, as in `except X: ...` with words in it
            return None
    paths = _PATH_RE.findall(message)
    if any(finding.file != p and not finding.file.endswith(f"/{p}") for p in paths):
        return None
    return iter(claimed)


def _absent_quotes(finding: Finding, tree: ast.AST) -> tuple[str, ...]:
    """The quoted handlers, when the file holds nothing that could be any of them."""
    claimed = _claimed_handlers(finding)
    if claimed is None or _may_lose_an_error(tree, tries=False):
        return ()
    present = _handlers(tree)
    names: list[str] = []
    for span, quoted in claimed:
        errors = [_known_error(part, tree) for part in _parts(quoted.type)]
        if not errors:  # a bare `except:` is every error
            errors = [BaseException]
        for handler in present:
            if handler.type is None or _body(quoted) == _body(handler) or any(
                error is None or _may_catch(caught, error, tree)
                for error in errors for caught in _parts(handler.type)
            ):
                return ()
        if None in errors:
            return ()
        names.append(span)
    return tuple(names)


def _awaited_calls(tree: ast.AST) -> list[ast.Call]:
    """The calls that are awaited or, outside an async function, handed
    straight to `asyncio.run`, which fails inside a running loop."""
    out: list[ast.expr] = [n.value for n in ast.walk(tree) if isinstance(n, ast.Await)]
    if not isinstance(tree, ast.AsyncFunctionDef):
        out += [
            n.args[0] for n in ast.walk(tree)
            if isinstance(n, ast.Call) and n.args and ast.unparse(n.func) == "asyncio.run"
        ]
    return [n for n in out if isinstance(n, ast.Call)]


def _innermost_function(tree: ast.AST, line: int) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    around = [
        n for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.lineno <= line <= (n.end_lineno or n.lineno)
    ]
    return max(around, key=lambda n: n.lineno, default=None)


def _awaits_every_call(function: ast.FunctionDef | ast.AsyncFunctionDef, names: set[str]) -> bool:
    """Whether `function` awaits each of its calls of `names`, validly."""
    nodes = list(ast.walk(function))
    if isinstance(function, ast.FunctionDef) and any(isinstance(n, ast.Await) for n in nodes):
        return False  # an `await` outside an async function is a fault of its own
    awaited = _awaited_calls(function)
    calls = [n for n in nodes if isinstance(n, ast.Call) and _name(n.func) in names]
    return all(call in awaited for call in calls)


def _fix_stands(finding: Finding, tree: ast.AST) -> bool:
    """Whether the suggestion is one statement that the anchored function
    already holds, read as code: spacing and quote marks do not count. The
    function must also await every call of the function that the finding names."""
    try:
        wanted = ast.parse((finding.suggestion or "").strip()).body
    except SyntaxError:
        return False
    if len(wanted) != 1:
        return False
    names = {_name(call.func) for call in _awaited_calls(wanted[0])}
    if not names or not all(name and name in finding.message for name in names):
        return False
    function = _innermost_function(tree, finding.line)
    if function is None or not _awaits_every_call(function, names):
        return False
    text = ast.unparse(wanted[0])
    return any(
        isinstance(n, ast.stmt) and n is not function and ast.unparse(n) == text
        for n in ast.walk(function)
    )


def _refuted(finding: Finding, source: str) -> tuple[tuple[str, ...], str]:
    """(what the file does not hold, the note that says so)."""
    tree = ast.parse(source)
    if finding.rule_name == _AWAIT_RULE:
        stands = _fix_stands(finding, tree)
        return (("await",), _FIX_STANDS_NOTE) if stands else ((), "")
    if finding.rule_name != _SWALLOW_RULE:
        return (), ""
    if (
        _REMOVE_TRY_RE.match(finding.suggestion or "")
        and not _may_lose_an_error(tree, tries=True)
    ):
        return ("try/except",), _NO_HANDLER_NOTE
    return _absent_quotes(finding, tree), _NO_SUCH_HANDLER_NOTE


def downgrade_absent_handlers(
    findings: tuple[Finding, ...], file_contents: dict[str, str],
) -> tuple[tuple[Finding, ...], tuple[AbsentName, ...]]:
    """Turn each blocking finding on error handling that its Python file
    refutes into a note.

    Returns (findings, rows). Order is kept and an untouched finding is the
    same object. Never raises: an error keeps the finding."""
    out: list[Finding] = []
    rows: list[AbsentName] = []
    for finding in findings:
        source = file_contents.get(finding.file)
        names: tuple[str, ...] = ()
        note = ""
        if finding.severity in _BLOCKING and source is not None and finding.file.endswith(".py"):
            try:
                names, note = _refuted(finding, source)
            except Exception:  # noqa: BLE001 - verification must never abort a review
                names = ()
        if not names:
            out.append(finding)
            continue
        out.append(replace(finding, severity=_DOWNGRADED_SEVERITY, message=finding.message + note))
        rows.append(AbsentName(finding, names))
    return tuple(out), tuple(rows)
