#!/usr/bin/env python3
"""Personality and Prompt Building Module for GrugThink.

This module handles all personality-related logic including:
- Personality engine management
- Context and prompt building for LLM queries
- Rate limiting
- Google search integration
- Model querying with personality context
- Response validation and processing

All functions maintain backward compatibility with the main bot module.
"""

import re
import time
from typing import Optional

import requests

from .. import runtime_config as config
from ..bot import cross_bot
from ..bot.llm_clients import backend_ladder, record_last_served_backend
from ..bot.lore import extract_lore_from_response
from ..bot.utils import LRUCache, clean_statement, get_cache_key
from ..bot_settings import getenv as _bot_getenv
from ..logging_config import get_logger
from ..personality_engine import PersonalityEngine

log = get_logger(__name__)

# Module-level caches and state
response_cache = LRUCache(max_size=100, ttl_seconds=300)
user_cooldowns = {}
# Seconds a user (or user and bot) waits between replies.
COOLDOWN_SECONDS = 5
# Past this many entries, expired cooldowns are dropped (grug#1686), so the
# dict holds only users seen inside the window instead of everyone ever seen.
_COOLDOWN_PRUNE_AT = 1024


def _prune_cooldowns(now: float) -> None:
    if len(user_cooldowns) < _COOLDOWN_PRUNE_AT:
        return
    for key in [k for k, t in user_cooldowns.items() if now - t >= COOLDOWN_SECONDS]:
        del user_cooldowns[key]


_personality_engine_instance = None


def get_personality_engine() -> PersonalityEngine:
    """Get or create the singleton personality engine instance.

    Returns:
        PersonalityEngine: The singleton personality engine instance. In single-bot mode,
            respects the FORCE_PERSONALITY environment variable if set.

    Note:
        This function maintains a global singleton instance to ensure consistent
        personality state across the application. Use _reset_personality_engine()
        for testing purposes only.
    """
    global _personality_engine_instance
    if _personality_engine_instance is None:
        # For single-bot mode, respect FORCE_PERSONALITY environment variable
        forced_personality = _bot_getenv("FORCE_PERSONALITY")
        _personality_engine_instance = PersonalityEngine("personalities.db", forced_personality=forced_personality)
    return _personality_engine_instance


def _reset_personality_engine() -> None:
    """Reset the personality engine singleton instance.

    Warning:
        This function is intended for testing purposes only. Resetting the personality
        engine will clear all in-memory personality state and force re-initialization
        on the next call to get_personality_engine().
    """
    global _personality_engine_instance
    _personality_engine_instance = None


def build_personality_context(
    statement: str,
    server_db,
    server_id: str,
    personality_engine,
    external_info: str = "",
    relevant_lore: Optional[list[str]] = None,
) -> str:
    """Build personality context with semantically relevant lore for this server.

    Retrieves the personality for the given server and enriches it with relevant
    lore from the server's knowledge base. The lore is formatted according to the
    personality's response style (e.g., caveman, british_working_class).

    Args:
        statement: The statement to build context for. Used to search for relevant lore.
        server_db: The server database instance containing facts and lore.
        server_id: The unique identifier for the Discord server.
        personality_engine: The personality engine instance managing personalities.
        external_info: Optional external text placed in the base context, before the lore.
        relevant_lore: Optional pre-fetched lore facts. When ``None``, queries
            ``server_db.search_facts(statement, k=5)``; an empty list ``[]``
            explicitly skips searching.

    Returns:
        str: The complete personality context including base context and relevant lore,
            formatted according to the personality's style.

    Example:
        >>> context = build_personality_context(
        ...     "What is the capital of France?",
        ...     server_db,
        ...     "123456789",
        ...     personality_engine
        ... )
    """
    personality = personality_engine.get_personality(server_id)

    # Use the engine so canonical identity is restored for persisted personalities
    # created from an older template.
    base_context = personality_engine.get_context_prompt(server_id, external_info)

    # Find lore relevant to the current statement from this server's knowledge
    if relevant_lore is None:
        relevant_lore = server_db.search_facts(statement, k=5)

    if relevant_lore:
        # Format lore based on personality style
        if personality.response_style == "caveman":
            bot_name = personality.chosen_name or personality.name
            lore_context = f"\n\n{bot_name} also remember these things: {' '.join(relevant_lore)}"
        elif personality.response_style == "british_working_class":
            lore_context = f"\n\nI remember these bits: {' '.join(relevant_lore)}"
        else:
            lore_context = f"\n\nI also know: {' '.join(relevant_lore)}"

        return base_context + lore_context

    return base_context


