"""Take private names out of a text Grug is about to post in a public repo.

The rules are the general shapes of `shared_leak_guard`, the scanner that also
reads every pull request: a server name, a private address, a ticket of a repo
that is not public. They need no list and no network, so nothing has to be up.

The scanner reports a line and stops there. An answer has no author who could
mend it, so here the name itself is replaced and the rest is still said.
"""

from __future__ import annotations

import re
from collections.abc import Callable

import shared_leak_guard as guard

# How many other repos one text may ask GitHub about. A name past that is
# taken out like one that cannot be read.
MAX_REPOS = 10
WITHHELD = "[name withheld]"
TICKET = "[a ticket in another repo]"
LINK = "[a link into another repo]"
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
    return text
