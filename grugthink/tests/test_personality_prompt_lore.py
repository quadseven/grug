"""The personality prompt keeps remembered lore when external info is present."""

from unittest.mock import patch

from src.grugthink.bot import prompts as prompts_module
from src.grugthink.bot.prompts import build_personality_context, build_personality_prompt, query_model
from src.grugthink.personality_engine import PersonalityEngine

LORE = "The cave has a blue door."
EXTERNAL = "Search says the sky is clear."


class FakeDB:
    def __init__(self, facts):
        self.facts = facts
        self.calls = []

    def search_facts(self, statement, k=5):
        self.calls.append((statement, k))
        if self.facts is None:
            return None
        return list(self.facts)


def _engine(tmp_path):
    return PersonalityEngine(str(tmp_path / "personalities.db"), forced_personality="grug")


def test_lore_and_external_info_both_appear(tmp_path):
    prompt = build_personality_prompt("The sky is blue", FakeDB([LORE]), "g1", _engine(tmp_path), EXTERNAL)

    assert LORE in prompt
    assert EXTERNAL in prompt


def test_prompt_without_external_info_is_unchanged(tmp_path):
    engine = _engine(tmp_path)
    prompt = build_personality_prompt("The sky is blue", FakeDB([LORE]), "g1", engine)

    expected_context = engine.get_context_prompt("g1") + f"\n\nGrug also remember these things: {LORE}"
    assert LORE in prompt
    assert EXTERNAL not in prompt
    assert prompt.startswith(expected_context + "\n\nYou MUST be 100% ACCURATE")


def test_direct_prompt_and_context_callers_match_explicit_lore(tmp_path):
    """Direct callers omitting relevant_lore still query search_facts(k=5) and match explicit lore output."""
    engine = _engine(tmp_path)
    db_default = FakeDB([LORE])
    db_explicit = FakeDB([LORE])

    context_default = build_personality_context("The sky is blue", db_default, "g1", engine, EXTERNAL)
    context_explicit = build_personality_context(
        "The sky is blue", db_explicit, "g1", engine, EXTERNAL, relevant_lore=[LORE]
    )

    assert context_default == context_explicit
    assert db_default.calls == [("The sky is blue", 5)]
    assert db_explicit.calls == []

    db_prompt_default = FakeDB([LORE])
    db_prompt_explicit = FakeDB([LORE])
    prompt_default = build_personality_prompt("The sky is blue", db_prompt_default, "g1", engine, EXTERNAL)
    prompt_explicit = build_personality_prompt(
        "The sky is blue", db_prompt_explicit, "g1", engine, EXTERNAL, relevant_lore=[LORE]
    )

    assert prompt_default == prompt_explicit
    assert db_prompt_default.calls == [("The sky is blue", 5)]
    assert db_prompt_explicit.calls == []


def test_query_model_searches_facts_once_with_non_empty_lore(tmp_path):
    """Uncached query_model calls search_facts once with k=5 and forwards lore to the prompt."""
    engine = _engine(tmp_path)
    db = FakeDB([LORE, "The river flows north."])
    captured = {}

    def fake_chain(prompt_text, cache_key, lore_db, personality_name, bot_id):
        captured["prompt_text"] = prompt_text
        return "TRUE - Grug know blue door."

    with patch.object(prompts_module, "_query_fallback_chain", side_effect=fake_chain):
        result = query_model(
            "Tell me about the cave door today",
            db,
            "g1",
            engine,
            current_bot_id="test_bot_non_empty_lore",
        )

    assert result == "TRUE - Grug know blue door."
    assert db.calls == [("Tell me about the cave door today", 5)]
    assert LORE in captured["prompt_text"]
    assert "The river flows north." in captured["prompt_text"]


def test_query_model_searches_facts_once_when_lore_is_empty(tmp_path):
    """Empty lore [] from search_facts must not trigger a second search in build_personality_context."""
    engine = _engine(tmp_path)
    db = FakeDB([])
    captured = {}

    def fake_chain(prompt_text, cache_key, lore_db, personality_name, bot_id):
        captured["prompt_text"] = prompt_text
        return "TRUE - Grug know grass is green."

    with patch.object(prompts_module, "_query_fallback_chain", side_effect=fake_chain):
        result = query_model(
            "Is the grass green today",
            db,
            "g1",
            engine,
            current_bot_id="test_bot_empty_lore",
        )

    assert result == "TRUE - Grug know grass is green."
    assert db.calls == [("Is the grass green today", 5)]
    assert "also remember these things" not in captured["prompt_text"]


def test_query_model_searches_facts_once_when_store_returns_none(tmp_path):
    """A store returning None from search_facts is normalized to [] and does not trigger a fallback search."""
    engine = _engine(tmp_path)
    db = FakeDB(None)

    with patch.object(prompts_module, "_query_fallback_chain", return_value="TRUE - Grug know sky."):
        result = query_model(
            "Is the moon bright tonight",
            db,
            "g1",
            engine,
            current_bot_id="test_bot_none_lore",
        )

    assert result == "TRUE - Grug know sky."
    assert db.calls == [("Is the moon bright tonight", 5)]

