#!/usr/bin/env python3
"""Block private-infrastructure identifiers from reaching a PUBLIC repo.

WHY THIS EXISTS
---------------
templates/public-repo/AGENTS.md is the written rule: nothing identifying a
specific person, a specific private network, or a specific credential may
appear anywhere in a public repo, on any surface. A policy file is not
enforcement, and the evidence said enforcement was what was missing - every
public repo in the fleet was checked and none had a per-PR leak check, so each
fix had been a one-time manual scrub sitting next to an unscrubbed sibling.

None of what leaks here is secret-SHAPED. No key, no token, no password - so a
secret scanner has no opinion and neither did review. What leaks is topology and
identity: hostnames tell a stranger what to look for, private repo names tell
them where, and a first name tells them who.

THE DESIGN TRAP
---------------
A deny-list naming the real hosts CANNOT live in a public repo - that file would
BE the leak, published in the exact place it is meant to protect. So the check
is two layers:

  Layer 1  The patterns below match generic SHAPES, never specific names. They
           are safe to read publicly, they catch identifiers nobody has thought
           to add yet, and they need no credentials. That is why they are the
           default: a guard that needs credentials to run is a guard that gets
           skipped.
  Layer 2  Specific terms that have no generic shape (products, projects,
           PEOPLE) are fetched at runtime from SSM via --deny-list-ssm and are
           never stored here. Optional, because most repos have no AWS auth.

FAIL CLOSED, ALWAYS
-------------------
Every way this script can fail to do its job exits non-zero. It never reports
"clean" because it could not look:

  - `git diff` returning non-zero is fatal (an unresolvable range must not read
    as an empty diff, which would print "clean" and exit 0).
  - --require-changes makes an EMPTY diff fatal, so a caller that knows the PR
    changed files can refuse a scan that silently saw nothing.
  - An SSM read that errors, or resolves to an empty value, is fatal. Degrading
    to "generic shapes only" would mean the guard quietly stops covering the
    exact terms someone deliberately added to it.

EXIT CODES (a contract - the reusable workflow's warn mode depends on it)
    0  clean
    1  findings (a real hit; this is the only code a warn-mode caller may soften)
    2  usage or environment error (could not scan - never soften this)

USAGE
    check_private_leaks.py --staged                     # pre-commit: staged diff
    check_private_leaks.py --diff BASE...HEAD           # CI: a PR's diff and commits
    check_private_leaks.py --text-file body.md          # an issue/PR body
    check_private_leaks.py --tree                       # every tracked file
    check_private_leaks.py --pre-push --personal-data   # a git pre-push hook
    check_private_leaks.py --diff A...B --allow-repo-ref my-org/my-repo
    check_private_leaks.py --text-file b.md --deny-list-ssm /path/to/param

FULL-TREE MODE (--tree)
-----------------------
A diff scan only sees what a PR adds, so an identifier that was already in the
tree when the guard was switched on is never flagged. --tree scans every file
`git ls-files` reports (plus each path itself, since a file name can carry a
host name), for a scheduled sweep. Binary files (a NUL byte in the first 8 KiB) are
skipped and counted. `git ls-files` failing, or listing no files, exits 2: a
sweep that looked at nothing must not report clean.

WHAT A FINDING SAYS
-------------------
A place and a rule, in every mode: the file and line (for a diff, the line in
the new version), and each rule that line hits. Never the match, and not its
length: the output lands in a public log, which keeps what an edit takes out of
the text. A file name that is itself a hit is given by its position instead.

PERSONAL DATA (--personal-data)
-------------------------------
Real people's mail and street addresses have no place in any repo, private
ones included: a private repo is still copied to every clone, runner and
model. Two rule kinds serve that, on in every mode:

  [personal-data]       generic shapes: a personal-mail domain, a US street
                        address (ordinal streets, directions and a unit
                        included) and a `City, ST 12345` line. Placeholder
                        domains and bot mailboxes pass.
                        The marker 'personal-data-allow' exempts one line; the
                        generic leak markers do not.
  [personal-deny-list]  household values: the deny-list terms with an `@`, or
                        starting with a house number. No marker exempts these.

--personal-data turns the other rules off, so a private repo's own hosts and
names stay legal there. With --deny-list-ssm it needs at least one household
term; a list that has none exits 2.

RELATIONSHIP TO grug's COPY
---------------------------
This started as quadseven/grug's scripts/check_private_leaks.py, the only leak
guard that existed in the fleet, and keeps its pattern semantics. Three
deliberate differences, all needed to make one script serve every repo:

  1. The "this repo's own issue refs are fine" exemption was hardcoded to one
     repo name. It is now --allow-repo-ref, supplied by the caller, and exempts
     exactly the repo named: `<owner>/<repo>` covers that repo's qualified and
     bare refs, a bare `<repo>` only its bare refs. In Actions the run's own
     GITHUB_REPOSITORY is always allowed in both forms.
  2. The cross-repo-ref pattern missed the FULLY-QUALIFIED form (`<owner>/<repo>#1`
     slipped past the lookbehind entirely), which is the more revealing of the
     two. It now matches both forms.
  3. Two shapes were added for AGENTS.md bullets that had no pattern at all: a
     local user path (`/Users/<name>`) and a MAC address. Both measured zero
     hits across this repo's full history before being added.

Layer 2 (the deny-list) follows grug's semantics exactly, because the one real
deny-list in the estate is written in grug's format and a consumer pointed at
it must read it the same way:

  - ONE TERM PER LINE, blank lines and `#` comments dropped. Whitespace
    splitting would turn a full name into two unrelated single-word rules, and
    would turn every word of a `# comment` line into a rule that fires on
    ordinary prose.
  - Anchored on word-ish boundaries where the term's own edge is
    alphanumeric, so a short first name does not fire inside an ordinary word,
    while a path or domain fragment still matches mid-path.
  - A deny-list hit is NEVER echoed. The findings print to a PUBLIC Actions
    log; echoing the matched text would republish the protected term there and
    label it as protected. Only its rule and its place are shown.
  - Every run prints how many shape patterns and deny-list terms it loaded, so
    "clean" always says whether the half that matches people was on.
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator
from operator import itemgetter

# Generic shapes only. Every entry must be safe to read in a public repo, so
# describe the SHAPE of a private identifier, never an instance of one. Each
# maps to a bullet in templates/public-repo/AGENTS.md.
PROVENANCE = "private-provenance"

PATTERNS: list[tuple[str, str, str]] = [
    (
        PROVENANCE,
        r"<!--\s*fleet:sig\s+v\d+\s+[^>]*\b(?:host|session)=[^\s>]+[^>]*-->",
        "an agent signature containing a private host or session identifier",
    ),
    (
        "tailnet-host",
        # RFC 2606 keeps `.invalid` for names that never exist, so a host that
        # ends there is an example. It has to be the end: `.invalid.com` is not.
        r"\b[a-z0-9-]+\.ts\.[a-z0-9-]+\.(?!invalid(?![\w-]|\.\w))[a-z]{2,}\b",
        "a tailnet hostname (private overlay network address)",
    ),
    (
        "tailscale-ip",
        # The (?<![\d.]) / (?!\.\d) guards keep a run of dotted numbers (an
        # SVG path's "7.86 10.92.58.11.79", a version string) from matching:
        # an address is exactly four octets, not four taken from a longer run.
        r"(?<![\d.])\b100\.(?:6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.\d{1,3}\.\d{1,3}\b(?!\.\d)",
        "a CGNAT/Tailscale IP (the 100.64/10 range)",  # leak-guard-allow: RFC range, not a host
    ),
    (
        "rfc1918-ip",
        r"(?<![\d.])\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}"
        r"|172\.(?:1[6-9]|2[0-9]|3[01])\.\d{1,3}\.\d{1,3})\b(?!\.\d)",
        "a private-range IP address",
    ),
    (
        "server-hostname",
        r"\b(?:srv|usr)-[a-z0-9]+(?:-[a-z0-9]+)+\b",
        "an internal server hostname (srv-*/usr-* naming convention)",
    ),
    (
        "cluster-node",
        r"\bk8s-[a-z0-9]+-[a-z0-9-]*worker-\d+\b",
        "a Kubernetes worker-node name",
    ),
    (
        "local-user-path",
        # AGENTS.md: "a path that reveals a real local username". The lookahead
        # holds the accounts that are a CI runner or a container convention, not
        # a person - /home/runner/work is on every Actions log line - plus the
        # placeholder names docs are supposed to use.
        # The lookbehind keeps a URL path out: `github.com/users/<org>` is
        # a web page, not a home directory. A real path starts the token.
        r"(?:(?<![\w.])/Users/|(?<![\w.])/home/|[A-Za-z]:\\Users\\)"
        r"(?!(?:runner|root|ubuntu|user|username|node|vscode|git|app|appuser|"
        r"jenkins|actions|circleci|docker|linuxbrew|ec2-user|nobody|www-data|"
        r"you|me|name|example|your-name|placeholder)\b)"
        r"[a-z][a-z0-9._-]{1,30}\b",
        "a filesystem path containing a real local username",
    ),
    (
        "mac-address",
        # A run of exactly 32 bytes is a SHA-256 certificate fingerprint, which
        # is public. The lookbehind starts at the head of a run, so its later
        # bytes are not read as an address of their own. Runs of 8 and 20 bytes
        # stay hits: they can be hardware addresses as well.
        r"(?<!\b[0-9a-f]{2}:)\b(?!(?:[0-9a-f]{2}:){31}[0-9a-f]{2}\b(?!:[0-9a-f]{2}\b))"
        r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}\b",
        "a MAC address (a real device identifier)",
    ),
    (
        "stray-mention",
        # AGENTS.md: "an @-mention of anyone who is not already part of the
        # conversation". The one exception to "shapes, never instances": this
        # handle is already public, it is the review bot's NAME but a real,
        # unrelated user's HANDLE, and agents keep writing it believing it
        # summons the bot. A backticked handle is a code span, not a mention,
        # so the backtick lookbehind keeps the policy text itself clean; the
        # lookbehind/ahead also keep an email address and a decorator clean.
        r"(?<![\w`.@/-])@grug(?![\w.-])",  # leak-guard-allow: the pattern itself
        "an @-mention of an unrelated real user (the bot is grug-tribe[bot], "
        "driven by /grug commands); a mention notifies and subscribes them",
    ),
]

PERSONAL = "personal-data"  # rule name for the generic personal shapes
PERSONAL_ALLOW_MARKER = "personal-data-allow"

# Generic shapes, safe to read publicly. No fixture value belongs in this repo.
PERSONAL_MAIL = re.compile(
    r"(?<![\w.+-])"
    r"(?!(?:no-?reply|do-?not-?reply|mailer-daemon|postmaster|notifications?)@)"
    r"[a-z0-9][a-z0-9._%+-]*@"
    r"(?:gmail\.com|googlemail\.com|(?:yahoo|ymail|hotmail|outlook|live)(?:\.[a-z]{2,3}){1,2}"
    r"|msn\.com|icloud\.com|me\.com|mac\.com|aol\.com|proton\.me|protonmail\.(?:com|ch)"
    r"|pm\.me|fastmail\.(?:com|fm)|hey\.com|gmx\.(?:com|de|net)|zoho\.com|mail\.com"
    r"|comcast\.net|verizon\.net|att\.net|sbcglobal\.net|cox\.net|charter\.net)"
    r"(?![\w-])",  # personal-data-allow: the pattern itself
    re.I,
)
# Case-sensitive on purpose: capitals are what separate an address from prose.
# A street name is a capitalized word or an ordinal (the numbered streets of a
# grid city); a unit (apartment, unit, suite, `#`) may follow the type.
STREET_ADDRESS = re.compile(
    r"\b\d{1,6}[A-Z]?\s+"
    r"(?:(?:[NSEW]|NE|NW|SE|SW)\.?\s+|(?:North|South|East|West)\s+)?"
    r"(?:(?:[A-Z][a-z]+|\d{1,4}(?:st|nd|rd|th))\s+){1,4}"
    r"(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Drive|Dr|Lane|Ln|Court|Ct"
    r"|Terrace|Ter|Circle|Cir|Highway|Hwy|Parkway|Pkwy|Place|Pl|Way)\b"
    r"(?:\.?,?\s*(?:Apt|Apartment|Unit|Suite|Ste|#)\.?\s*[A-Za-z0-9-]+)?"
)
# The city, state and ZIP line of a mailing address: `City, ST 12345[-6789]`.
# PR (Puerto Rico) is left out: `Merged, PR 12345` is fleet prose, not an address.
US_STATES = (
    "AL|AK|AZ|AR|CA|CO|CT|DE|DC|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO"
    "|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY"
)
CITY_STATE_ZIP = re.compile(
    r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2},\s*(?:" + US_STATES + r")\s+\d{5}(?:-\d{4})?\b"
)
PERSONAL_RULES: list[tuple[str, re.Pattern[str], str]] = [
    (PERSONAL, PERSONAL_MAIL, "a personal mail address"),
    (PERSONAL, STREET_ADDRESS, "a street address"),
    (PERSONAL, CITY_STATE_ZIP, "a city, state and ZIP line"),
]

# The cross-repo-ref rule is not in PATTERNS because it is not a constant: the
# caller's allow-list is spliced into it per run. An `<owner>/<repo>` entry may
# be referenced as `<owner>/<repo>#123` or `<repo>#123`, a bare `<repo>` entry
# only as `<repo>#123`; anything else in that shape is treated as possibly
# naming a private repo. A bare `#123` is always this repo's
# own issue and is never matched.
REPO_REF_WHY = "a cross-repo issue reference (may name a private repo)"


# The URL form of the same leak: a link into another repo of this org,
# `https://github.com/<owner>/<repo>/...`. `repo_ref_pattern` sees the
# `<owner>/<repo>#123` shorthand and never the full URL, and in a real
# redaction (2026-12-13) the shorthand refs around a link were caught while
# the full link sailed through - the one form a reader can open directly.
# Scoped to this org's owner: links to other people's repos are ordinary
# public context, and only our own owner's repo names can name a private
# repo of ours.
ORG_OWNER = "quadseven"
REPO_URL_WHY = "a URL into another repository of this org (may name a private repo)"


def repo_url_pattern(allowed: list[str], owner: str = ORG_OWNER) -> str:
    """Build the repo-URL regex with `allowed` exempted.

    Matches `https?://[www.]github.com/<owner>/<repo>` plus any path for a
    `<repo>` no allow entry exempts. An `<owner>/<repo>` entry exempts that
    repo; a bare entry exempts that name under this org, mirroring
    `repo_ref_pattern`. The name charset is the same one `repo_ref_pattern`
    uses, so a dotted name stops its match early - still flagged unless
    exempt, just named short in the printed match.

    The exemption must reach a `/`, `?`, `#`, `.`, `)`, `>`, `]`, a quote,
    whitespace, or the end of the line: an exemption for one name must not
    swallow a longer name that starts with it (`infra` vs `infra-public`).
    The `.` is deliberate - a sentence period right after an allowed repo's
    URL, and the `.git` on a clone URL, both end the name. The markdown and
    bracket closers `)`, `>` and `]` end it the same way - a link such as
    `[text](https://github.com/<owner>/<allowed-repo>)` is ordinary prose,
    and a `)` is never part of a repo name. A quote ends it the same way -
    code embeds URLs in strings (`referer = "https://github.com/<owner>/<allowed-repo>"`),
    and a quote character is never part of a repo name. Whitespace ends it
    because prose and shell commands both write a URL bare in the middle of
    a line (`see https://github.com/<owner>/<allowed-repo> for details`).
    The cost is that a private repo whose name extends an allowed name past
    any of those characters is only caught in its shorthand form.
    """
    forms: set[str] = set()
    for entry in allowed:
        if "/" in entry:
            if entry.split("/", 1)[0] == owner:
                forms.add(entry.split("/", 1)[1])
        else:
            forms.add(entry)
    exempt = ""
    if forms:
        exempt = '(?!(?:%s)(?:[/?#.)>\\]"\'\\s]|$))' % "|".join(re.escape(f) for f in sorted(forms))
    return (
        r"https?://(?:www\.)?github\.com/"
        + re.escape(owner)
        + r"/"
        + exempt
        + r"(?:[a-z][a-z0-9_]*(?:-[a-z0-9]+)*[a-z0-9])"
        + r"(?:/[^\s)>\]]*)?"
    )


# GitHub's own rule for an owner and a repo name, so a value that is not one
# never becomes part of the exemption.
ACTIONS_REPO_RE = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")


def actions_repository() -> list[str]:
    """The repo an Actions run belongs to, as an allowed `<owner>/<repo>`.

    In a reusable workflow GITHUB_REPOSITORY is the CALLER's repo, and no pull
    request can set it. Callers pinned to a reusable that passed only the bare
    name (`--allow-repo-ref <repo>`) had every `<owner>/<repo>#1` ref to
    themselves flagged once a bare name stopped exempting the qualified form
    (2026-10-20); this restores exactly that, for that one repo. Empty outside
    Actions or when the value is not an `<owner>/<repo>`.
    """
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    return [repo] if ACTIONS_REPO_RE.fullmatch(repo) else []


def repo_ref_pattern(allowed: list[str]) -> str:
    """Build the cross-repo-ref regex with `allowed` exempted.

    Both forms are matched: bare `<repo>#1` and fully-qualified `<owner>/<repo>#1`.
    grug's original matched only the bare form - the lookbehind that stops
    the repo half of a qualified ref matching on its own also meant the whole
    qualified ref sailed through untouched - and that is the form that names the
    owner too.

    The final char before `#` must be alphanumeric: prose like "Post-#77" is a
    hyphenated word followed by THIS repo's issue number, not a repo reference,
    and that shape was 91 of the first 99 hits when the rule was first written.

    An allowed entry exempts exactly that repo. `<owner>/<repo>` exempts
    `<owner>/<repo>#1` and bare `<repo>#1`; a bare `<repo>` exempts only bare
    `<repo>#1`. The exemption is a lookahead at the start of the WHOLE ref,
    owner included, that must reach the `#`: anchored after the owner and
    ended with `\\b`, `<repo>` also exempted `<repo>-anything#1` and
    `<other>/<repo>#1`, and `<owner>/<repo>` exempted nothing.
    """
    forms: set[str] = set()
    for entry in allowed:
        forms.add(entry)
        if "/" in entry:
            forms.add(entry.split("/", 1)[1])
    exempt = ""
    if forms:
        exempt = "(?!(?:%s)#)" % "|".join(re.escape(f) for f in sorted(forms))
    return (
        r"(?<![\w/-])"  # not mid-word, not the tail of a path
        + exempt
        + r"(?:[a-z0-9][a-z0-9._-]*/)?"  # optional owner/ prefix
        r"[a-z][a-z0-9_]*(?:-[a-z0-9]+)*[a-z0-9]#\d+\b"
    )


# Lines that are ABOUT the guard rather than a leak. Without this the file
# documenting the patterns trips the patterns.
ALLOW_MARKERS = (
    "check_private_leaks",
    "leak-guard-allow",
    "PATTERNS:",
)


# The rules an example address can be listed for: shapes a made-up value shares
# with a real one. No list opens any other rule.
ADDRESS_RULES = ("tailscale-ip", "rfc1918-ip", "mac-address")


def parse_example_addresses(raw: str) -> list[str]:
    """The made-up addresses a repo lists, one a line, each named in full.

    `#` starts a comment. An entry with a mask allows that text and
    no address inside it. Anything that is not one private address, a range
    or a pattern above all, is refused with its line number and never echoed:
    a list that could hold a range would let a real network through.
    """
    shapes = [re.compile(shape, re.I) for name, shape, _ in PATTERNS if name in ADDRESS_RULES]
    entries: list[str] = []
    for number, line in enumerate(raw.splitlines(), 1):
        entry = line.split("#", 1)[0].strip().lower()
        if not entry:
            continue
        address, slash, mask = entry.partition("/")
        known = any(shape.fullmatch(address) for shape in shapes)
        if known and ":" not in address:
            try:
                ipaddress.ip_interface(entry)
            except ValueError:
                known = False
            known = known and (not slash or mask.isdecimal())
        elif slash:
            known = False
        if not known:
            raise ValueError(f"line {number}")
        if entry not in entries:
            entries.append(entry)
    return entries


def without_examples(pattern: str, examples: list[str]) -> str:
    """`pattern`, except where it would match one of `examples` as a whole.

    The exemption sits inside the pattern, so a second address on the same line
    is still found. A longer number, one more byte or a mask the entry does not
    have makes it another address.
    """
    if not examples:
        return pattern
    listed = "|".join(
        re.escape(entry) + (r"(?!:[0-9a-f]{2}\b)" if ":" in entry else r"(?!\.\d|/\d)")
        for entry in examples
    )
    return rf"(?!(?:{listed})(?!\w)){pattern}"


def build_patterns(
    allow_repo_refs: list[str] | None = None,
    examples: list[str] | None = None,
) -> list[tuple[str, re.Pattern[str], str]]:
    """Compile the generic-shape rules for one run."""
    rules = [
        (
            name,
            re.compile(
                without_examples(pattern, examples or []) if name in ADDRESS_RULES else pattern,
                re.I,
            ),
            why,
        )
        for name, pattern, why in PATTERNS
    ]
    rules.append(
        (
            "private-issue-ref",
            re.compile(repo_ref_pattern(allow_repo_refs or []), re.I),
            REPO_REF_WHY,
        )
    )
    rules.append(
        (
            "private-repo-url",
            re.compile(repo_url_pattern(allow_repo_refs or []), re.I),
            REPO_URL_WHY,
        )
    )
    return rules + PERSONAL_RULES


DENY = "deny-list"  # rule name for layer-2 hits
HOUSEHOLD = "personal-deny-list"  # the same, for a mail or street value
HOUSEHOLD_TERM = re.compile(r"@|^\d+\s+\S")


def parse_deny_list(raw: str) -> list[str]:
    """One term per line; blanks and #-comments dropped; case-insensitive dedup.

    Line-based, NOT whitespace-split: a full name is one term, and splitting it
    would silently turn "Ada Lovelace" into two unrelated single-word rules.
    """
    seen: set[str] = set()
    terms: list[str] = []
    for line in raw.splitlines():
        term = line.strip()
        if not term or term.startswith("#"):
            continue
        if term.lower() in seen:
            continue
        seen.add(term.lower())
        terms.append(term)
    return terms


def deny_rule(term: str) -> re.Pattern[str]:
    """A denied term, anchored on word-ish boundaries.

    Plain substring matching is unusable for people: a four-letter first name
    is a substring of ordinary English words (`ada` sits inside `canada`), and
    a guard that fires on prose gets bypassed within a day. The boundary is
    applied only where the term's own edge is alphanumeric, so a path prefix or
    a domain suffix still matches mid-path and mid-hostname.
    """
    lead = r"(?<![0-9A-Za-z_])" if (term[0].isalnum() or term[0] == "_") else ""
    trail = r"(?![0-9A-Za-z_])" if (term[-1].isalnum() or term[-1] == "_") else ""
    return re.compile(lead + re.escape(term) + trail, re.I)


TOKEN_RE = re.compile(r"[0-9a-z_]+")


class DenyRule(tuple):
    """A (name, pattern, why) 3-tuple carrying the literal deny-list term."""

    term: str

    def __new__(
        cls, name: str, pattern: re.Pattern[str], why: str, term: str
    ) -> DenyRule:
        self = super().__new__(cls, (name, pattern, why))
        self.term = term
        return self


def deny_rules(terms: list[str]) -> list[tuple[str, re.Pattern[str], str]]:
    """Compile deny-list terms, telling household values from the rest."""
    return [
        DenyRule(HOUSEHOLD, deny_rule(t), "a household mail or street value", t)
        if HOUSEHOLD_TERM.search(t)
        else DenyRule(DENY, deny_rule(t), "an explicitly denied term", t)
        for t in terms
    ]


class _DenyBatch:
    """Token-indexed batch of contiguous DenyRule entries."""

    __slots__ = ("all_rules", "by_token", "fallback")

    def __init__(
        self,
        all_rules: tuple[DenyRule, ...],
        by_token: dict[str, tuple[tuple[int, DenyRule], ...]],
        fallback: tuple[tuple[int, DenyRule], ...],
    ) -> None:
        self.all_rules = all_rules
        self.by_token = by_token
        self.fallback = fallback

    def candidates(self, tokens: set[str]) -> Iterable[DenyRule]:
        matched = tokens & self.by_token.keys()
        if not matched:
            return () if not self.fallback else (rule for _, rule in self.fallback)
        if not self.fallback and len(matched) == 1:
            (tok,) = matched
            return (rule for _, rule in self.by_token[tok])
        picked = list(self.fallback)
        for tok in matched:
            picked.extend(self.by_token[tok])
        if len(picked) > 1:
            picked.sort(key=itemgetter(0))
        return (rule for _, rule in picked)


class CompiledRules:
    """Pre-indexed rule sequence preserving exact original rule order."""

    __slots__ = ("steps", "has_indexed")

    def __init__(self, steps: tuple[_DenyBatch | tuple[tuple, ...], ...]) -> None:
        self.steps = steps
        self.has_indexed = any(
            isinstance(step, _DenyBatch) and bool(step.by_token) for step in steps
        )


def _build_deny_batch(batch: list[DenyRule]) -> _DenyBatch:
    """Index a contiguous run of DenyRule entries by rarest, longest ASCII token."""
    indexable: list[tuple[int, DenyRule, set[str]]] = []
    fallback: list[tuple[int, DenyRule]] = []
    freq: dict[str, int] = {}
    for idx, rule in enumerate(batch):
        tokens = set(TOKEN_RE.findall(rule.term.lower())) if rule.term.isascii() else set()
        if not tokens:
            fallback.append((idx, rule))
            continue
        indexable.append((idx, rule, tokens))
        for tok in tokens:
            freq[tok] = freq.get(tok, 0) + 1
    buckets: dict[str, list[tuple[int, DenyRule]]] = {}
    for idx, rule, tokens in indexable:
        best = min(tokens, key=lambda tok: (freq[tok], -len(tok), tok))
        buckets.setdefault(best, []).append((idx, rule))
    by_token = {tok: tuple(entries) for tok, entries in buckets.items()}
    return _DenyBatch(tuple(batch), by_token, tuple(fallback))


def compile_rules(rules) -> CompiledRules:
    """Group contiguous deny-list rules into token-indexed batches in order."""
    if isinstance(rules, CompiledRules):
        return rules
    steps: list[_DenyBatch | tuple[tuple, ...]] = []
    plain: list[tuple] = []
    deny: list[DenyRule] = []
    for rule in rules:
        if isinstance(rule, DenyRule):
            if plain:
                steps.append(tuple(plain))
                plain.clear()
            deny.append(rule)
        else:
            if deny:
                steps.append(_build_deny_batch(deny))
                deny.clear()
            plain.append(rule)
    if plain:
        steps.append(tuple(plain))
    if deny:
        steps.append(_build_deny_batch(deny))
    return CompiledRules(tuple(steps))


def exempt(rule: str, payload: str) -> bool:
    """Whether a line's marker waives a rule. Household values have no waiver."""
    if rule == HOUSEHOLD:
        return False
    if rule == PERSONAL:
        return PERSONAL_ALLOW_MARKER in payload
    return any(m in payload for m in ALLOW_MARKERS)


