"""Input validation helpers for GrugThink API endpoints."""

from typing import List
from urllib.parse import urlparse


def validate_ollama_urls(raw_urls: object) -> List[str]:
    """Validate a comma-separated OLLAMA_URLS string.

    Empty strings, whitespace-only values, and trailing commas are permitted so
    operators can clear the setting cleanly. Every non-empty entry must parse
    as an http or https URL with a non-empty host.
    """
    if not isinstance(raw_urls, str):
        raise ValueError("OLLAMA_URLS must be a string")

    validated: List[str] = []
    for entry in raw_urls.split(","):
        url = entry.strip()
        if not url:
            continue
        try:
            parsed = urlparse(url)
            hostname = parsed.hostname
        except ValueError as exc:
            raise ValueError(f"Invalid Ollama URL: {url!r}") from exc
        if parsed.scheme not in ("http", "https") or not parsed.netloc or not hostname:
            raise ValueError(f"Ollama URL must be an http(s) URL with a non-empty host: {url!r}")
        validated.append(url)
    return validated
