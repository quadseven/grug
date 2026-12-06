"""grugthink state in Postgres: config document, personalities, chat frequencies, import.

Logic tests always run. Store tests need GRUGTHINK_TEST_DATABASE_URL (any
Postgres; these tables use no extension) and run against the real database,
because revision bumps, upserts and jsonb round trips are what a fake gets wrong.
"""

import json
import os
import sqlite3

import pytest
import yaml

from src.grugthink import state_db as state_db_module
from src.grugthink.config import watcher
from src.grugthink.config.manager import ConfigManager
from src.grugthink.config.store import FileConfigStore, PostgresConfigStore
from src.grugthink.personality_engine import PersonalityEngine, PostgresPersonalityStore
from src.grugthink.state_db import StateDB
from src.grugthink.state_import import StateImportError, import_legacy_state

TEST_DSN = os.environ.get("GRUGTHINK_TEST_DATABASE_URL", "")
_needs_db = pytest.mark.skipif(not TEST_DSN, reason="GRUGTHINK_TEST_DATABASE_URL unset - state tests need Postgres")


@pytest.fixture
def no_watch(monkeypatch):
    """Keep the revision poller from running as a thread; tests call check_once."""
    monkeypatch.setattr(watcher, "start_watching", lambda _cm: None)


@pytest.fixture
def db():
    state = StateDB(TEST_DSN)
    with state.connection() as conn:
        conn.execute("TRUNCATE grugthink_state_config, grugthink_state_personalities, grugthink_state_chat_frequencies")
    yield state
    state.close()


# --------------------------------------------------------------------------- #
# Logic tests (no database)
# --------------------------------------------------------------------------- #


def test_manager_uses_the_file_store_without_a_dsn(tmp_path, monkeypatch, no_watch):
    monkeypatch.delenv("GRUGTHINK_DATABASE_URL", raising=False)
    monkeypatch.delenv("GRUG_DATABASE_URL", raising=False)
    path = str(tmp_path / "cfg.yaml")
    manager = ConfigManager(path)
    assert isinstance(manager.store, FileConfigStore)
    assert manager.persists_personality_files is True
    assert os.path.exists(path)


def test_state_db_and_memory_backend_read_the_same_dsn(monkeypatch):
    from src.grugthink import pgvector_store

    monkeypatch.delenv("GRUGTHINK_DATABASE_URL", raising=False)
    monkeypatch.setenv("GRUG_DATABASE_URL", "postgresql://x/y")
    assert state_db_module.database_url() == pgvector_store._database_url() == "postgresql://x/y"
    assert state_db_module.state_db_enabled() is True


def test_default_state_db_is_none_without_a_dsn(monkeypatch):
    monkeypatch.delenv("GRUGTHINK_DATABASE_URL", raising=False)
    monkeypatch.delenv("GRUG_DATABASE_URL", raising=False)
    assert state_db_module.default_state_db() is None


class _FakeStore:
    """A revisioned store whose revision a test moves by hand."""

    def __init__(self):
        self.last_revision = 1
        self.current = 1
        self.loads = 0

    def revision(self):
        return self.current

    def load(self):
        self.loads += 1
        self.last_revision = self.current
        return {"version": "2.0", "rev": self.current}


def test_revision_poller_reloads_only_when_the_revision_moves():
    class _Manager:
        def __init__(self):
            self.store = _FakeStore()
            self.reloads = 0

        def _reload_config(self):
            self.reloads += 1
            self.store.load()

    manager = _Manager()
    poller = watcher.RevisionPoller(manager, interval=60)
    assert poller.check_once() is False
    manager.store.current = 2
    assert poller.check_once() is True
    assert poller.check_once() is False
    assert manager.reloads == 1


def test_revision_poller_survives_a_failed_check():
    class _Broken:
        last_revision = 1

        def revision(self):
            raise ConnectionError("database away")

    class _Manager:
        store = _Broken()

    assert watcher.RevisionPoller(_Manager(), interval=60).check_once() is False


# --------------------------------------------------------------------------- #
# Store tests (real Postgres)
# --------------------------------------------------------------------------- #