def load_ssm_deny_list(param: str) -> list[tuple[str, re.Pattern[str], str]]:
    """Specific names that have no generic shape (products, people, projects).

    Fetched at runtime, never written to a public repo. Both failure modes here
    are FATAL rather than a warning: silently degrading to "generic shapes only"
    would mean the guard quietly stops covering the exact terms someone
    deliberately added to it, which is indistinguishable from a green run.
    """
    try:
        out = subprocess.run(
            [
                "aws",
                "ssm",
                "get-parameter",
                "--name",
                param,
                "--with-decryption",
                "--query",
                "Parameter.Value",
                "--output",
                "text",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, UnicodeDecodeError) as exc:
        # No `aws` on PATH, or output that is not valid text. Without this the
        # interpreter dies with a traceback and exit 1 - which the exit-code
        # contract reads as "a leak was found", and which warn mode would
        # then soften to green. Not errors="replace": a mangled term would
        # silently stop matching, which is the degradation this refuses.
        print(
            f"FATAL: cannot read deny-list {param} via the AWS CLI: {exc}",
            file=sys.stderr,
        )
        raise SystemExit(2) from exc
    if out.returncode != 0:
        print(
            f"FATAL: could not read deny-list from SSM {param}: "
            f"{out.stderr.strip()[:200]}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    terms = parse_deny_list(out.stdout)
    if not terms:
        # An empty parameter is not "no terms to check", it is a deny-list layer
        # that was asked for and did not arrive - a typo'd path, a wiped value,
        # a wrong region. Refuse rather than run half a guard.
        print(
            f"FATAL: deny-list SSM parameter {param} resolved to an empty "
            "value; refusing to run with the deny-list layer inert",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return deny_rules(terms)


# File headers carry paths, a `-` line is a scrub and is never blocked, and so
# is the OLD name of a renamed file.
NOT_ADDED = ("+++", "-", "@@", "rename from ", "copy from ")
HUNK = re.compile(r"@@ -\S+ \+(\d+)")


def diff_payloads(text: str, rules, label: str) -> Iterator[tuple[str, str]]:
    """Each part of a diff that adds something, with its place.

    A place is the file and the line in its new version. A file whose own name
    is a hit is named by its position in the diff instead."""
    where, new_line, files = label, 0, 0
    # In diff mode the only line boundary is the \n git prefixes each line at.
    # str.splitlines() ALSO splits at \v, \f, \x1c-\x1e, \x85, \u2028 and
    # \u2029 - bytes a `--text` diff of a deleted binary file carries in
    # bulk. Each split cuts a `-`-prefixed line into a continuation without
    # its prefix, the continuation is scanned as added content, and raw
    # binary bytes produce matches wholesale: 1,114 false positives on one
    # real PR that pruned unused images (2026-12-13).
    for lineno, line in enumerate(text.split("\n"), 1):
        hunk = HUNK.match(line)
        if hunk:
            # A hunk header carries line numbers and pre-image context, never added content.
            new_line = int(hunk.group(1))
        elif line.startswith("diff --git "):
            # Carries the old AND new path. Renaming a file whose name
            # leaked must not be blocked by its old name, so only the
            # new (b/) side is scanned.
            path = line.rsplit(" b/", 1)[-1]
            new_line, files = 0, files + 1
            hidden = scan(path, rules, label="")
            where = f"{label} " + (f"<changed file #{files}, name redacted>" if hidden else path)
            yield where, path
        elif new_line and line.startswith("+"):
            yield f"{where}:{new_line}", line[1:]
            new_line += 1
        elif line.startswith(" "):
            # Unchanged context: `git diff -U0` has none, but a saved
            # `gh pr diff` (--diff-file) carries three lines around every
            # hunk. They repeat what the base already holds, so scanning
            # them blocked any PR that edited next to an existing line.
            new_line += 1 if new_line else 0
        elif not line.startswith(NOT_ADDED):
            yield f"{label}:{lineno}", line.removeprefix("+")


def _scan_line(payload: str, compiled: CompiledRules) -> dict[str, str]:
    """Return {rule_name: why} for every rule `payload` hits, in rule order."""
    tokens = (
        set(TOKEN_RE.findall(payload.lower()))
        if (compiled.has_indexed and payload.isascii())
        else None
    )
    found: dict[str, str] = {}
    for step in compiled.steps:
        if isinstance(step, _DenyBatch):
            candidates = step.candidates(tokens) if tokens is not None else step.all_rules
        else:
            candidates = step
        for name, rx, why in candidates:
            if rx.search(payload) and not exempt(name, payload):
                found[name] = why
    return found


def scan(text: str, rules, *, label: str, diff_mode: bool = False) -> list[str]:
    """Scan text for private identifiers: one finding for each rule a line hits.

    `diff_mode` is NOT cosmetic. In a diff, a line starting with `-` is a
    REMOVAL - i.e. someone scrubbing a leak - and blocking that would make the
    guard forbid its own remedy. In plain text (an issue or PR body) a leading
    `-` is a markdown bullet and must be scanned like any other line. The two
    cannot be told apart by looking, so the caller says which it has. Text mode
    keeps splitlines(): there a split point is a line boundary to a reader too,
    and no line can lose a diff prefix.

    A finding is a place and a rule. The match is NEVER echoed: this prints to a
    PUBLIC Actions log, which outlives the edit that takes the match out of the
    text. The author is looking at their own diff or text.
    """
    compiled = compile_rules(rules)
    if diff_mode:
        parts = diff_payloads(text, compiled, label)
    else:
        parts = ((f"{label}:{n}", line) for n, line in enumerate(text.splitlines(), 1))
    hits: list[str] = []
    for where, payload in parts:
        found = _scan_line(payload, compiled)
        hits += [f"  {where}  [{name}] - {why}" for name, why in found.items()]
    return hits


def git_diff(args: list[str]) -> str:
    """Run `git diff` and treat any failure as fatal.

    The failure this exists for: `subprocess.run(...).stdout` on a bad range
    returns an empty string, the scan finds nothing in it, and the guard prints
    "clean" and exits 0. A guard that cannot read the diff must go red, not
    green. errors="replace" so a file with non-UTF-8 bytes produces a scannable
    diff instead of a decode traceback.
    """
    # bytes, then decode by hand: text=True also TRANSLATES newlines, turning
    # a lone \r inside deleted binary content into a line break git never
    # emitted, and the continuation line after it has no `-` prefix.
    out = subprocess.run(
        ["git", "diff", "-U0", "--text", "--no-textconv", "--no-ext-diff", *args],
        capture_output=True,
        check=False,
    )
    if out.returncode != 0:
        print(
            f"FATAL: `git diff -U0 {' '.join(args)}` failed "
            f"(exit {out.returncode}): {out.stderr.decode('utf-8', 'replace').strip()[:300]}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return out.stdout.decode("utf-8", errors="replace")


BINARY_SNIFF = 8192


def git_read(args: list[str]) -> str:
    """Run a read-only git command; any failure is fatal, as for git_diff."""
    # bytes, then decode by hand: no newline translation, for the same
    # reason as git_diff - the `show` patch from here goes to
    # scan(diff_mode=True).
    out = subprocess.run(["git", *args], capture_output=True)
    if out.returncode != 0:
        print(
            f"FATAL: `git {' '.join(args)}` failed: "
            f"{out.stderr.decode('utf-8', 'replace').strip()}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return out.stdout.decode("utf-8", errors="replace")


def commit_list(spec: str) -> list[str]:
    """The commits of a range, merges included; one side only for BASE...HEAD."""
    side = ["--right-only"] if "..." in spec else []
    return git_read(["rev-list", *side, spec]).split()


def scan_commits(shas: list[str], rules) -> list[str]:
    """Scan each commit's patch and message. The net diff of a range cannot
    see a value added in one commit and removed in the next, which still
    reaches the remote in history. A message line is scanned as plain text:
    a leading `-` there is a bullet, not a removal. --remerge-diff shows what
    a merge itself changed, which plain `show` omits. --text and --no-textconv
    keep gitattributes from turning content into "Binary files differ", so
    no file is skipped."""
    compiled = compile_rules(rules)
    hits: list[str] = []
    for sha in shas:
        label = sha[:12]
        patch = git_read(
            ["show", "-U0", "--format=", "--no-color", "--no-ext-diff", "--text",
             "--no-textconv", "--remerge-diff", sha]
        )
        hits += scan(patch, compiled, label=f"{label} patch", diff_mode=True)
        message = git_read(["log", "-1", "--format=%B", sha])
        hits += scan(message, compiled, label=f"{label} message")
    return hits


def pre_push_commits(refs: str) -> list[str]:
    """The commits a push adds, from git's pre-push stdin.

    A new branch counts from its merge base with origin/HEAD, or all its
    history when there is none. A remote commit this clone lacks exits 2.
    A commit an origin ref already holds is not scanned: a merge of main into
    a branch brings main's commits into the range, but the push adds none of
    them to the remote, and a value in one of them is not this push's to
    refuse. Only origin's refs count, so a commit another remote holds is
    still scanned before it reaches this one.
    """
    shas: list[str] = []
    for line in refs.splitlines():
        fields = line.split()
        if len(fields) != 4:
            print(f"FATAL: unreadable pre-push line: {line!r}", file=sys.stderr)
            raise SystemExit(2)
        _, local, _, remote = fields
        if not local.strip("0"):
            continue  # a branch delete adds nothing
        base = remote
        if not remote.strip("0"):
            merge_base = subprocess.run(
                ["git", "merge-base", "origin/HEAD", local],
                capture_output=True,
                text=True,
            )
            base = merge_base.stdout.strip() if merge_base.returncode == 0 else ""
        spec = f"{base}..{local}" if base else local
        found = commit_list(spec)
        if not found:
            print(
                f"FATAL: the ref update to {local} has no commit to scan, so "
                "the scan saw nothing; fetch, or push through a pull request",
                file=sys.stderr,
            )
            raise SystemExit(2)
        shas += git_read(["rev-list", spec, "--not", "--remotes=origin"]).split()
    return shas


def tree_files() -> list[str]:
    """Every tracked path, via `git ls-files -z`; any failure is fatal.

    An empty list is fatal too: outside a checkout, or on a checkout that
    fetched nothing, "no files" would otherwise print clean.
    """
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z"], capture_output=True, check=False
        )
    except OSError as exc:
        print(f"FATAL: cannot run `git ls-files`: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    if out.returncode != 0:
        print(
            f"FATAL: `git ls-files` failed (exit {out.returncode}): "
            f"{out.stderr.decode('utf-8', 'replace').strip()[:300]}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    paths = [p.decode("utf-8", "replace") for p in out.stdout.split(b"\0") if p]
    if not paths:
        print(
            "FATAL: `git ls-files` listed no files - the sweep would scan "
            "nothing, so it cannot report clean.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return paths


def scan_tree(paths: list[str], rules) -> tuple[list[str], int, int]:
    """Scan each tracked file and each path. Returns (hits, lines, binaries).

    A tracked path that cannot be read is fatal rather than skipped: a sweep
    that quietly passes over a file it could not open has not swept it. A
    symlink is scanned as its target string (what git stores), and a
    submodule (a directory entry) is someone else's tree.
    """
    compiled = compile_rules(rules)
    hits: list[str] = []
    lines = 0
    binaries = 0
    for index, path in enumerate(paths, 1):
        # A path that is itself a hit cannot be the label for its own
        # finding - that would print the name the redaction hides. It is
        # named by its position in `git ls-files` order instead.
        label = path
        if scan(path, compiled, label=path):
            label = f"<tracked file #{index} in git ls-files order, name redacted>"
            hits += scan(path, compiled, label=f"{label} (path)")
        try:
            if os.path.islink(path):
                data = os.readlink(path).encode("utf-8", "replace")
            elif os.path.isdir(path):
                continue
            else:
                with open(path, "rb") as fh:
                    data = fh.read()
        except OSError as exc:
            print(f"FATAL: could not read tracked file {label}: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc
        if b"\0" in data[:BINARY_SNIFF]:
            binaries += 1
            continue
        text = data.decode("utf-8", "replace")
        lines += len(text.splitlines())
        hits += scan(text, compiled, label=label)
    return hits, lines, binaries


def report(hits: list[str], coverage: str, personal_only: bool) -> int:
    """Print the findings and the advice for them. Always exits 1."""
    print(
        f"BLOCKED: private infrastructure identifiers found ({coverage})\n",
        file=sys.stderr,
    )
    for h in hits:
        print(h, file=sys.stderr)
    print(
        "\nA [personal-data] or [personal-deny-list] hit is a real person's mail\n"
        "or street address. Use example.com and an invented value instead. Only\n"
        f"a [personal-data] line may carry the marker '{PERSONAL_ALLOW_MARKER}'.",
        file=sys.stderr,
    )
    if personal_only:
        return 1
    print(
        "\nThis repo is PUBLIC. Hostnames, node names, private-range IPs, real\n"
        "device identifiers, local user paths and cross-repo issue refs identify\n"
        "infrastructure and people even when they contain no secret. Describe the\n"
        "shape instead: 'an arm64 node', 'the infrastructure repo', 'a tailnet\n"
        "host'. See templates/public-repo/AGENTS.md for the full rule.\n"
        "\nNo match is shown here, because this log is public. Open the line above\n"
        "in your own diff or text. A [deny-list] hit is a term with no generic\n"
        "shape: a person, a product, a host codename.\n"
        "\nIf a hit is genuinely fine, add the marker 'leak-guard-allow' to that\n"
        "line - deliberately noisy, so the exemption is visible in review.",
        file=sys.stderr,
    )
    return 1


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for the leak scanner."""
    ap = argparse.ArgumentParser()
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--staged", action="store_true", help="scan the staged diff")
    src.add_argument(
        "--diff",
        help="scan `git diff <RANGE>` (use BASE...HEAD) and each commit of a "
        "range, patch and message",
    )
    src.add_argument("--text-file", help="scan a file (an issue/PR body)")
    src.add_argument("--diff-file", help="scan a saved diff, such as `gh pr diff`")
    src.add_argument(
        "--pre-push",
        action="store_true",
        help="scan what a push adds, from git's pre-push stdin",
    )
    src.add_argument(
        "--tree",
        action="store_true",
        help="scan every tracked file and path (scheduled sweep)",
    )
    ap.add_argument("--deny-list-ssm", help="SSM param holding extra terms")
    ap.add_argument(
        "--allow-repo-ref",
        action="append",
        default=[],
        metavar="[OWNER/]NAME",
        help="repo whose issue refs are fine (repeatable): `<owner>/<name>` "
        "exempts `<owner>/<name>#123` and `<name>#123`, a bare `<name>` only "
        "`<name>#123`; callers pass at least their own repo. In Actions, "
        "GITHUB_REPOSITORY is added as `<owner>/<name>`",
    )
    ap.add_argument(
        "--example-addresses",
        metavar="FILE",
        help="made-up private addresses this repo uses in tests and examples, "
        "one a line, each named in full; a range or a pattern is refused",
    )
    ap.add_argument(
        "--require-changes",
        action="store_true",
        help="with --diff/--staged/--pre-push: exit 2 if nothing is there, so a "
        "scan that saw nothing cannot report clean",
    )
    ap.add_argument(
        "--personal-data",
        action="store_true",
        help="check personal mail and street addresses only, for a private repo",
    )
    return ap.parse_args(argv)


def _load_rules(
    args: argparse.Namespace,
) -> tuple[list[tuple[str, re.Pattern[str], str]], str] | None:
    """Assemble active scan rules and the coverage summary string.

    Returns None (after printing a fatal error to stderr) when --personal-data
    is combined with a deny-list containing no household terms, or when the
    list of example addresses cannot be read.
    """
    examples: list[str] = []
    if args.example_addresses:
        try:
            with open(args.example_addresses, encoding="utf-8") as fh:
                examples = parse_example_addresses(fh.read())
        except (OSError, ValueError) as exc:
            reason = exc.strerror if isinstance(exc, OSError) else str(exc)
            print(
                f"FATAL: the list of example addresses is not usable ({reason}); "
                "each line has to hold one private address, named in full",
                file=sys.stderr,
            )
            return None
    rules = (
        list(PERSONAL_RULES)
        if args.personal_data
        else build_patterns(args.allow_repo_ref + actions_repository(), examples)
    )
    n_shapes = len(rules)
    n_deny = 0
    n_household = 0
    if args.deny_list_ssm:
        deny = load_ssm_deny_list(args.deny_list_ssm)
        n_household = sum(rule[0] == HOUSEHOLD for rule in deny)
        if args.personal_data:
            deny = [rule for rule in deny if rule[0] == HOUSEHOLD]
            if not deny:
                print(
                    f"FATAL: deny-list {args.deny_list_ssm} holds no household "
                    "term; refusing to run with that layer inert",
                    file=sys.stderr,
                )
                return None
        n_deny = len(deny)
        # Household rules first: a line a shape would also hit reports the
        # rule no marker can waive.
        rules = sorted(rules + deny, key=lambda rule: rule[0] != HOUSEHOLD)
    # Say what is loaded on EVERY run, pass or fail. grug's guard printed
    # "clean" for months while its people-matching half was never switched
    # on, and nothing in the output said so.
    coverage = (
        f"{n_shapes} shape patterns, {n_deny} deny-list terms, "
        f"{n_household} household terms"
        if args.deny_list_ssm
        else f"{n_shapes} shape patterns, deny-list not configured "
        "(names and products are not being checked)"
    )
    if examples:
        coverage += f", {len(examples)} example addresses allowed"
    return rules, coverage


def _run_tree_mode(rules, coverage: str) -> int:
    """Scan all git-tracked files and paths and report the result."""
    paths = tree_files()
    hits, n_lines, n_bin = scan_tree(paths, rules)
    scanned = (
        f"{len(paths)} tracked files, {n_lines} lines scanned, "
        f"{n_bin} binary files skipped"
    )
    if not hits:
        print(f"leak guard: clean ({coverage}, {scanned})")
        return 0
    print(
        f"BLOCKED: {len(hits)} private infrastructure identifier(s) in the "
        f"tree ({coverage}, {scanned}). Matches are not shown; open each "
        "path:line below in the repo.\n",
        file=sys.stderr,
    )
    for h in hits:
        print(h, file=sys.stderr)
    return 1


def _run_pre_push_mode(args: argparse.Namespace, rules, coverage: str) -> int:
    """Scan commits introduced by a git pre-push hook stdin payload."""
    shas = pre_push_commits(sys.stdin.read())
    if args.require_changes and not shas:
        print(
            "FATAL: --require-changes was set but the push adds nothing",
            file=sys.stderr,
        )
        return 2
    hits = scan_commits(shas, rules)
    if not hits:
        print(f"leak guard: clean ({coverage}, {len(shas)} commits scanned)")
        return 0
    return report(hits, coverage, args.personal_data)


def _load_input_text(args: argparse.Namespace) -> tuple[str, str] | None:
    """Load the text and label for --staged, --diff, --text-file, or --diff-file."""
    if args.staged:
        return git_diff(["--cached"]), "staged"
    if args.diff:
        return git_diff([args.diff]), args.diff
    label = args.text_file or args.diff_file
    try:
        # newline="" keeps a saved diff's \r bytes raw: a text read would
        # translate them into line breaks git never emitted, and diff
        # mode would scan the prefix-less continuations.
        with open(label, encoding="utf-8", errors="replace", newline="") as fh:
            return fh.read(), label
    except OSError as exc:
        print(f"FATAL: could not read {label}: {exc}", file=sys.stderr)
        return None


def _run_text_or_diff_mode(args: argparse.Namespace, rules, coverage: str) -> int:
    """Scan a staged diff, git diff range, saved diff, or plain text file."""
    loaded = _load_input_text(args)
    if loaded is None:
        return 2
    text, label = loaded
    if args.require_changes and not text.strip():
        print(
            "FATAL: --require-changes was set but the diff is empty - the "
            "scan saw nothing, so it cannot report clean. Check the base/head "
            "refs are fetched (a shallow clone is the usual cause).",
            file=sys.stderr,
        )
        return 2

    hits = scan(text, rules, label=label, diff_mode=not args.text_file)
    # A range also gets each commit: a value added and then removed is not in
    # the net diff above, and it still reaches the remote in history.
    if args.diff and ".." in args.diff:
        hits += scan_commits(commit_list(args.diff), rules)
    if not hits:
        print(f"leak guard: clean ({coverage}, {len(text.splitlines())} lines scanned)")
        return 0

    return report(hits, coverage, args.personal_data)


def main() -> int:
    args = _parse_args()
    loaded = _load_rules(args)
    if loaded is None:
        return 2
    rules, coverage = loaded
    if args.tree:
        return _run_tree_mode(rules, coverage)
    if args.pre_push:
        return _run_pre_push_mode(args, rules, coverage)
    return _run_text_or_diff_mode(args, rules, coverage)


if __name__ == "__main__":
    raise SystemExit(main())
