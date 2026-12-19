"""One Discord owner across replicas: lease SQL, the elector, fencing and forwarding.

Elector and forwarding tests use fakes and always run. Lease and fencing tests
need GRUGTHINK_TEST_DATABASE_URL and run against a real Postgres, because the
conditional upsert and the share lock are what a fake would get wrong.
"""

import asyncio
import logging
import os
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from src.grugthink.api.forwarding import FORWARDED_HEADER, LeaderForwarder, install
from src.grugthink.bot_manager import lifecycle
from src.grugthink.bot_manager.config_loader import sync_configs
from src.grugthink.leadership import FencedWrite, LeaderElector, Lease, LeaseStore
from src.grugthink.personality_engine import PostgresPersonalityStore
from src.grugthink.state_db import StateDB

TEST_DSN = os.environ.get("GRUGTHINK_TEST_DATABASE_URL", "")
_needs_db = pytest.mark.skipif(not TEST_DSN, reason="GRUGTHINK_TEST_DATABASE_URL unset - lease tests need Postgres")


@pytest.fixture
def db():
    state = StateDB(TEST_DSN)
    with state.connection() as conn:
        conn.execute("TRUNCATE grugthink_state_leader, grugthink_state_personalities")
    yield state
    state.close()


# --------------------------------------------------------------------------- #
# Lease SQL and fencing (real Postgres)
# --------------------------------------------------------------------------- #


@_needs_db
def test_a_live_lease_belongs_to_its_holder(db):
    store = LeaseStore(db)
    assert store.acquire("a", "http://a:8080", 30) == 1
    assert store.acquire("b", "http://b:8080", 30) is None
    assert store.acquire("a", "http://a:8080", 30) == 1
    lease = store.current()
    assert (lease.holder, lease.address, lease.generation, lease.live) == ("a", "http://a:8080", 1, True)


@_needs_db
def test_an_expired_lease_moves_with_a_higher_generation(db):
    store = LeaseStore(db)
    assert store.acquire("a", None, 0.2) == 1
    time.sleep(0.3)
    assert store.acquire("b", "http://b:8080", 30) == 2
    assert store.acquire("a", None, 30) is None
    assert store.current().holder == "b"


@_needs_db
def test_a_released_lease_is_taken_at_once(db):
    store = LeaseStore(db)
    store.acquire("a", None, 30)
    assert store.release("b") is False  # not the holder: no effect
    assert store.acquire("b", None, 30) is None
    assert store.release("a") is True
    assert store.release("a") is False  # already expired
    assert store.acquire("b", None, 30) == 2


@_needs_db
def test_a_fenced_write_from_the_old_generation_is_refused(db):
    leases = LeaseStore(db)
    assert leases.acquire("a", None, 0.2) == 1
    db.write_personality("bot-1", "srv-1", {"n": 1}, fence=("a", 1))
    time.sleep(0.3)
    assert leases.acquire("b", None, 30) == 2

    with pytest.raises(FencedWrite):
        db.write_personality("bot-1", "srv-1", {"n": 2}, fence=("a", 1))
    assert db.read_personalities("bot-1") == {"srv-1": {"n": 1}}

    db.write_personality("bot-1", "srv-1", {"n": 3}, fence=("b", 2))
    assert db.read_personalities("bot-1") == {"srv-1": {"n": 3}}


@_needs_db
def test_personality_store_refuses_writes_without_the_lease(db):
    store = PostgresPersonalityStore(db, "bot-1", fence=lambda: None)
    with pytest.raises(FencedWrite):
        store.save("srv-1", {"n": 1})
    assert db.read_personalities("bot-1") == {}


# --------------------------------------------------------------------------- #
# Elector (fake store, fake clock)
# --------------------------------------------------------------------------- #


class FakeLeaseStore:
    def __init__(self):
        self.holder = None
        self.generation = 0
        self.fail = False
        self.hang = 0.0
        self.released = []

    def acquire(self, holder, address, ttl):
        if self.hang:
            time.sleep(self.hang)
        if self.fail:
            raise ConnectionError("database away")
        if self.holder in (None, holder):
            if self.holder is None:
                self.generation += 1
            self.holder = holder
            return self.generation
        return None

    def release(self, holder):
        self.released.append(holder)
        if self.holder == holder:
            self.holder = None
            return True
        return False


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _elector(store, clock, events, **kw):
    async def elected():
        events.append("elected")

    async def demoted():
        events.append("demoted")

    params = {"ttl_seconds": 15, "renew_seconds": 2, "margin_seconds": 5, **kw}
    return LeaderElector(store, "me", "http://me:8080", elected, demoted, clock=clock, **params)


