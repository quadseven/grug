"""Pure text rules for live checks and CI observations in ticket criteria."""

from __future__ import annotations

import re

LIVE_RE = re.compile(r"^\s*live\s*:", re.IGNORECASE)
TEST_CRITERION_RE = re.compile(
    r"\btest(?:s|ed|ing)?\b|\btest_\w+|\bassert(?:s|ion|ions)?\b|\bcoverage\b"
    r"|\bpytest\b|\bflak(?:y|e|es|iness)\b|\bCI\b|\b(?:full|test) suite\b",
    re.IGNORECASE,
)
DOC_CRITERION_RE = re.compile(
    r"\b(?:readme|docs?|document(?:s|ed|ation|ing)?|changelog|adr"
    r"|runbooks?|guide|guidance|playbooks?|docstrings?"
    r"|written\s+decision|decision\s+records?|records?\s+the\s+decision)\b",
    re.IGNORECASE,
)
# A criterion about the state of a running system: a host, a network, a
# deploy. Only a change to what manages that state (config, IaC, the code
# the deploy runs) or an operator action can make it true (#1364).
LIVE_STATE_RE = re.compile(
    r"^\s*live\s*:"
    r"|\bon (?:the |each |both |every |all )?(?:hosts?|servers?|nodes?|devices?|handsets?"
    r"|phones?|routers?|cluster|machines?)\b"
    # "on build-host-2", "on <host>": a named machine.
    r"|\bon `?<?[a-z0-9]+-[a-z0-9-]+>?`?(?=[\s,.;:)]|$)|\bon <host>"
    r"|\bports?\b|\bvlans?\b|\bacls?\b|\bfirewall\b|\breachab(?:le|ility)\b"
    r"|\bunreachable\b|\bin production\b|\buptime\b|\bkubectl\b|\bcurl\b|\bssh\b"
    # A measurement needs a run; a diff that only adds the tool has not run it.
    r"|\bmeasured\b|\bmeasurements?\b|\brun-rate\b",
    re.IGNORECASE,
)
# A CI run that exists only once the PR has merged (#1509): "after the
# merge", "post-merge", "once merged", or the next run on the default branch.
_POST_MERGE_RE = re.compile(
    r"\bafter (?:the |this |it )?merg(?:e|es|ed|ing)\b|\bpost-?merge\b"
    r"|\bonce (?:this |it )?(?:is )?merged\b"
    r"|\b(?:next|first)\b[^.;\n]{0,60}?(?:\bdefault[- ]branch\b|\bon (?:main|master)\b)",
    re.IGNORECASE,
)
_CI_RUN_RE = re.compile(
    r"\b(?:runs?|jobs?|workflows?|builds?|pipelines?|CI)\b", re.IGNORECASE,
)
_CI_RESULT_RE = re.compile(
    r"\b(?:succe(?:ss|eds?|ssful(?:ly)?)|pass(?:es|ed)?|green|conclu(?:des?|sion))\b",
    re.IGNORECASE,
)


def is_live_criterion(text: str) -> bool:
    """A `Live:` criterion: met by a deploy, so only when something runs."""
    return bool(LIVE_RE.match(text)) and not TEST_CRITERION_RE.search(text)


def is_future_post_merge_observation(text: str) -> bool:
    """A criterion that observes a CI run which happens only after the
    merge ("the next default-branch `unittest-linux` run after the merge
    concludes success"). No pre-merge diff can meet it, and no pre-merge
    body can prove it: it stays open for the closure verifier (#1509).
    Never a check of host, network or deploy state."""
    rest = LIVE_RE.sub("", text, count=1)
    return bool(
        _POST_MERGE_RE.search(rest)
        and _CI_RUN_RE.search(rest)
        and _CI_RESULT_RE.search(rest)
        and not LIVE_STATE_RE.search(rest)
    )


def is_live_state_criterion(text: str) -> bool:
    """A criterion only a change to running state can meet (see
    `LIVE_STATE_RE`), and not one a test or doc hunk can meet."""
    return bool(LIVE_STATE_RE.search(text)) and not (
        TEST_CRITERION_RE.search(text) or DOC_CRITERION_RE.search(text)
    )


_AFTER_DEPLOY_RE = re.compile(
    r"\b(?:after|post)[- ]deploy(?:ment)?\b|\bon (?:the )?deployed\b",
    re.IGNORECASE,
)


def is_deferred_observation(text: str) -> bool:
    """Recognise live or future checks quoted with Proof on a partial PR (#2145)."""
    if is_future_post_merge_observation(text):
        return True
    if TEST_CRITERION_RE.search(text) or DOC_CRITERION_RE.search(text):
        return False
    return bool(LIVE_RE.match(text) or _AFTER_DEPLOY_RE.search(text) or is_live_state_criterion(text))