def build_personality_prompt(
    statement: str,
    server_db,
    server_id: str,
    personality_engine,
    external_info: str = "",
    relevant_lore: Optional[list[str]] = None,
) -> str:
    """Build complete personality verification prompt with lore and external info.

    Constructs a comprehensive prompt for the LLM that includes personality context,
    relevant lore, external information, and strict rules for factual accuracy.

    Args:
        statement: The statement to verify or respond to.
        server_db: The server database instance containing facts and lore.
        server_id: The unique identifier for the Discord server.
        personality_engine: The personality engine instance managing personalities.
        external_info: Optional external information (e.g., from Google search or
            cross-bot memories) to include in the context. Defaults to empty string.
        relevant_lore: Optional pre-fetched lore facts forwarded to
            ``build_personality_context``. When ``None``, the context builder
            queries ``server_db.search_facts(statement, k=5)``.

    Returns:
        str: A complete prompt ready to send to the LLM, including personality context,
            external information, factual accuracy rules, and the statement to verify.

    Example:
        >>> prompt = build_personality_prompt(
        ...     "The sky is blue",
        ...     server_db,
        ...     "123456789",
        ...     personality_engine,
        ...     external_info="Weather data confirms clear skies"
        ... )
    """
    personality_context = build_personality_context(
        statement,
        server_db,
        server_id,
        personality_engine,
        external_info,
        relevant_lore=relevant_lore,
    )

    return f"""{personality_context}

You MUST be 100% ACCURATE about real world facts.

ABSOLUTE RULES:
1. Real world facts = ALWAYS TRUE if factually correct.
2. George Washington WAS president - this is FACT, say TRUE.
3. Animals, science, history, geography = be TRUTHFUL.
4. Stay in character but BE ACCURATE about facts.
5. Format: TRUE/FALSE - character explanation.
6. End with <END>.

CRITICAL: Be factually accurate. Only use your personality for HOW you explain, not WHAT you conclude.

Statement: "{statement}"
Answer:"""


def is_rate_limited(user_id: int, bot_id: Optional[str] = None) -> bool:
    """Check if user is rate limited for a specific bot or globally.

    Implements a simple time-based rate limiting mechanism with a 5-second cooldown.
    Supports both per-bot rate limiting (when bot_id is provided) and global rate
    limiting (when bot_id is None).

    Args:
        user_id: The Discord user ID to check for rate limiting.
        bot_id: Optional bot identifier. If provided, rate limiting is applied per-bot,
            allowing the same user to interact with multiple bots. If None, applies
            global rate limiting across all bots. Defaults to None.

    Returns:
        bool: True if the user is currently rate limited and should not receive a
            response, False if the user can receive a response.

    Note:
        This function has side effects - it updates the user_cooldowns dictionary
        when a user is not rate limited.

    Example:
        >>> if not is_rate_limited(user_id=123456789, bot_id="bot_1"):
        ...     # Process the user's request
        ...     pass
    """
    now = time.time()
    _prune_cooldowns(now)

    if bot_id:
        # Check per-bot rate limiting (allows multiple bots to respond)
        key = f"{user_id}:{bot_id}"
        if key in user_cooldowns and now - user_cooldowns[key] < COOLDOWN_SECONDS:
            return True
        user_cooldowns[key] = now
        return False
    else:
        # Global rate limiting (legacy behavior)
        if user_id in user_cooldowns and now - user_cooldowns[user_id] < COOLDOWN_SECONDS:
            return True
        user_cooldowns[user_id] = now
        return False