def test_elector_starts_bots_on_election_and_stops_them_when_the_lease_is_lost():
    async def scenario():
        store, clock, events = FakeLeaseStore(), Clock(), []
        elector = _elector(store, clock, events)
        await elector.step()
        await asyncio.sleep(0)
        assert elector.is_leader and elector.fence() == ("me", 1)
        assert events == ["elected"]

        store.holder = "other"  # taken over behind its back
        await elector.step()
        assert not elector.is_leader and elector.fence() is None
        assert events == ["elected", "demoted"]

    asyncio.run(scenario())


def test_failed_renewals_keep_the_bots_until_the_local_deadline_then_stop_them():
    async def scenario():
        store, clock, events = FakeLeaseStore(), Clock(), []
        elector = _elector(store, clock, events)
        await elector.step()
        await asyncio.sleep(0)

        store.fail = True
        clock.now += 9  # deadline is 15 - 5 = 10 s after the last renewal began
        await elector.step()
        assert elector.is_leader and events == ["elected"]

        clock.now += 1.5
        assert not elector.is_leader, "past the local deadline nothing may count as leader"
        await elector.step()
        assert events == ["elected", "demoted"]

    asyncio.run(scenario())


def test_a_hung_renewal_counts_as_a_failure():
    async def scenario():
        store, clock, events = FakeLeaseStore(), Clock(), []
        elector = _elector(store, clock, events, ttl_seconds=1.0, renew_seconds=0.1, margin_seconds=0.5)
        store.hang = 0.3
        await elector.step()
        assert not elector.is_leader and events == []

    asyncio.run(scenario())


def test_stop_demotes_then_releases_and_never_re_elects():
    async def scenario():
        store, clock, events = FakeLeaseStore(), Clock(), []
        elector = _elector(store, clock, events)
        await elector.step()
        await asyncio.sleep(0)
        await elector.stop()
        assert events == ["elected", "demoted"]
        assert store.released == ["me"] and store.holder is None

        await elector.step()
        assert not elector.is_leader and events == ["elected", "demoted"]

    asyncio.run(scenario())


def test_elector_rejects_a_margin_that_leaves_no_overlap_gap():
    with pytest.raises(ValueError):
        _elector(FakeLeaseStore(), Clock(), [], ttl_seconds=5, renew_seconds=2, margin_seconds=3)


# --------------------------------------------------------------------------- #
# Forwarding
# --------------------------------------------------------------------------- #


class _LeaseReader:
    def __init__(self, lease):
        self.lease = lease

    def current(self):
        return self.lease


def _app(forwarder):
    app = FastAPI()

    @app.get("/api/bots")
    async def bots():
        return {"served_by": "local"}

    @app.get("/api/health")
    async def health():
        return {"status": "ok"}

    install(app, forwarder)
    return app


def _forwarder(handler, leader=False, lease=Lease("leader-1", "http://leader:8080", 3, True)):
    elector = SimpleNamespace(holder="me", is_leader=leader)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return LeaderForwarder(elector, _LeaseReader(lease), client=client)


def test_a_standby_forwards_api_calls_to_the_lease_holder():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"served_by": "leader"}, headers={"set-cookie": "a=1"})

    client = TestClient(_app(_forwarder(handler)))
    response = client.get("/api/bots?verbose=1")
    assert response.json() == {"served_by": "leader"}
    assert str(seen[0].url) == "http://leader:8080/api/bots?verbose=1"
    assert seen[0].headers[FORWARDED_HEADER] == "me"
    assert response.headers["set-cookie"] == "a=1"


def test_a_standby_serves_locally_when_the_holder_does_not_answer():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    client = TestClient(_app(_forwarder(handler)))
    assert client.get("/api/bots").json() == {"served_by": "local"}


@pytest.mark.parametrize(
    ("path", "leader", "lease", "headers"),
    [
        ("/api/health", False, Lease("leader-1", "http://leader:8080", 3, True), {}),
        ("/api/bots", True, Lease("me", "http://me:8080", 3, True), {}),
        ("/api/bots", False, Lease("leader-1", "http://leader:8080", 3, False), {}),
        ("/api/bots", False, None, {}),
        ("/api/bots", False, Lease("leader-1", "http://leader:8080", 3, True), {FORWARDED_HEADER: "x"}),
    ],
    ids=["health-stays-local", "leader-serves", "expired-lease", "no-lease", "already-forwarded"],
)
def test_requests_that_stay_local(path, leader, lease, headers):
    def handler(request):
        raise AssertionError("must not forward")

    client = TestClient(_app(_forwarder(handler, leader=leader, lease=lease)))
    assert client.get(path, headers=headers).status_code == 200


