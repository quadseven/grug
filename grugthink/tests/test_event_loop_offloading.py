"""Regression tests for offloading blocking store/DB calls off the asyncio event loop.

Acceptance-criteria oracles:
  - Event-loop scheduling lag stays below 50ms during simulated blocking store,
    embedder, state-database, or filesystem calls (including a 1s blocking call)
    across commands_user, commands, commands_chat, discord_bot, and api/routers/bots.
  - /diagnose defers the Discord interaction before blocking DB checks and
    responds via interaction.followup.send.
  - PgVectorServerManager.get_server_db does not hold self.lock across
    OllamaEmbedder.test_connection(), and concurrent _get_embedder() callers
    wait for the single initialization pass instead of observing a premature None.
  - bot_settings ContextVar values propagate to worker threads via asyncio.to_thread.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# runtime_config.py raises at import time without DISCORD_TOKEN.
os.environ.setdefault("DISCORD_TOKEN", "fake_token")

from src.grugthink import bot_settings, pgvector_store  # noqa: E402
from src.grugthink.api.routers import bots as bots_router  # noqa: E402
from src.grugthink.bot import commands as bot_commands  # noqa: E402
from src.grugthink.bot import commands_chat, commands_user  # noqa: E402

TRUSTED_ID = 12345
MAX_ALLOWED_LAG_MS = 50.0


def _load_discord_bot_module():
    path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src", "grugthink", "discord_bot.py"))
    spec = importlib.util.spec_from_file_location("src.grugthink.offload_test_discord_bot", path)
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "src.grugthink"
    with patch("src.grugthink.grug_db.make_server_manager", return_value=MagicMock()):
        spec.loader.exec_module(module)
    return module


_DISCORD_BOT_MODULE = _load_discord_bot_module()
GrugThinkBot = _DISCORD_BOT_MODULE.GrugThinkBot


async def _measure_max_event_loop_lag_ms(coro, *, tick_s: float = 0.005) -> float:
    """Run ``coro`` while sampling asyncio event-loop scheduling lag in milliseconds."""
    stop = False
    max_lag_ms = 0.0

    async def _heartbeat():
        nonlocal max_lag_ms
        while not stop:
            start = time.perf_counter()
            await asyncio.sleep(tick_s)
            elapsed_ms = (time.perf_counter() - start - tick_s) * 1000.0
            if elapsed_ms > max_lag_ms:
                max_lag_ms = elapsed_ms

    hb = asyncio.create_task(_heartbeat())
    try:
        # Ensure the heartbeat loop has entered its first sleep before running coro.
        await asyncio.sleep(0)
        await coro
    finally:
        stop = True
        await hb
    return max_lag_ms


def _make_personality():
    p = MagicMock()
    p.chosen_name = "Grug"
    p.name = "Grug"
    p.response_style = "default"
    return p


def _make_interaction(guild_id: int = 123, user_id: int = TRUSTED_ID):
    interaction = AsyncMock()
    interaction.guild = MagicMock(id=guild_id)
    interaction.guild.name = "Test Cave"
    interaction.guild_id = guild_id
    interaction.user = MagicMock(id=user_id)
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.followup.send = AsyncMock(return_value=AsyncMock())
    return interaction


def _make_mock_bot():
    bot = MagicMock()
    bot.get_bot_id.return_value = "test-bot"
    bot.personality_engine.get_personality.return_value = _make_personality()
    bot.personality_engine.get_response_with_style.side_effect = lambda _sid, text: text
    bot.personality_engine.get_error_message.return_value = "Grug confused."
    bot.chat_frequencies = {}
    return bot


class _AsyncHistory:
    def __init__(self, messages):
        self._messages = list(messages)

    def __aiter__(self):
        self._iter = iter(self._messages)
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration as exc:
            raise StopAsyncIteration from exc


# --------------------------------------------------------------------------- #
# commands_user.py: verify, learn, what_know
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_verify_offloads_get_server_db_and_preserves_contextvars():
    interaction = _make_interaction()
    msg = MagicMock()
    msg.author.bot = False
    msg.content = "Mammoths are big."
    interaction.channel.history = MagicMock(return_value=_AsyncHistory([msg]))

    observed = {}
    fake_db = MagicMock()

    def _blocking_get_server_db(_interaction):
        observed["thread"] = threading.current_thread().ident
        observed["ollama_url"] = bot_settings.getenv("OLLAMA_URLS")
        time.sleep(0.2)
        return fake_db

    bot = _make_mock_bot()
    bot.get_server_db.side_effect = _blocking_get_server_db

    loop_thread = threading.current_thread().ident
    with (
        bot_settings.activate({"OLLAMA_URLS": "http://ctx-bot.example.com:11434"}),
        patch.object(commands_user, "is_rate_limited", return_value=False),
        patch.object(commands_user, "query_model", return_value="True fact"),
    ):
        lag_ms = await _measure_max_event_loop_lag_ms(commands_user.verify(interaction, bot))

    assert lag_ms < MAX_ALLOWED_LAG_MS, f"verify blocked event loop: {lag_ms:.1f}ms"
    assert observed["thread"] != loop_thread
    assert observed["ollama_url"] == "http://ctx-bot.example.com:11434"


@pytest.mark.asyncio
async def test_learn_offloads_get_server_db_and_add_fact():
    interaction = _make_interaction()
    fake_db = MagicMock()

    def _blocking_add_fact(_fact):
        time.sleep(0.15)
        return True

    def _blocking_get_server_db(_interaction):
        time.sleep(0.15)
        return fake_db

    fake_db.add_fact.side_effect = _blocking_add_fact
    bot = _make_mock_bot()
    bot.get_server_db.side_effect = _blocking_get_server_db

    with patch.object(commands_user.config, "TRUSTED_USER_IDS", [TRUSTED_ID]):
        lag_ms = await _measure_max_event_loop_lag_ms(commands_user.learn(interaction, bot, "Fire is hot"))

    assert lag_ms < MAX_ALLOWED_LAG_MS, f"learn blocked event loop: {lag_ms:.1f}ms"
    interaction.followup.send.assert_awaited_once_with("Learned: Fire is hot", ephemeral=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("search_term", [None, "fire"])
async def test_what_know_offloads_store_calls(search_term):
    interaction = _make_interaction()
    fake_db = MagicMock()

    def _blocking_get_server_db(_interaction):
        time.sleep(0.15)
        return fake_db

    def _blocking_fetch(*_args, **_kwargs):
        time.sleep(0.15)
        return ["Fire is hot"]

    fake_db.get_all_facts.side_effect = _blocking_fetch
    fake_db.search_facts.side_effect = _blocking_fetch
    bot = _make_mock_bot()
    bot.get_server_db.side_effect = _blocking_get_server_db

    lag_ms = await _measure_max_event_loop_lag_ms(commands_user.what_know(interaction, bot, page=1, search=search_term))

    assert lag_ms < MAX_ALLOWED_LAG_MS, f"what_know(search={search_term!r}) blocked event loop: {lag_ms:.1f}ms"
    interaction.followup.send.assert_awaited_once()


# --------------------------------------------------------------------------- #
# commands.py: diagnose, repair_database
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_diagnose_defers_before_io_and_survives_1s_blocking_store():
    """Acceptance criterion: 1s blocking DB/embedder call keeps lag < 50ms,
    and /diagnose defers before I/O and sends via interaction.followup.send."""
    interaction = _make_interaction()
    deferred_before_io = {}
    fake_db = MagicMock()
    fake_db.db_path = "pgvector://test"

    def _blocking_get_server_db(_guild_id):
        deferred_before_io["deferred"] = interaction.response.defer.await_count == 1
        time.sleep(0.5)
        return fake_db

    def _blocking_search_facts(_query, k=1):
        time.sleep(0.5)
        return ["fact-1"]

    fake_db.search_facts.side_effect = _blocking_search_facts
    bot = _make_mock_bot()
    bot.get_server_db.side_effect = _blocking_get_server_db

    with patch.object(bot_commands.config, "TRUSTED_USER_IDS", [TRUSTED_ID]):
        lag_ms = await _measure_max_event_loop_lag_ms(bot_commands.diagnose(interaction, bot))

    assert lag_ms < MAX_ALLOWED_LAG_MS, f"diagnose blocked event loop: {lag_ms:.1f}ms"
    assert deferred_before_io.get("deferred") is True, "diagnose must defer before blocking DB checks"
    interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    interaction.response.send_message.assert_not_called()
    interaction.followup.send.assert_awaited_once()
    sent_text = interaction.followup.send.call_args[0][0]
    assert "Database: Connected" in sent_text
    assert "Database Facts: 1 searchable" in sent_text


@pytest.mark.asyncio
async def test_repair_database_offloads_get_server_db_and_backup_io(tmp_path):
    interaction = _make_interaction(guild_id=456)
    db_file = tmp_path / "server_456.db"
    db_file.write_text("corrupt-bytes")

    fake_db = MagicMock()
    fake_db.db_path = str(db_file)
    fake_db.conn = MagicMock()

    bot = _make_mock_bot()
    bot.server_manager = MagicMock()
    bot.server_manager.server_dbs = {"456": fake_db}

    def _blocking_get_server_db(_server_id):
        time.sleep(0.15)
        return fake_db

    bot.server_manager.get_server_db.side_effect = _blocking_get_server_db

    real_rename = os.rename

    def _slow_rename(src, dst):
        time.sleep(0.15)
        return real_rename(src, dst)

    with (
        patch.object(bot_commands.config, "TRUSTED_USER_IDS", [TRUSTED_ID]),
        patch.object(bot_commands.os, "rename", side_effect=_slow_rename),
    ):
        lag_ms = await _measure_max_event_loop_lag_ms(bot_commands.repair_database(interaction, bot))

    assert lag_ms < MAX_ALLOWED_LAG_MS, f"repair_database blocked event loop: {lag_ms:.1f}ms"
    interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    interaction.followup.send.assert_awaited_once()
    sent_text = interaction.followup.send.call_args[0][0]
    assert "Backed up corrupted database" in sent_text
    assert "Created new database" in sent_text


# --------------------------------------------------------------------------- #
# discord_bot.py: _query_auto_verification, initiate_bot_conversation
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_query_auto_verification_offloads_get_server_db(tmp_path):
    bot = object.__new__(GrugThinkBot)
    bot.log = MagicMock()
    bot.personality_engine = MagicMock()
    bot.get_bot_id = MagicMock(return_value="bot-1")

    fake_db = MagicMock()

    def _blocking_get_server_db(_guild_id):
        time.sleep(0.2)
        return fake_db

    bot.get_server_db = MagicMock(side_effect=_blocking_get_server_db)

    message = MagicMock()
    message.guild = MagicMock(id=789)
    message.author = MagicMock(id=42)

    with patch.object(_DISCORD_BOT_MODULE, "query_model", return_value="Verified!"):
        lag_ms = await _measure_max_event_loop_lag_ms(bot._query_auto_verification(message, "789", "Sky is blue"))

    assert lag_ms < MAX_ALLOWED_LAG_MS, f"_query_auto_verification blocked event loop: {lag_ms:.1f}ms"
    bot.get_server_db.assert_called_once_with(789)


@pytest.mark.asyncio
async def test_initiate_bot_conversation_offloads_get_server_db():
    bot = object.__new__(GrugThinkBot)
    bot.log = MagicMock()
    bot.personality_engine = MagicMock()
    bot.personality_engine.get_response_with_style.side_effect = lambda _sid, text: text
    bot.get_bot_id = MagicMock(return_value="bot-1")
    bot.get_cross_bot_context = AsyncMock(return_value="")
    bot.get_recent_channel_context = AsyncMock(return_value="")

    fake_db = MagicMock()

    def _blocking_get_server_db(_guild_id):
        time.sleep(0.2)
        return fake_db

    bot.get_server_db = MagicMock(side_effect=_blocking_get_server_db)

    message = MagicMock()
    message.guild = MagicMock(id=789)
    message.channel = MagicMock()
    message.channel.send = AsyncMock()

    with (
        patch.object(_DISCORD_BOT_MODULE, "query_model", return_value="Hello fellow bot!"),
        patch.object(_DISCORD_BOT_MODULE.random, "uniform", return_value=0.0),
    ):
        lag_ms = await _measure_max_event_loop_lag_ms(
            bot.initiate_bot_conversation(message, "789", _make_personality(), "Grug", "break_silence")
        )

    assert lag_ms < MAX_ALLOWED_LAG_MS, f"initiate_bot_conversation blocked event loop: {lag_ms:.1f}ms"
    bot.get_server_db.assert_called_once_with(789)
    message.channel.send.assert_awaited_once_with("Hello fellow bot!")


# --------------------------------------------------------------------------- #
# commands_chat.py and api/routers/bots.py: _save_chat_frequencies
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_chat_frequency_command_offloads_save_with_shallow_copy():
    interaction = _make_interaction(guild_id=321)
    bot = _make_mock_bot()
    bot.chat_frequencies = {"existing": 10}
    captured = {}

    def _blocking_save(frequencies=None):
        captured["arg"] = frequencies
        captured["thread"] = threading.current_thread().ident
        time.sleep(0.2)

    bot._save_chat_frequencies.side_effect = _blocking_save
    loop_thread = threading.current_thread().ident

    with patch.object(commands_chat.config, "TRUSTED_USER_IDS", [TRUSTED_ID]):
        lag_ms = await _measure_max_event_loop_lag_ms(commands_chat.chat_frequency(interaction, bot, 40))

    assert lag_ms < MAX_ALLOWED_LAG_MS, f"chat_frequency blocked event loop: {lag_ms:.1f}ms"
    assert captured["thread"] != loop_thread
    assert captured["arg"] == {"existing": 10, "321": 40}
    assert captured["arg"] is not bot.chat_frequencies


@pytest.mark.asyncio
async def test_api_set_bot_chat_frequency_offloads_save_with_shallow_copy():
    from starlette.concurrency import run_in_threadpool

    # Warm anyio's lazy backend import so cold import time does not skew lag measurement.
    await run_in_threadpool(lambda: None)

    cog = MagicMock()
    cog.chat_frequencies = {"other": 5}
    captured = {}

    def _blocking_save(frequencies=None):
        captured["arg"] = frequencies
        captured["thread"] = threading.current_thread().ident
        time.sleep(0.2)

    cog._save_chat_frequencies.side_effect = _blocking_save

    bot_obj = MagicMock()
    bot_obj.client.cogs = {"GrugThinkBot": cog}
    bot_manager = MagicMock()
    bot_manager.bots = {"bot-1": bot_obj}

    loop_thread = threading.current_thread().ident
    lag_ms = await _measure_max_event_loop_lag_ms(
        bots_router.set_bot_chat_frequency(
            "bot-1",
            {"server_id": "srv-1", "frequency": 55},
            bot_manager=bot_manager,
        )
    )

    assert lag_ms < MAX_ALLOWED_LAG_MS, f"set_bot_chat_frequency blocked event loop: {lag_ms:.1f}ms"
    assert captured["thread"] != loop_thread
    assert captured["arg"] == {"other": 5, "srv-1": 55}
    assert captured["arg"] is not cog.chat_frequencies


# --------------------------------------------------------------------------- #
# pgvector_store.py: lock release across test_connection & concurrent init
# --------------------------------------------------------------------------- #


def test_pgvector_get_server_db_releases_lock_during_test_connection(monkeypatch):
    """PgVectorServerManager.get_server_db must not hold self.lock across
    OllamaEmbedder.test_connection(), so lookups of already-initialized servers
    proceed without blocking on network I/O."""
    entered_test_connection = threading.Event()
    release_test_connection = threading.Event()

    class _SlowEmbedder:
        def __init__(self, *args, **kwargs):
            pass

        def test_connection(self):
            entered_test_connection.set()
            release_test_connection.wait(timeout=5)
            return True

    monkeypatch.setenv("USE_OLLAMA_EMBEDDINGS", "true")
    monkeypatch.setenv("OLLAMA_URLS", "http://ollama.example.com:11434")
    monkeypatch.setattr("src.grugthink.embedders.OllamaEmbedder", _SlowEmbedder)

    mgr = pgvector_store.PgVectorServerManager("/data/lock-release/facts.db", load_embedder=True)
    existing_db = pgvector_store.PgVectorGrugDB(mgr.namespace, "existing-srv", None)
    mgr.server_dbs["existing-srv"] = existing_db

    new_db_holder = {}

    def _init_new_server():
        new_db_holder["db"] = mgr.get_server_db("new-srv")

    t1 = threading.Thread(target=_init_new_server, daemon=True)
    t1.start()
    assert entered_test_connection.wait(timeout=2), "test_connection was not entered"

    # While t1 is blocked in test_connection(), self.lock must be free and
    # looking up an already-initialized server must return immediately.
    existing_holder = {}

    def _lookup_existing():
        existing_holder["db"] = mgr.get_server_db("existing-srv")

    t2 = threading.Thread(target=_lookup_existing, daemon=True)
    t2.start()
    t2.join(timeout=1.0)
    try:
        assert not t2.is_alive(), "get_server_db held self.lock across test_connection"
        assert existing_holder["db"] is existing_db
    finally:
        release_test_connection.set()
        t1.join(timeout=2)

    assert new_db_holder["db"].embedder is not None


def test_pgvector_concurrent_get_embedder_waits_for_single_init_pass(monkeypatch):
    """Concurrent callers of _get_embedder() must wait for the single
    initialization pass instead of observing a premature None while
    test_connection() is still in flight."""
    entered_test_connection = threading.Event()
    release_test_connection = threading.Event()
    init_calls = []

    class _SlowEmbedder:
        def __init__(self, *args, **kwargs):
            init_calls.append(1)

        def test_connection(self):
            entered_test_connection.set()
            release_test_connection.wait(timeout=5)
            return True

    monkeypatch.setenv("USE_OLLAMA_EMBEDDINGS", "true")
    monkeypatch.setenv("OLLAMA_URLS", "http://ollama.example.com:11434")
    monkeypatch.setattr("src.grugthink.embedders.OllamaEmbedder", _SlowEmbedder)

    mgr = pgvector_store.PgVectorServerManager("/data/concurrent-embedder/facts.db", load_embedder=True)
    results = {}

    def _caller(name):
        results[name] = mgr._get_embedder()

    t1 = threading.Thread(target=_caller, args=("first",), daemon=True)
    t1.start()
    assert entered_test_connection.wait(timeout=2), "first caller did not enter test_connection"

    t2 = threading.Thread(target=_caller, args=("second",), daemon=True)
    t2.start()
    # Give t2 a moment to hit _get_embedder(); it must block, NOT return None.
    t2.join(timeout=0.15)
    try:
        assert t2.is_alive(), "second caller returned prematurely before test_connection finished"
        assert "second" not in results
    finally:
        release_test_connection.set()

    t1.join(timeout=2)
    t2.join(timeout=2)
    assert not t1.is_alive() and not t2.is_alive()
    assert len(init_calls) == 1
    assert results["first"] is not None
    assert results["second"] is results["first"]
