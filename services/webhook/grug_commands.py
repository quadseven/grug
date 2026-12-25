"""Interactive `/grug <verb>` PR-comment command parser (#528, epic #522).

Pure: turn an issue-comment body into a (verb, arg) command or None. The
dispatcher gates (allowlist, the verb's persona toggle, collaborator) and
executes; this just recognizes the command, so the recognition has a
unit-test seam.

Supported verbs (all default-safe - none mutate code, except `learnings
delete` which forgets a taught preference and `fix`, `docstrings` and
`tests` which commit to the PR branch). The second column is the per-repo persona toggle the verb
needs (`VERB_PERSONA`, grug#1624); with that persona off the command is
refused with a reply naming it, and the other personas' toggles do not
matter:
  /grug recheck        tpm            re-run Chief's DoR check (NOT Elder - use improve);
                                      the PR author, a write collaborator or an allowed App bot (#1722)
  /grug improve        code_reviewer  Elder re-reviews and re-posts its findings
  /grug ask <question> code_reviewer  scoped Q&A over the PR diff, answered as a reply
  /grug test-gaps      code_reviewer  the pr-test lens on demand
  /grug resume         code_reviewer  lift Elder's auto-pause and review since the last look
  /grug review         code_reviewer  one Elder review now; an auto-pause stays (grug#1188)
  /grug learnings list code_reviewer  list the repo's remembered markings (usage counts)
  /grug learnings delete <digest>  code_reviewer  forget one remembered marking by digest
  /grug accept-removal <path> <sha>  code_reviewer  accept one deleted guard path on head <sha> (#1405)
  /grug walkthrough    walkthrough    opt in to Teller walkthrough on this PR
  /grug fix            code_reviewer  apply all unresolved committable suggestions as one bot commit
  /grug docstrings     code_reviewer  generate docs for changed public functions as one bot commit
  /grug tests          code_reviewer  generate unit tests for uncovered changed paths as one bot commit
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Anchored at line start (MULTILINE) so a command can appear on its own
# line in a longer comment; the verb is a known token, everything after is
# the arg (only `ask`, `learnings` and `accept-removal` consume it). Case-insensitive.
_CMD_RE = re.compile(
    r"^\s*/grug\s+(recheck|improve|ask|test-gaps|test_gaps|resume|review|learnings|accept-removal|accept_removal|walkthrough|fix|docstrings|tests)\b[ \t]*(.*)$",
    re.IGNORECASE | re.MULTILINE,
)

_CANON = {"test_gaps": "test-gaps", "accept_removal": "accept-removal"}
VERBS = frozenset({
    "recheck", "improve", "ask", "test-gaps", "resume", "review", "learnings",
    "accept-removal", "walkthrough", "fix", "docstrings", "tests",
})

# The persona toggle (`<persona>_enabled` in the repo config) each verb
# needs (grug#1624). Only `recheck` drives Chief. `accept-removal` clears an
# Elder finding and queues an Elder re-review, so it follows Elder, as the
# learnings verbs do (learnings steer Elder's prompt). `walkthrough` is
# Teller's own toggle. Every verb in VERBS has an entry; a test holds that.
VERB_PERSONA: dict[str, str] = {
    "recheck": "tpm",
    "improve": "code_reviewer",
    "ask": "code_reviewer",
    "test-gaps": "code_reviewer",
    "resume": "code_reviewer",
    "review": "code_reviewer",
    "learnings": "code_reviewer",
    "accept-removal": "code_reviewer",
    "walkthrough": "walkthrough",
    "fix": "code_reviewer",
    "docstrings": "code_reviewer",
    "tests": "code_reviewer",
}

# The verbs that start an ELDER re-run. They are the ones that must not
# overlap with a review already in flight, that must carry the
# `grug:reviewing` label while they run, and that must be KEPT (deferred to
# the GitHub budget's reset) instead of dropped when the installation's
# hourly budget is spent (grug#1270).
ELDER_RERUN_VERBS = frozenset({"improve", "resume", "review"})

# The verbs an allowed App bot may run on a pull request it did not author
# (grug#1445, grug#1722): the Elder re-runs, plus `recheck`, the one cheap
# Chief rerun that clears a stale plan verdict. A refusal of any of these is
# answered on the pull request. Every other verb keeps the author-or-write gate.
BOT_RERUN_VERBS = ELDER_RERUN_VERBS | {"recheck"}

# The re-run verbs that need a write role on the repo or an allowed App
# (#2268). `/grug review` is for people and Apps that work on the repo: it
# runs a whole review each time.
WRITE_ROLE_VERBS = frozenset({"review"})


@dataclass(frozen=True)
class GrugCommand:
    verb: str          # canonical verb (one of VERBS)
    arg: str = ""      # trailing text (`ask`, `learnings`, `accept-removal`)


# #822: a free-form question extends `ask` rather than inventing a second
# vocabulary - "/grug why did you flag this?" is an ask with the question
# as its arg. Question shape: a trailing "?", or an opening question word.
# A bare token ("/grug frobnicate") is a typo'd verb, not a question, and
# stays None; so does declarative prose ("/grug reviewed it").
_QUESTION_RE = re.compile(r"^\s*/grug\s+(.+)$", re.IGNORECASE | re.MULTILINE)
_QUESTION_OPENERS = frozenset({
    "why", "what", "how", "is", "are", "does", "can", "could",
    "should", "would", "when", "where", "who", "which", "explain",
})


def _as_question(text: str) -> GrugCommand | None:
    text = text.strip()
    if not text:
        return None
    first = text.split(None, 1)[0].lower().strip("¿?¡!")
    if text.endswith("?") or first in _QUESTION_OPENERS:
        return GrugCommand(verb="ask", arg=text)
    return None


def parse_command(body: str) -> GrugCommand | None:
    """First `/grug <verb>` in the comment, or None. If several appear, the
    first wins (a comment is one intent). A `/grug <question>` that names
    no known verb parses as an `ask` (#822)."""
    m = _CMD_RE.search(body or "")
    if not m:
        q = _QUESTION_RE.search(body or "")
        return _as_question(q.group(1)) if q else None
    verb = m.group(1).lower()
    verb = _CANON.get(verb, verb)
    return GrugCommand(verb=verb, arg=m.group(2).strip())