# --------------------------------------------------------------------------- #
# Bot manager gates
# --------------------------------------------------------------------------- #


def test_a_standby_does_not_start_a_bot():
    instance = SimpleNamespace(
        runtime_status="stopped",
        config=SimpleNamespace(enabled=True, name="Grug", bot_id="bot-1"),
        logger=SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None),
    )
    manager = SimpleNamespace(bots={"bot-1": instance}, may_run_bots=lambda: False)
    assert asyncio.run(lifecycle.start_bot(manager, "bot-1")) is False
    assert instance.runtime_status == "stopped"


def test_sync_configs_follows_another_replicas_writes():
    import threading

    configs = {
        "bot-1": {"bot_id": "bot-1", "name": "Grug v2", "discord_token_id": "t-1"},
        "bot-3": {"bot_id": "bot-3", "name": "New", "discord_token_id": "t-3"},
    }
    old = SimpleNamespace(config=SimpleNamespace(name="Grug"), runtime_status="stopped")
    gone = SimpleNamespace(runtime_status="stopped")
    running_gone = SimpleNamespace(runtime_status="running")
    # Removed from the config while starting: its gateway task is already live.
    starting_gone = SimpleNamespace(runtime_status="starting", task=SimpleNamespace(done=lambda: False))
    manager = SimpleNamespace(
        config_manager=SimpleNamespace(list_bot_configs=lambda: configs),
        bots={"bot-1": old, "bot-2": gone, "bot-4": running_gone, "bot-5": starting_gone},
        _lock=threading.Lock(),
    )
    sync_configs(manager)
    assert set(manager.bots) == {"bot-1", "bot-3", "bot-4", "bot-5"}
    assert manager.bots["bot-1"].config.name == "Grug v2"


def test_giving_up_the_lease_closes_a_bot_cut_off_mid_start():
    from src.grugthink.bot_manager.manager import BotManager

    async def scenario():
        closed = []

        class _Client:
            async def close(self):
                closed.append(True)

        session = asyncio.create_task(asyncio.sleep(3600))
        instance = SimpleNamespace(
            runtime_status="starting",
            client=_Client(),
            task=session,
            last_heartbeat=None,
            config=SimpleNamespace(name="Grug"),
            logger=SimpleNamespace(info=lambda *a, **k: None, error=lambda *a, **k: None),
        )
        manager = BotManager.__new__(BotManager)
        manager.bots = {"bot-1": instance}
        manager._lock = __import__("threading").Lock()
        manager.running = True
        await manager.stop_all_bots()
        assert closed == [True]
        assert session.cancelled()
        assert instance.runtime_status == "stopped"

    asyncio.run(scenario())


def test_a_failed_bot_start_is_logged_and_the_demote_still_runs(caplog):
    async def scenario():
        store, clock, events = FakeLeaseStore(), Clock(), []

        async def elected():
            raise RuntimeError("token rejected")

        async def demoted():
            events.append("demoted")

        elector = LeaderElector(store, "me", "http://me:8080", elected, demoted, clock=clock)
        with caplog.at_level(logging.ERROR):
            await elector.step()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        assert any("Bot start failed" in r.getMessage() for r in caplog.records)
        store.holder = "other"
        await elector.step()
        assert events == ["demoted"]

    asyncio.run(scenario())


def test_stop_during_a_lost_lease_demote_stops_the_bots_once():
    async def scenario():
        store, clock, events = FakeLeaseStore(), Clock(), []
        gate = asyncio.Event()

        async def elected():
            pass

        async def demoted():
            events.append("demoted")
            await gate.wait()

        elector = LeaderElector(store, "me", "http://me:8080", elected, demoted, clock=clock)
        await elector.step()
        await asyncio.sleep(0)
        store.holder = "other"
        losing = asyncio.create_task(elector.step())
        await asyncio.sleep(0.01)
        stopping = asyncio.create_task(elector.stop())
        await asyncio.sleep(0.01)
        gate.set()
        await asyncio.gather(losing, stopping)
        assert events == ["demoted"]
        assert not elector.is_leader

    asyncio.run(scenario())


def test_a_post_that_falls_back_locally_keeps_its_body():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    app = FastAPI()

    @app.post("/api/echo")
    async def echo(request: Request):
        return {"body": (await request.body()).decode()}

    install(app, _forwarder(handler))
    response = TestClient(app).post("/api/echo", content=b'{"name": "Grug"}')
    assert response.json() == {"body": '{"name": "Grug"}'}