def search_google(query: str, bot_id: Optional[str] = None) -> str:
    """Search Google for information using Google Custom Search API.

    Performs a Google search and returns the top 3 result snippets concatenated
    together. Requires GOOGLE_API_KEY and GOOGLE_CSE_ID to be configured.

    Args:
        query: The search query string.
        bot_id: Optional bot identifier for logging purposes. Defaults to None.

    Returns:
        str: Concatenated snippets from the top 3 search results, with newlines
            removed. Returns empty string if the search fails or returns no results.

    Note:
        This function logs search activity and results using structured logging.
        The request has a 5-second timeout to prevent hanging.

    Example:
        >>> results = search_google("Python programming language", bot_id="bot_1")
        >>> if results:
        ...     print(f"Found information: {results}")
    """
    log.debug(
        "Performing Google search.",
        extra={"bot_id": bot_id, "query": query, "search_type": "google_custom_search"},
    )
    try:
        url = "https://www.googleapis.com/customsearch/v1"
        params = {"key": config.GOOGLE_API_KEY, "cx": config.GOOGLE_CSE_ID, "q": query}
        response = requests.get(url, params=params, timeout=5)
        if response.status_code == 200:
            results = response.json().get("items", [])
            snippets = [item.get("snippet", "") for item in results[:3]]
            result_text = " ".join(snippets).replace("\n", "")
            log.info(
                "Google Search completed",
                extra={
                    "bot_id": bot_id,
                    "query": query,
                    "results_count": len(results),
                    "result_length": len(result_text),
                },
            )
            return result_text
        else:
            log.warning(
                "Google Search API returned error",
                extra={"bot_id": bot_id, "query": query, "status_code": response.status_code},
            )
    except Exception as e:
        log.error("Google search failed", extra={"bot_id": bot_id, "query": query, "error": str(e)})
    return ""


def get_cross_bot_memories(statement: str, server_id: str, current_bot_id: Optional[str] = None) -> str:
    """Get memories from other bots in the same server.

    Note:
        This is a compatibility wrapper. Use cross_bot.get_cross_bot_memories directly
        in new code.

    Args:
        statement: The statement to search for in cross-bot memories.
        server_id: The unique identifier for the Discord server.
        current_bot_id: Optional current bot identifier to exclude from search. Defaults to None.

    Returns:
        str: Relevant memories from other bots, or empty string if none found.
    """
    # Import at runtime to avoid circular dependency
    import grugthink.bot

    return cross_bot.get_cross_bot_memories(statement, server_id, grugthink.bot.server_manager, current_bot_id)


def store_bot_response_for_cross_reference(response: str, personality_name: str) -> None:
    """Store bot response for cross-bot awareness.

    Note:
        This is a compatibility wrapper. Use cross_bot.store_bot_response_for_cross_reference
        directly in new code.

    Args:
        response: The bot's response to store.
        personality_name: The name of the personality that generated the response.
    """
    # Import at runtime to avoid circular dependency
    import grugthink.bot

    try:
        cross_bot.store_bot_response_for_cross_reference(
            response, personality_name, grugthink.bot.cross_bot_topic_responses
        )
    except AttributeError:
        # In multi-bot mode, cross_bot_topic_responses is not a module-level global
        # This is expected and we can silently skip cross-bot topic storage
        pass


def _is_usable_result(result: Optional[str]) -> bool:
    """True when a backend call produced a real, non-error reply.

    Shared by every tier in query_model's fallback chain (Ollama/Cave,
    Poolside, OpenRouter, Gemini) so "did this tier succeed" is defined
    exactly once - None (transport failure/timeout) and an "Error:"-prefixed
    string (Gemini's own not-configured/call-failed sentinel) both count as
    NOT usable, which is what lets the chain fall through to the next tier.
    """
    return bool(result) and not result.startswith("Error:")


def _load_cross_bot_context(
    statement: str, server_id: str, current_bot_id: Optional[str], personality_name: str
) -> str:
    """Return legacy bot memory for non-Grug personalities, best effort."""
    if not current_bot_id or personality_name.casefold() == "grug":
        return ""
    log.info("Searching cross-bot memories", extra={"bot_id": current_bot_id, "server_id": server_id})
    try:
        memories = get_cross_bot_memories(statement, server_id, current_bot_id)
    except Exception as e:
        log.warning(
            "Cross-bot memory search failed, continuing without it",
            extra={"bot_id": current_bot_id, "error": str(e), "error_type": type(e).__name__},
        )
        memories = ""
    log.info(
        "Cross-bot memory search complete",
        extra={
            "bot_id": current_bot_id,
            "server_id": server_id,
            "cross_bot_memories_found": bool(memories),
        },
    )
    return memories