@_needs_db
def test_empty_database_gets_the_default_document(db, tmp_path, no_watch):
    manager = ConfigManager(str(tmp_path / "unused.yaml"), store=PostgresConfigStore(db))
    stored, revision = db.read_config()
    assert stored["version"] == "2.0"
    assert revision == 1
    assert manager.get_config("version") == "2.0"
    assert not (tmp_path / "unused.yaml").exists()


@_needs_db
def test_a_write_on_one_replica_reaches_another_through_the_revision(db, tmp_path, no_watch):
    first = ConfigManager(str(tmp_path / "a.yaml"), store=PostgresConfigStore(db))
    second = ConfigManager(str(tmp_path / "b.yaml"), store=PostgresConfigStore(StateDB(TEST_DSN)))
    assert isinstance(second.observer, watcher.RevisionPoller)

    first.add_bot_config({"bot_id": "bot-1", "name": "Grug", "discord_token_id": "t-1"})

    assert first.observer.check_once() is False, "a replica's own write must not reload it"
    assert second.get_bot_config("bot-1") is None
    assert second.observer.check_once() is True
    assert second.get_bot_config("bot-1")["name"] == "Grug"


@_needs_db
def test_database_config_keeps_personalities_inline_without_files(db, tmp_path, monkeypatch, no_watch):
    monkeypatch.setenv("GRUGBOT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("GRUGTHINK_PERSONALITIES_DIR", raising=False)
    manager = ConfigManager(str(tmp_path / "unused.yaml"), store=PostgresConfigStore(db))
    assert manager.persists_personality_files is False

    assert manager.add_personality("caveman2", {"name": "Caveman Two"}) is True

    assert not (tmp_path / "data" / "personalities").exists()
    assert db.read_config()[0]["personalities"]["caveman2"] == {"name": "Caveman Two"}
    assert manager.remove_personality("caveman2") is True
    assert "caveman2" not in db.read_config()[0]["personalities"]


@_needs_db
def test_personality_state_round_trips_through_postgres(db):
    first = PersonalityEngine(forced_personality="grug", store=PostgresPersonalityStore(db, "bot-1"))
    state = first.get_personality("srv-1")
    state.interaction_count = 7
    first._save_personality(state)

    second = PersonalityEngine(forced_personality="grug", store=PostgresPersonalityStore(db, "bot-1"))
    assert second.personalities["srv-1"].interaction_count == 7
    other_bot = PersonalityEngine(forced_personality="grug", store=PostgresPersonalityStore(db, "bot-2"))
    assert "srv-1" not in other_bot.personalities


@_needs_db
def test_chat_frequencies_replace_per_bot(db):
    db.write_chat_frequencies("bot-1", {"1": 10, "2": 20})
    db.write_chat_frequencies("bot-2", {"1": 5})
    db.write_chat_frequencies("bot-1", {"2": 30})
    assert db.read_chat_frequencies("bot-1") == {"2": 30}
    assert db.read_chat_frequencies("bot-2") == {"1": 5}


def _write_legacy_files(tmp_path):
    data_dir = tmp_path / "data"
    bot_dir = data_dir / "bot-1"
    bot_dir.mkdir(parents=True)
    config = {
        "version": "2.0",
        "api_keys": {"discord": {"tokens": [{"id": "t-1", "token": "placeholder", "added_at": 1.5}]}},
        "bot_configs": {"bot-1": {"bot_id": "bot-1", "name": "Grug", "discord_token_id": "t-1"}},
    }
    config_path = data_dir / "grugthink_config.yaml"
    config_path.write_text(yaml.safe_dump(config))
    engine = PersonalityEngine(db_path=str(bot_dir / "personalities.db"), forced_personality="grug")
    for server in ("srv-1", "srv-2"):
        state = engine.get_personality(server)
        state.interaction_count = 3
        engine._save_personality(state)
    (bot_dir / "chat_frequencies.json").write_text(json.dumps({"srv-1": 25}))
    (data_dir / "facts.db").write_text("")  # stray file beside the bot dirs
    return data_dir, config_path, config


@_needs_db
def test_import_copies_files_once_and_reads_them_back(db, tmp_path):
    data_dir, config_path, config = _write_legacy_files(tmp_path)

    report = import_legacy_state(db, str(data_dir), str(config_path))

    assert report.config_imported is True
    assert report.personality_bots == ["bot-1"] and report.personality_rows == 2
    assert report.chat_frequency_bots == ["bot-1"] and report.chat_frequency_rows == 1
    assert db.read_config()[0] == config
    assert set(db.read_personalities("bot-1")) == {"srv-1", "srv-2"}
    assert db.read_personalities("bot-1")["srv-1"]["interaction_count"] == 3
    assert db.read_chat_frequencies("bot-1") == {"srv-1": 25}

    # A second start finds the database populated and leaves it alone, even
    # when the old files still sit there with other content.
    config_path.write_text(yaml.safe_dump({"version": "stale"}))
    (data_dir / "bot-1" / "chat_frequencies.json").write_text(json.dumps({"srv-1": 99}))
    again = import_legacy_state(db, str(data_dir), str(config_path))
    assert again.config_imported is False
    assert again.personality_rows == 0 and again.chat_frequency_rows == 0
    assert db.read_config()[0] == config
    assert db.read_chat_frequencies("bot-1") == {"srv-1": 25}


@_needs_db
def test_import_with_no_files_does_nothing(db, tmp_path):
    report = import_legacy_state(db, str(tmp_path / "missing"), str(tmp_path / "missing" / "cfg.yaml"))
    assert report.config_imported is False
    assert db.read_config() is None


@_needs_db
def test_import_stops_on_a_read_back_mismatch(db, tmp_path, monkeypatch):
    data_dir, config_path, _ = _write_legacy_files(tmp_path)
    real_read = db.read_config
    calls = {"n": 0}

    def _read_config():
        calls["n"] += 1
        row = real_read()
        if row is not None:
            return {"version": "torn"}, row[1]
        return row

    monkeypatch.setattr(db, "read_config", _read_config)
    with pytest.raises(StateImportError):
        import_legacy_state(db, str(data_dir), str(config_path))


@_needs_db
def test_import_reads_sqlite_without_writing_it(db, tmp_path):
    data_dir, config_path, _ = _write_legacy_files(tmp_path)
    path = data_dir / "bot-1" / "personalities.db"
    before = path.read_bytes()
    import_legacy_state(db, str(data_dir), str(config_path))
    assert path.read_bytes() == before
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM personalities").fetchone()[0] == 2


def test_concurrent_writers_never_persist_an_older_snapshot_last(tmp_path, no_watch):
    import threading
    import time

    class _SlowFirstSave:
        last_revision = None

        def __init__(self):
            self.saved = []
            self.calls = 0

        def describe(self):
            return "slow"

        def load(self):
            return {"version": "2.0"}

        def revision(self):
            return None

        def save(self, data):
            self.calls += 1
            if self.calls == 1:
                time.sleep(0.3)
            self.saved.append(data)

    store = _SlowFirstSave()
    manager = ConfigManager(str(tmp_path / "unused.yaml"), store=store)
    first = threading.Thread(target=manager.set_config, args=("a", 1))
    first.start()
    time.sleep(0.05)
    manager.set_config("b", 2)
    first.join()
    assert store.saved[-1].get("a") == 1 and store.saved[-1].get("b") == 2


@_needs_db
def test_a_foreign_table_with_an_old_name_does_not_break_startup(tmp_path, no_watch):
    import psycopg

    with psycopg.connect(TEST_DSN) as conn:
        conn.execute("DROP TABLE IF EXISTS grugthink_config")
        conn.execute("CREATE TABLE grugthink_config (id integer PRIMARY KEY, settings text)")
    state = StateDB(TEST_DSN)
    try:
        with state.connection() as conn:
            conn.execute("TRUNCATE grugthink_state_config")
        manager = ConfigManager(str(tmp_path / "unused.yaml"), store=PostgresConfigStore(state))
        assert manager.get_config("version") == "2.0"
    finally:
        state.close()
        with psycopg.connect(TEST_DSN) as conn:
            conn.execute("DROP TABLE IF EXISTS grugthink_config")
