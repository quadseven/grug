"""Fixed check for a wildcard a pull request adds to an access grant.

One high `wildcard-grant` finding per added line that gives:

- `*` in the `verbs` or `resources` of a Kubernetes Role or ClusterRole
  (YAML, Helm templates included), or in the `verbs` of a Terraform role;
- `*`, `service:*` or a partial wildcard such as `ssm:*Parameter` in the
  actions of an IAM statement (Terraform, JSON, YAML, Python, TypeScript).

It is code because a model reviewer answered "no findings" to `get` becoming
`*` on secrets in one run of several. The finding joins after the model
funnel, so no model can drop it either.

Silent on: a statement whose effect is Deny, `NotAction`, a read-only family
(`Get*`, `List*`, `Describe*`), the `kms:*` for the account root that AWS
writes in every key policy, test code, and a grant with
`# wildcard-ok: <reason> (repo#N)` on its line or the line above. JSON takes
no comment; there a maintainer resolves the thread.

It reads text, not a parsed document, so a Helm template that is no valid
YAML is still read. A policy built from variables is out of its sight.

Pure: hunks and file contents in; findings out.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from personas.code_reviewer.diff_parser import DiffHunk, added_lines, diff_lines
from personas.code_reviewer.persona import Finding
from personas.code_reviewer.test_paths import is_test_file

RULE = "wildcard-grant"
MAX_FILE_BYTES = 512_000
MAX_FINDINGS = 20
# How far a list or a statement is followed, so a crafted file stays cheap.
_MAX_LIST_CHARS = 20_000

_YAML = (".yaml", ".yml")
_TERRAFORM = (".tf",)
_CODE = (".py", ".ts")
_COVERED = (*_YAML, *_TERRAFORM, *_CODE, ".json")

_ROLE_RE = re.compile(r"""(?m)^\s*(?:-\s+)?kind:\s*["']?(?:Cluster)?Role["']?\s*(?:#.*)?$""")
_DOC_RE = re.compile(r"(?m)^---.*$")
_RBAC_KEY_RE = re.compile(r"""(?m)^[ \t]*(?:-[ \t]+)?["']?(verbs|resources)["']?[ \t]*:""")
_TF_VERBS_KEY_RE = re.compile(r"(?m)^[ \t]*(verbs)[ \t]*=")
_IAM_KEY_RE = re.compile(r"""(?<![\w.-])["']?(Action|actions)["']?[ \t]*[:=](?!=)""")
_STAR_RE = re.compile(r"""["'](\*(?:/\*)?)["']""")
_IAM_WILD_RE = re.compile(r"(?<![\w:*./-])(\*|[a-z][a-z0-9-]{0,40}:[A-Za-z*]{0,80}\*[A-Za-z*]{0,80})(?![\w*:/])")
_READ_ONLY_RE = re.compile(r"^[a-z0-9-]+:(?:Get|List|Describe|BatchGet|Head)[A-Za-z*]*$")
_DENY_RE = re.compile(r"""(?i)\beffect["']?\s*[:=]\s*["']?(?:[\w.]*\.)?deny\b""")
_ACCOUNT_ROOT_RE = re.compile(r"arn:aws[\w-]*:iam::[^\"']*:root")
_OK_RE = re.compile(r"(?:#|//)\s*wildcard-ok:.*#\d+")
_COMMENT_RE = re.compile(r"(?m)(?:^|(?<=\s))(?:#|//).*$")
_BLOCK_ITEM_RE = re.compile(r"[ \t]*-(?:[ \t]|$)")


def _blank_comments(text: str) -> str:
    """`text` with comments as spaces, so every offset stays true."""
    return _COMMENT_RE.sub(lambda m: " " * len(m.group(0)), text)


def _line_end(text: str, pos: int) -> int:
    end = text.find("\n", pos)
    return len(text) if end < 0 else end


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _value_end(text: str, key_start: int, pos: int, *, yaml: bool) -> int:
    """Where the value that starts at `pos` ends: the closing bracket of a
    list, the last item of a YAML block list, or the end of the line."""
    head = re.compile(r"\s*\[").match(text, pos)
    if head:
        close = text.find("]", head.end(), head.end() + _MAX_LIST_CHARS)
        return close if close >= 0 else _line_end(text, pos)
    end = _line_end(text, pos)
    if not yaml or text[pos:end].strip():
        return end
    line_start = text.rfind("\n", 0, key_start) + 1
    key_line = text[line_start:end]
    column = _indent(key_line)
    if _BLOCK_ITEM_RE.match(key_line):
        column += 1  # `- verbs:`: an item at the dash's own column is the next rule
    while end < len(text):
        nxt = _line_end(text, end + 1)
        line = text[end + 1:nxt]
        if line.strip() and not (_BLOCK_ITEM_RE.match(line) and _indent(line) >= column):
            break
        end = nxt
    return end


def _brace_block(text: str, pos: int) -> str | None:
    """The innermost `{...}` around `pos`, or None when there is none."""
    text = text[max(0, pos - _MAX_LIST_CHARS):pos + _MAX_LIST_CHARS]
    pos = min(pos, _MAX_LIST_CHARS)
    depth, start = 0, pos
    while start > 0:
        start -= 1
        if text[start] == "}":
            depth += 1
        elif text[start] == "{":
            if depth == 0:
                break
            depth -= 1
    else:
        return None
    depth = 0
    for end in range(start, len(text)):
        depth += {"{": 1, "}": -1}.get(text[end], 0)
        if depth == 0:
            return text[start:end + 1]
    return text[start:]


def _yaml_item(text: str, pos: int) -> str:
    """The YAML list item around the key at `pos`, read from indentation."""
    lines = text.splitlines()
    here = text.count("\n", 0, pos)
    column = _indent(lines[here])
    first = here
    while first > 0 and not (_BLOCK_ITEM_RE.match(lines[first]) and _indent(lines[first]) <= column):
        first -= 1
    dash = _indent(lines[first])
    last = here + 1
    while last < len(lines) and (not lines[last].strip() or _indent(lines[last]) > dash):
        last += 1
    return "\n".join(lines[first:last])


def _grants_nothing_new(text: str, pos: int, token: str, *, yaml: bool) -> bool:
    """True for a Deny statement and for the account root's `kms:*`."""
    block = _brace_block(text, pos)
    if block is None:
        block = _yaml_item(text, pos) if yaml else ""
    if _DENY_RE.search(block):
        return True
    return token == "kms:*" and bool(_ACCOUNT_ROOT_RE.search(block))  # noqa: S105 - an IAM action


def _rbac(text: str, path: str) -> Iterator[tuple[int, str, str]]:
    """(offset, key, wildcard) for each `*` in a role's verbs or resources."""
    if path.endswith(_TERRAFORM):
        spans, key_re = [(0, len(text))], _TF_VERBS_KEY_RE
    elif path.endswith(_YAML):
        cuts = [0, *(m.end() for m in _DOC_RE.finditer(text)), len(text)]
        spans = [(a, b) for a, b in zip(cuts, cuts[1:], strict=False) if _ROLE_RE.search(text, a, b)]
        key_re = _RBAC_KEY_RE
    else:
        return
    for start, stop in spans:
        for key in key_re.finditer(text, start, stop):
            end = _value_end(text, key.start(1), key.end(), yaml=path.endswith(_YAML))
            for star in _STAR_RE.finditer(text, key.end(), end):
                yield star.start(1), key.group(1), star.group(1)


def _iam(text: str, path: str) -> Iterator[tuple[int, str, str]]:
    """(offset, key, wildcard) for each wildcard action a statement allows."""
    yaml = path.endswith(_YAML)
    for key in _IAM_KEY_RE.finditer(text):
        name = key.group(1)
        end = _value_end(text, key.start(1), key.end(), yaml=yaml)
        for wild in _IAM_WILD_RE.finditer(text, key.end(), end):
            token = wild.group(1)
            if token == "*" and name == "actions" and not path.endswith(_TERRAFORM):  # noqa: S105 - an IAM wildcard, not a secret
                continue  # too common a word in code to read as IAM alone
            if _READ_ONLY_RE.match(token) or _grants_nothing_new(text, key.start(1), token, yaml=yaml):
                continue
            yield wild.start(1), name, token


def _hunk_text(hunks: list[DiffHunk]) -> str:
    """The new side of a file's hunks at their own line numbers, for a file
    whose content the review did not fetch."""
    rows: dict[int, str] = {}
    for hunk in hunks:
        n = hunk.new_start
        for raw in diff_lines(hunk.body):
            if raw.startswith(("@@", "\\", "-")):
                continue
            rows[n] = raw[1:]
            n += 1
    if not rows or max(rows) > MAX_FILE_BYTES:
        return ""
    return "\n".join(rows.get(n, "") for n in range(1, max(rows) + 1))


def _message(key: str, tokens: list[str]) -> str:
    named = ", ".join(f"`{t}`" for t in tokens)
    return (
        f"This line grants a wildcard in `{key}`: {named}. It permits every matching operation, "
        "those added later included. Name the ones this identity uses. If the wildcard is meant, "
        "say why on the line above as `# wildcard-ok: <reason> (repo#N)` with a ticket."
    )


def _scan_file(path: str, text: str, added: set[int]) -> Iterator[Finding]:
    lines = text.splitlines()
    code = _blank_comments(text)
    by_line: dict[int, tuple[str, list[str]]] = {}
    lower = path.lower()
    for scan in (_rbac, _iam):
        for offset, key, token in scan(code, lower):
            line = code.count("\n", 0, offset) + 1
            if line in added:
                tokens = by_line.setdefault(line, (key, []))[1]
                if token not in tokens:
                    tokens.append(token)
    for line, (key, tokens) in sorted(by_line.items()):
        if any(_OK_RE.search(row) for row in lines[max(0, line - 2):line]):
            continue
        yield Finding(
            file=path, line=line, severity="high", rule_name=RULE,
            message=_message(key, tokens), suggestion=None, effort="quick-win", category="security",
        )


def scan_wildcard_grants(
    hunks: tuple[DiffHunk, ...], file_contents: dict[str, str],
) -> tuple[Finding, ...]:
    """One high finding per added line that grants a wildcard."""
    by_file: dict[str, list[DiffHunk]] = {}
    for hunk in hunks:
        path = hunk.file_path
        if not path.lower().endswith(_COVERED):
            continue
        if path.lower().endswith((*_CODE, ".json")) and is_test_file(path):
            continue
        by_file.setdefault(path, []).append(hunk)
    out: list[Finding] = []
    for path, file_hunks in by_file.items():
        added = {n for hunk in file_hunks for n, _ in added_lines(hunk)}
        text = file_contents.get(path) or _hunk_text(file_hunks)
        if len(text) > MAX_FILE_BYTES:
            text = _hunk_text(file_hunks)
        for finding in _scan_file(path, text, added):
            out.append(finding)
            if len(out) >= MAX_FINDINGS:
                return tuple(out)
    return tuple(out)