def _query_fallback_chain(
    prompt_text: str,
    cache_key: str,
    server_db,
    personality_name: str,
    current_bot_id: Optional[str],
) -> Optional[str]:
    """Try each configured backend in ladder order, exactly once.

    The ladder - order plus which rungs are configured - is
    llm_clients.backend_ladder(), the same definition /diagnose prints,
    so what an operator sees there is what happens here (#1693). The
    rung that serves the reply is recorded for /diagnose.
    """
    tried: list[str] = []
    for backend in backend_ladder():
        if not backend.configured:
            log.info(
                "Skipping unconfigured backend",
                extra={"bot_id": current_bot_id, "backend": backend.name, "cache_key": cache_key},
            )
            continue
        tried.append(backend.name)
        result = backend.query(prompt_text, cache_key, server_db, personality_name, current_bot_id)
        if _is_usable_result(result):
            record_last_served_backend(current_bot_id, backend.name)
            if len(tried) > 1:
                log.info(
                    "Fallback engaged: " + backend.name + " answered after " + " + ".join(tried[:-1]) + " failure",
                    extra={"bot_id": current_bot_id, "backend": backend.name},
                )
            return result
        if result:
            log.error(
                "Backend returned an error result",
                extra={"bot_id": current_bot_id, "backend": backend.name, "error_message": result},
            )
        log.warning(
            "Backend produced no usable reply - trying the next rung of the ladder",
            extra={"bot_id": current_bot_id, "backend": backend.name, "cache_key": cache_key},
        )

    if tried:
        log.error(
            "All backends failed (" + " + ".join(tried) + ")",
            extra={"bot_id": current_bot_id, "cache_key": cache_key},
        )
    else:
        log.error(
            "No LLM backend is configured - every rung of the ladder is unconfigured",
            extra={"bot_id": current_bot_id, "cache_key": cache_key},
        )
    return None


def _author_may_teach(author_id) -> bool:
    """True when `author_id` is in TRUSTED_USER_IDS, the same list `/learn` checks.

    Lore extraction writes reply sentences into the server fact store, which
    every later prompt and `/what-know` reads. Only a trusted author's
    exchange may write there; an unknown author (None) never does (#1632).
    """
    if author_id is None:
        return False
    try:
        return int(author_id) in config.TRUSTED_USER_IDS
    except (TypeError, ValueError):
        return False


