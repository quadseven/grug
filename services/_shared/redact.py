"""Best-effort secret redaction - the ONE pattern set (leaf module).

Extracted from llm_client (#546 peer review) so the derived-block
renderers (best_practices, few_shot) can redact BEFORE their sanitizers
truncate: a token cut in the middle no longer matches its pattern, so
REDACTION MUST ALWAYS RUN BEFORE ANY TRUNCATION (the same
rule llm_client._redact_payload already documents). Leaf on purpose -
imports nothing internal, so the pure modules can depend on it without
pulling llm_client's heavy deps or risking an import cycle.

False positives are acceptable; missing a real secret is not.
"""

from __future__ import annotations

import re

KEY_MASK = "[REDACTED:pem-private-key]"
# How far behind its first line a private key is looked for. The largest keys
# in use (RSA 16384) are about 13,000 characters.
KEY_WINDOW_CHARS = 32_000
_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----")
_KEY_END = re.compile(r"-----END [A-Z ]{0,40}PRIVATE KEY-----")
# The fence a prompt puts behind each part of its evidence.
_FENCE = re.compile(r"\n```(?=\n\n|\n```diff|\n?\Z)")
# A line ends at a line break, or at one written as an escape in a string.
_LINE = re.compile(r"\\{1,4}[nr]|[\r\n]")
# What can stand before a key's characters on their line: a line number, a diff
# sign, a remark sign, a quote.
_LEAD = re.compile(
    r"""(?:[ \t]*+\d++:)?[ \t]*+[+-]?[ \t"'`#*;>%(,|-]*+(?://++[ \t]++)?["'`]?"""
)
_TAIL = " \t\"'`\\,;)."
# A "+" is a sign of the code around a key only behind a quote or a space.
_JOINED = re.compile(r"""[ \t"'`]\+$""")
_PURE = re.compile(r"[A-Za-z0-9+/]++={0,2}")
_INSIDE = re.compile(r"[A-Za-z0-9+/]{16,}+={0,2}")
_WORD = re.compile(r"[a-z]{5,}|[A-Z]{5,}")
# The first characters of a key's body in its usual encodings.
_KEY_STARTS = ("MII", "MIG", "MIH", "MHc", "MHQ", "MC4", "b3BlbnNzaC1rZXk")


def _looks_random(text: str) -> bool:
    """Whether base64 characters read like key bytes and not like a name:
    capitals, small letters and digits are all there and change place nearly
    every other character."""
    kinds = ["d" if c in "0123456789+/" else "u" if c.isupper() else "l" for c in text.rstrip("=")]
    if len(kinds) < 16 or len(set(kinds)) < 3:
        return False
    changes = sum(a != b for a, b in zip(kinds, kinds[1:], strict=False))
    return changes >= (0.40 if len(kinds) >= 40 else 0.45) * len(kinds)


