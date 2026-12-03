"""Similar-issue detection before a filer opens a new issue.

Three-tier scoring (ticket grug#1746):

1. Exact: same signature key is a duplicate, no model call.
2. Lexical: token-set Jaccard similarity on normalized title+body.
   Needs no service; reproducible in tests.
3. Gray band: embedding-based tiebreak, behind a flag, off by default.

Bounded scan: at most `max_issues` open issues are scored (fetched in up to
`max_pages` pages, then sliced). Texts longer than `_EMBED_MAX_CHARS` chars
are skipped for the gray band. A failed batch is skipped, never retried.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass

from github_rest import paginate_all

# Entry point: imported by wow-overseer's questtickets filer
# (questtickets.py Client.file(), called from bridge.py _file_quest_tickets).
# Integration into wow-overseer's questtickets.run() before client.file()
# is the remaining cross-repo step, tracked in grug#1746.

_MAX_ISSUES_DEFAULT = 500
_MAX_PAGES_DEFAULT = 10  # 10 pages x 100 = 1000 issues; cap before the in-memory cap
_MAX_HITS_DEFAULT = 50  # never return more than this many similar hits
_EMBED_MAX_CHARS = 4000  # texts longer than this skip the gray band
_LEXICAL_MIN_SCORE = 0.1  # floor for lexical tier hits
_SIMILARITY_MIN_SCORE = 0.0  # floor for gray-band tier hits

_NUM_RE = re.compile(r"\b\d+\b")
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{8,}\b")
_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?\b")
_NAME_RE = re.compile(r"@[A-Za-z0-9_-]+")


def normalize_text(text: str) -> str:
    """Normalize numbers, hashes, timestamps and names so they don't
    dominate token-set similarity. Returns lowercase, whitespace-collapsed text."""
    t = text
    # Timestamps and hashes must be replaced before numbers so they aren't
    # broken into <num> tokens first.
    t = _TS_RE.sub(" <ts> ", t)
    t = _HEX_RE.sub(" <hash> ", t)
    t = _NUM_RE.sub(" <num> ", t)
    t = _NAME_RE.sub(" <user> ", t)
    t = t.lower()
    t = re.sub(r"[^a-z0-9<>\s]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _tokens(text: str) -> frozenset[str]:
    return frozenset(normalize_text(text).split())


def lexical_similarity(a: str, b: str) -> float:
    """Token-set Jaccard similarity between two texts (0.0 to 1.0)."""
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    union = len(ta | tb)
    return inter / union if union else 0.0


@dataclass
class SimilarHit:
    number: int
    title: str
    url: str
    score: float
    tier: str  # "exact" | "lexical" | "gray"


def signature_key(issue: dict) -> str:
    """A stable key for exact-duplicate detection: normalized title hash."""
    title = issue.get("title") or ""
    body = issue.get("body") or ""
    combined = normalize_text(title + " " + body)
    return hashlib.sha256(combined.encode()).hexdigest()[:16]


def _cosine(a, b) -> float:
    """Cosine similarity of two equal-length vectors, in plain Python.

    grug's test and service environments do not install numpy, so the
    gray band must not need it.
    Unequal lengths are a bad embedding and raise ValueError, which the
    caller treats as no match.
    """
    a = [float(x) for x in a]
    b = [float(x) for x in b]
    if len(a) != len(b):
        raise ValueError("embedding lengths differ")
    dot = math.fsum(x * y for x, y in zip(a, b))
    norm = math.sqrt(math.fsum(x * x for x in a)) * math.sqrt(
        math.fsum(y * y for y in b)
    )
    return dot / (norm + 1e-9)


def _score_issue(
    issue: dict,
    cand_sig: str,
    candidate_text: str,
    enable_gray_band: bool,
    embedder,
    cand_vecs,
) -> SimilarHit | None:
    """Score one open issue against the candidate. Return a SimilarHit or None."""
    # Skip pull requests.
    if "pull_request" in issue:
        return None

    existing_title = issue.get("title") or ""
    existing_body = issue.get("body") or ""

    # Tier 1: exact signature match.
    if signature_key(issue) == cand_sig:
        return SimilarHit(
            number=int(issue["number"]),
            title=existing_title,
            url=issue.get("html_url", ""),
            score=1.0,
            tier="exact",
        )

    # Tier 2: lexical similarity on title + body.
    lex = lexical_similarity(candidate_text, existing_title + " " + existing_body)
    if lex >= _LEXICAL_MIN_SCORE:
        return SimilarHit(
            number=int(issue["number"]),
            title=existing_title,
            url=issue.get("html_url", ""),
            score=lex,
            tier="lexical",
        )

    # Tier 3: gray band (embedding tiebreak), only when enabled.
    if enable_gray_band and embedder is not None and cand_vecs is not None:
        try:
            existing_text = existing_title + " " + existing_body
            if len(existing_text) > _EMBED_MAX_CHARS:
                return None
            exist_vecs = embedder.encode([existing_text])
            if not exist_vecs:
                return None
            emb_cand = cand_vecs[0]
            emb_exist = exist_vecs[0]
            sim = _cosine(emb_cand, emb_exist)
            if sim >= _SIMILARITY_MIN_SCORE:
                return SimilarHit(
                    number=int(issue["number"]),
                    title=existing_title,
                    url=issue.get("html_url", ""),
                    score=sim,
                    tier="gray",
                )
        except (ValueError, TypeError, AttributeError):
            # Fail closed: skip gray band for this issue.
            return None

    return None


def find_similar_issues(
    token: str,
    owner: str,
    repo: str,
    candidate_title: str,
    candidate_body: str = "",
    candidate_comments: list[str] | None = None,
    *,
    max_issues: int = _MAX_ISSUES_DEFAULT,
    max_pages: int = _MAX_PAGES_DEFAULT,
    max_hits: int = _MAX_HITS_DEFAULT,
    enable_gray_band: bool = False,
    embedder=None,
) -> list[SimilarHit]:
    """Return open issues similar to the candidate, ranked by score.

    Exact matches (same signature key) come first with score 1.0.
    Lexical matches follow, ranked by Jaccard similarity.
    Gray-band embedding matches are last, only when `enable_gray_band` is true.
    """
    candidate_comments = candidate_comments or []
    candidate_text = (
        candidate_title + " " + candidate_body + " " + " ".join(candidate_comments)
    )

    url = f"https://api.github.com/repos/{owner}/{repo}/issues"
    params = {"state": "open", "per_page": 100}
    issues = paginate_all(token, url, item_key=None, params=params, max_pages=max_pages)

    # Cap the scan: newest max_issues issues (GitHub returns newest first).
    issues = issues[:max_issues]

    cand_sig = signature_key({"title": candidate_title, "body": candidate_body})
    hits: list[SimilarHit] = []

    # Pre-compute the candidate embedding for the gray band so the encode call
    # is not repeated inside the per-issue loop (query-in-loop). Skip if the
    # candidate text is too long for the embedding model.
    cand_vecs = None
    if (
        enable_gray_band
        and embedder is not None
        and len(candidate_text) <= _EMBED_MAX_CHARS
    ):
        try:
            cand_vecs = embedder.encode([candidate_text])
        except (ValueError, TypeError, AttributeError):
            cand_vecs = None

    for issue in issues:
        if len(hits) >= max_hits:
            break
        hit = _score_issue(
            issue,
            cand_sig,
            candidate_text,
            enable_gray_band,
            embedder,
            cand_vecs,
        )
        if hit is not None:
            hits.append(hit)

    # Rank: exact first (all score 1.0), then lexical/gray by score desc.
    hits.sort(key=lambda h: (-h.score, h.number))
    return hits


__all__ = [
    "SimilarHit",
    "find_similar_issues",
    "lexical_similarity",
    "normalize_text",
    "signature_key",
]