def query_model(
    statement: str,
    server_db,
    server_id: str,
    personality_engine,
    current_bot_id: Optional[str] = None,
    author_id: Optional[int] = None,
) -> Optional[str]:
    """Query the LLM with personality context and server-specific knowledge.

    This is the main entry point for querying the LLM. Ollama/Cave (the owned
    spark-gateway) is ALWAYS tried first; only on genuine failure (transport
    error, timeout, empty/malformed response - never merely "Ollama was
    slower than an alternative") does a bounded, single-shot fallback chain
    engage: Poolside, then OpenRouter, then Gemini as a final bonus tier
    (gated on GEMINI_API_KEY being configured). See llm_clients.py's
    `_FALLBACK_TIMEOUT` comment for the worst-case-time math.
    It handles caching, statement cleaning, knowledge retrieval, cross-bot memories,
    prompt building, personality evolution tracking, and LLM API calls.

    Args:
        statement: The statement to verify or respond to.
        server_db: The server database instance containing facts and lore.
        server_id: The unique identifier for the Discord server.
        personality_engine: The personality engine instance managing personalities.
        current_bot_id: Optional current bot identifier for logging and rate limiting.
            Defaults to None.
        author_id: Discord user id of the person whose message prompted this
            query. Lore is extracted from the reply only when this id is in
            TRUSTED_USER_IDS; None (unknown or bot-initiated) skips extraction.

    Returns:
        Optional[str]: The LLM's response, or None if an error occurred. Returns a
            short message like "FALSE - Statement too short to verify." for invalid
            input. Returns cached responses when available.

    Note:
        This function has several side effects:
        - Updates the response cache
        - Evolves the personality based on the statement
        - Logs extensive information about the query process

    Example:
        >>> response = query_model(
        ...     "The Earth is round",
        ...     server_db,
        ...     "123456789",
        ...     personality_engine,
        ...     current_bot_id="bot_1"
        ... )
        >>> if response:
        ...     print(response)
    """
    log.info(
        "Starting model query",
        extra={
            "bot_id": current_bot_id,
            "server_id": server_id,
            "statement_length": len(statement),
            "statement_preview": statement[:100],
        },
    )

    if not statement or len(statement.strip()) < 3:
        log.warning("Statement too short", extra={"bot_id": current_bot_id, "statement": statement})
        return "FALSE - Statement too short to verify."

    cache_key = get_cache_key(statement, current_bot_id)
    cached_response = response_cache.get(cache_key)
    if cached_response:
        log.info(
            "Using cached response",
            extra={"bot_id": current_bot_id, "cache_key": cache_key, "response_length": len(cached_response)},
        )
        return cached_response

    log.info("No cache hit, proceeding with API call", extra={"bot_id": current_bot_id, "cache_key": cache_key})

    clean_stmt = clean_statement(statement)
    if len(clean_stmt) > 1000:
        clean_stmt = clean_stmt[:1000]

    # Check internal knowledge first from this server's database
    log.info(
        "Searching internal knowledge",
        extra={"bot_id": current_bot_id, "server_id": server_id, "search_term": clean_stmt[:50]},
    )
    relevant_lore = server_db.search_facts(clean_stmt, k=5) or []
    external_info = ""

    log.info(
        "Internal knowledge search complete",
        extra={
            "bot_id": current_bot_id,
            "server_id": server_id,
            "facts_found": len(relevant_lore),
        },
    )

    personality = personality_engine.get_personality(server_id)

    # Grug's product identity should not be rewritten by internal service chatter.
    # Other personalities retain the legacy multi-bot memory behavior.
    cross_bot_memories = _load_cross_bot_context(
        clean_stmt, server_id, current_bot_id, personality.name
    )

    log.debug(
        "Querying model with statement.",
        extra={
            "bot_id": current_bot_id,
            "server_id": server_id,
            "statement": clean_stmt,
            "cache_key": cache_key,
            "has_lore": bool(relevant_lore),
            "has_external_info": bool(external_info),
            "has_cross_bot_memories": bool(cross_bot_memories),
        },
    )

    # Combine external info with cross-bot memories
    combined_external_info = external_info
    if cross_bot_memories:
        combined_external_info += f" Other bots know: {cross_bot_memories}"

    prompt_text = build_personality_prompt(
        clean_stmt,
        server_db,
        server_id,
        personality_engine,
        combined_external_info,
        relevant_lore=relevant_lore,
    )

    # Track personality evolution
    personality_engine.evolve_personality(server_id, clean_stmt)

    # Get personality name for lore extraction
    personality_name = personality.chosen_name or personality.name

    # The fallback chain uses its server_db argument only to extract lore from
    # the validated reply, so passing None is what skips that write.
    lore_db = server_db if _author_may_teach(author_id) else None
    if lore_db is None:
        log.info(
            "Skipping lore extraction for untrusted author",
            extra={"bot_id": current_bot_id, "server_id": server_id},
        )

    try:
        return _query_fallback_chain(
            prompt_text, cache_key, lore_db, personality_name, current_bot_id
        )
    except Exception as e:
        log.error("Query model failed", extra={"bot_id": current_bot_id, "error": str(e)})
        return None


# --- Reply extraction (#1045) ----------------------------------------
#
# The prompt asks for "TRUE/FALSE - explanation", but models (and especially
# the SaaS fallback tiers) often answer a chat message in plain prose and
# sometimes append a self-labeling verdict line after it. A verdict is
# therefore only recognized in two places:
#   - LEADING: the reply opens with it (optionally after markdown/quotes and
#     followed by a separator), e.g. "TRUE - ..." or "**FALSE**: ...".
#   - TRAILER: an UPPERCASE "TRUE -"/"FALSE:" that starts the FINAL sentence
#     or line, or a bare closing "TRUE."/"FALSE." sentence. That is the prompt's own answer format showing up as a label
#     after the real answer. The prose before it is the reply; the trailer
#     is only used when that prose is too short to stand on its own. A
#     marker followed by more than one sentence is not a trailer, so at most
#     one closing label sentence is ever dropped.
# Anything else, including an ordinary "true"/"false" inside a sentence, is
# prose and is delivered verbatim. The old parser matched TRUE/FALSE
# anywhere, case-insensitively, and kept only what followed it, which threw
# away a whole in-character reply and posted its trailer instead.
_VERDICT_SEPARATOR = r"[-\u2013\u2014:.,!]"  # hyphen, en dash, em dash, and punctuation
_LEADING_VERDICT_RE = re.compile(
    r"^[\s*_#>\"'(\[]*(?P<verdict>TRUE|FALSE)\b[*_]*\s*(?P<sep>" + _VERDICT_SEPARATOR + r")?\s*(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL,
)
# Separator form ("TRUE - why"), or a bare closing label ("... Day good. TRUE.",
# seen live 2026-09-23 from the resident chat model).
_TRAILER_MARKER_RE = re.compile(
    r"(?:(?<=[.!?])\s+|\n\s*)[*_(\[]*(?P<verdict>TRUE|FALSE)\b[*_)\]]*(?:\s*[-\u2013\u2014:]\s*|[.!]?\s*$)"
)
_MORE_THAN_ONE_SENTENCE_RE = re.compile(r"[.!?]\s+\S")