def _key_pieces(text: str, spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Those of neighbouring `spans` that belong to a key: all of them when
    they read like one together, else each that does alone. A plain word is
    never one."""
    pieces = [text[a:b] for a, b in spans]
    joined = "".join(pieces)
    whole = len(joined) >= 40 and _looks_random(joined)
    return [
        at for at, x in zip(spans, pieces, strict=True)
        if not _WORD.fullmatch(x)
        and (whole or _looks_random(x) or len(x) >= 8 and x.startswith(_KEY_STARTS))
    ]


def _line_spans(text: str, start: int, stop: int) -> list[tuple[int, int]]:
    """The key's characters in `text[start:stop]`, judged line by line.

    Neighbouring lines that hold base64 characters alone, behind the same
    remark sign, are judged together, so odd line breaks do not hide a key; so
    are the pieces of a key that stand in the same code (`add("...")`).
    A plain word among them is not masked."""
    out: list[tuple[int, int]] = []
    group: list[tuple[int, int]] = []
    sign: str | None = None
    # Characters inside a line of code, by the code around them.
    inside: dict[tuple[str, str], list[tuple[int, int]]] = {}

    def close() -> None:
        out.extend(_key_pieces(text, group))
        group.clear()

    while start < stop:
        found = _LINE.search(text, start, stop)
        end, after = found.span() if found else (stop, stop)
        begin = _LEAD.match(text, start, end).end()  # type: ignore[union-attr]
        core = text[begin:end].rstrip(_TAIL)
        if _JOINED.search(core):
            core = core[:-1].rstrip(_TAIL)
        lead = re.sub(r"[^#*;>%/]", "", text[start:begin])
        if core and _PURE.fullmatch(core):
            if lead != sign:
                close()
            sign = lead
            group.append((begin, begin + len(core)))
        elif core:
            close()
            words = [(m.start() + begin, m.end() + begin) for m in re.finditer(r"[^ \t]++", core)]
            if all(_PURE.fullmatch(text, a, b) for a, b in words):
                # A key whose line breaks became spaces.
                group.extend(words)
                close()
            else:
                for m in _INSIDE.finditer(text, begin, begin + len(core)):
                    around = (text[begin:m.start()], text[m.end():begin + len(core)])
                    inside.setdefault(around, []).append(m.span())
        start = after
    close()
    for spans in inside.values():
        out.extend(_key_pieces(text, spans))
    return sorted(out)


def key_spans(text: str) -> tuple[tuple[int, int], ...]:
    """Where the characters of private keys stand in `text`, in order.

    A key begins behind its BEGIN line and is looked for up to its END line,
    the next BEGIN line, the end of that part of a prompt or
    `KEY_WINDOW_CHARS`, whichever comes first. Only what reads like key bytes
    is in the answer; every other line in between is not."""
    out: list[tuple[int, int]] = []
    begins = list(_KEY_BEGIN.finditer(text))
    for n, begin in enumerate(begins):
        stop = min(begin.end() + KEY_WINDOW_CHARS, len(text))
        if n + 1 < len(begins):
            stop = min(stop, begins[n + 1].start())
        fence = _FENCE.search(text, begin.end(), stop)
        stop = fence.start() if fence else stop
        end = _KEY_END.search(text, begin.end(), stop)
        spans = _line_spans(text, begin.end(), end.start() if end else stop)
        if spans:
            out += [begin.span(), *spans, *([end.span()] if end else [])]
    return tuple(out)


def mask_keys(text: str) -> str:
    """`text` with the lines of private keys masked, one by one."""
    out, at = [], 0
    for start, end in key_spans(text):
        out += [text[at:start], KEY_MASK]
        at = end
    return "".join([*out, text[at:]])


# Pattern order: anchored format-specific first (AWS, GitHub, Slack),
# then the generic "key=value" sweeps. Private keys go before all of them
# (`mask_keys`).
SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED:aws-access-key]"),
    (re.compile(r"ghp_[A-Za-z0-9]{36,}"), "[REDACTED:github-pat]"),
    (re.compile(r"gh[ousr]_[A-Za-z0-9]{36,}"), "[REDACTED:github-token]"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{82,}"), "[REDACTED:github-fine-grained-pat]"),
    (re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"), "[REDACTED:slack-token]"),
    (re.compile(r"sk-[A-Za-z0-9]{32,}"), "[REDACTED:openai-style-key]"),
    (re.compile(r"sk-or-v1-[A-Za-z0-9]{32,}"), "[REDACTED:openrouter-key]"),
    # Generic `KEY=VALUE` env-var leak. Min-length 8 catches
    # `secret=hunter22` but not `key=42`; longer is too strict. Only the
    # value is masked: an opening quote is kept and a closing one is never
    # consumed, so the redacted code still parses as the original did (a
    # dropped quote read to Elder as an unclosed string literal).
    (re.compile(
        r'((?:password|passwd|secret|api[-_]?key|token|access[-_]?key)\s*[:=]\s*["\']?)[A-Za-z0-9_\-+/=]{8,}',
        re.IGNORECASE,
    ), r"\1[REDACTED:env-secret]"),
)


def redact_secrets(text: str) -> str:
    """Apply best-effort secret-pattern redaction. Callers that also
    truncate MUST call this first (see module docstring)."""
    text = mask_keys(text)
    for pattern, repl in SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text
