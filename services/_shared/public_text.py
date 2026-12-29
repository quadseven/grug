"""Take private names out of a text Grug is about to post in a public repo.

The rules are the general shapes of `shared_leak_guard`, the scanner that also
reads every pull request: a server name, a private address, a ticket of a repo
that is not public. They need no list and no network, so nothing has to be up.

The scanner reports a line and stops there. An answer has no author who could
mend it, so here the name itself is replaced and the rest is still said.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from urllib.parse import quote

import http_pool
import httpx
import shared_leak_guard as guard

# How many other repos one text may ask GitHub about. A name past that is
# taken out like one that cannot be read.
MAX_REPOS = 10
WITHHELD = "[name withheld]"
TICKET = "[a ticket in another repo]"
REPO = "[another repo]"
LINK = "[a link into another repo]"
NO_SUGGESTION = "(A suggestion is left out here: it holds a name that is not public.)"
_SUGGESTION = re.compile(r"^(`{3,}|~{3,})suggestion\b.*?^\1[ \t]*$", re.MULTILINE | re.DOTALL)
# How long an answer about a repo's visibility is good for.
_KNOWN_SECONDS = 600
_known: dict[str, tuple[float, bool]] = {}
_WORDS = {"private-issue-ref": TICKET, "private-repo-url": LINK}
# A handle is broken, not taken out: `markdown_safety.neutralize_mentions`.
_NOT_HERE = {"stray-mention"}


def _repo_of(rule: str, found: str, owner: str) -> str:
    """The `owner/name` a matched ticket or link names."""
    if rule == "private-repo-url":
        return "/".join(re.split(r"github\.com/", found, maxsplit=1, flags=re.IGNORECASE)[1].split("/")[:2])
    name = found.split("#", 1)[0]
    return name if "/" in name else f"{owner}/{name}"


def mask(text: str, *, repo: str, private: Callable[[str], bool | None]) -> str:
    """`text` without private names, for a post in the public `repo`.

    `private` answers whether a repo is private, None when it cannot be read.
    Only a repo it calls public may be named."""
    owner = repo.split("/", 1)[0]
    known: dict[str, bool] = {repo.lower(): True}

    def public(name: str) -> bool:
        key = name.lower()
        if key not in known:
            known[key] = len(known) <= MAX_REPOS and private(name) is False
        return known[key]

    for rule, pattern, _why in guard.build_patterns():
        if rule in _NOT_HERE:
            continue
        if rule in _WORDS:
            text = pattern.sub(
                lambda m, rule=rule: m[0] if public(_repo_of(rule, m[0], owner)) else _WORDS[rule], text)
        else:
            text = pattern.sub(WITHHELD, text)
    # The scanner's rules want a number or a link behind a repo's name.
    return re.sub(
        rf"(?<![\w./@-]){re.escape(owner)}/[a-z0-9_.-]*[a-z0-9_](?![\w/#-])",
        lambda m: m[0] if public(m[0]) else REPO, text, flags=re.IGNORECASE)


def forget() -> None:
    """Drop what is known about repos."""
    _known.clear()


def _private(token: str, repo: str) -> bool | None:
    """Whether GitHub calls `repo` private; None when it cannot be read."""
    key, now = repo.lower(), time.monotonic()
    at, private = _known.get(key, (0.0, False))
    if at and now - at < _KNOWN_SECONDS:
        return private
    owner, _, name = repo.partition("/")
    try:
        resp = http_pool.github_get(
            f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(name, safe='')}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            timeout=10,
        )
        resp.raise_for_status()
        said = resp.json().get("private")
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(said, bool):
        return None
    _known[key] = (now, said)
    return said


def for_post(text: str, *, token: str, owner: str, repo: str, limit: int | None = None) -> str:
    """`text` as it may be posted in `owner/repo`, at most `limit` characters.

    A text without a hit comes back as it is and asks GitHub nothing."""
    here = f"{owner}/{repo}"
    if mask(text, repo=here, private=lambda _name: None) == text or _private(token, here) is True:
        return text

    def clean(part: str) -> str:
        return mask(part, repo=here, private=lambda name: _private(token, name))

    # A suggestion is written into the code with one click, so it goes whole.
    text = clean(_SUGGESTION.sub(lambda m: m[0] if clean(m[0]) == m[0] else NO_SUGGESTION, text))
    return text if limit is None else text[:limit]