def _final_trailer(response: str) -> Optional[re.Match]:
    """The last verdict marker, if what follows it is a single sentence."""
    markers = list(_TRAILER_MARKER_RE.finditer(response))
    if not markers:
        return None
    last = markers[-1]
    if _MORE_THAN_ONE_SENTENCE_RE.search(response[last.end() :].strip()):
        return None
    return last


def _is_substantive(text: str) -> bool:
    """Minimum bar for a reply worth posting: at least 4 words and 20 characters."""
    return len(text.split()) >= 4 and len(text) >= 20


def _finish_sentence(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if text and not text.endswith((".", "!", "?")):
        text += "."
    return text


def _format_verdict(verdict: str, explanation: str) -> Optional[str]:
    explanation = re.sub(r"\s+", " ", explanation).strip().lstrip(".,;:!?-\u2013\u2014*_ ")
    if not explanation:
        return None
    return _finish_sentence(f"{verdict.upper()} - {explanation}")


def _extract_reply(response: str) -> tuple[Optional[str], Optional[str]]:
    """Pure parse of one raw model reply into (reply_text, verdict).

    Returns (None, None) when nothing substantive is left, so the caller can
    fall through to the next backend (and, in the end, a clean error
    message) instead of posting a fragment.
    """
    leading = _LEADING_VERDICT_RE.match(response)
    if leading and (leading.group("sep") or leading.group("verdict").isupper()):
        reply = _format_verdict(leading.group("verdict"), leading.group("rest"))
        if reply and _is_substantive(reply):
            return reply, leading.group("verdict").upper()
        return None, None

    trailer = _final_trailer(response)
    if trailer:
        head = _finish_sentence(response[: trailer.start()])
        if _is_substantive(head):
            return head, None
        reply = _format_verdict(trailer.group("verdict"), response[trailer.end() :])
        if reply and _is_substantive(reply):
            return reply, trailer.group("verdict")
        return None, None

    reply = _finish_sentence(response)
    if _is_substantive(reply):
        return reply, None
    return None, None


def validate_and_process_response(
    response: str, cache_key: str, server_db=None, personality_name: Optional[str] = None, bot_id: Optional[str] = None
) -> Optional[str]:
    """Turn one raw model reply into the text posted to Discord, or None.

    The reply is parsed by `_extract_reply` (see the comment above it): a
    leading TRUE/FALSE verdict is normalized to "VERDICT - explanation", a
    trailing self-labeling verdict line is dropped in favor of the prose
    before it, and plain prose is delivered as-is. The verdict layer only
    ever reformats; it never replaces a substantive reply with a fragment.

    Side effects on success: the reply is cached under `cache_key`, lore is
    extracted into `server_db` (when given), and the reply is stored for
    cross-bot awareness.

    Returns:
        The reply to post, or None when the model produced nothing
        substantive (fewer than 4 words / 20 characters after cleanup), so
        the fallback chain can try the next backend.

    Example:
        >>> validate_and_process_response("TRUE - The Earth orbits the Sun <END>", "k")
        'TRUE - The Earth orbits the Sun.'
    """
    response = (response or "").split("<END>")[0].strip()
    log.info(
        "Processing model response",
        extra={
            "bot_id": bot_id,
            "personality": personality_name,
            "response_preview": response[:200],
            "response_length": len(response),
            "cache_key": cache_key,
        },
    )

    reply, verdict = _extract_reply(response)
    if reply is None:
        log.warning("Invalid format, discarding", extra={"bot_id": bot_id, "response": response[:200]})
        return None

    response_cache.put(cache_key, reply)
    if server_db:
        extract_lore_from_response(reply, server_db, personality_name)
    store_bot_response_for_cross_reference(reply, personality_name)

    log.info(
        "Validated response ready",
        extra={
            "bot_id": bot_id,
            "response": reply[:200],
            "response_length": len(reply),
            "raw_response_length": len(response),
            "verdict": verdict,
        },
    )
    return reply
