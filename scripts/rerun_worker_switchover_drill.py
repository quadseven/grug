#!/usr/bin/env python3
"""Local Postgres switchover drill for the two job-row workers.

`--lane rerun` drills `RerunPgWorker` with `pg_rerun_job_store` (#2261),
`--lane fallback` drills `FallbackPgWorker` with `pg_fallback_job_store`
(#2260). Starts a Postgres primary and a streaming standby in a temporary
directory, runs the lane's real worker and store through a local TCP proxy,
and performs a switchover:

1. A job is held in its handler while the standby is promoted.
2. The old primary is restarted read-only and the proxy points at it until the
   worker has met ReadOnlySqlTransaction and gets itself fresh connections.
3. The proxy moves to the promoted primary and cuts the live sockets; once the
   held job's lease is renewed there, the handler finishes and every job
   completes once on the new primary.
4. A completion is committed and its connection cut before the answer arrives:
   the row is done, with one handler run, and no second one follows.
5. A completion is cut before its commit: the lease expires, the job is
   claimed again under a higher epoch, and it ends done once.

Requires Postgres binaries (`initdb`, `pg_ctl`, `pg_basebackup`) in `PG_BIN`
or on PATH, and `psycopg` with the pool extra. Prints one JSON summary and
exits non-zero when any assertion fails or no reconnect was logged.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "_shared"))
sys.path.insert(0, str(ROOT / "services" / "webhook"))

import psycopg  # noqa: E402

INSTALL_ID = 77
REPO = "example/repo"


@dataclass(frozen=True)
class Lane:
    """What differs between the two job tables and their workers."""

    table: str
    rows_sql: str
    worker_log: str
    reconnect_event: str
    complete_name: str
    load: Callable[[], tuple[Any, type, dict[str, Any]]]
    enqueue: Callable[[Any, str, int], bool]
    request_id: Callable[[str, int], str]


def _load_rerun() -> tuple[Any, type, dict[str, Any]]:
    from adapters import pg_rerun_job_store
    from pg_rerun_worker import RerunPgWorker

    return pg_rerun_job_store, RerunPgWorker, {"retry_seconds": 1}


def _load_fallback() -> tuple[Any, type, dict[str, Any]]:
    from adapters import pg_fallback_job_store
    from pg_fallback_worker import FallbackPgWorker

    return pg_fallback_job_store, FallbackPgWorker, {}


def _enqueue_rerun(store: Any, name: str, pr_number: int) -> bool:
    return store.enqueue_rerun_job(
        dedup_key=name, install_id=INSTALL_ID, repo=REPO, pr_number=pr_number,
        kind="review", persona="elder", payload={"job": name},
        snapshot_order=1, coalesce_key="review:elder",
    )


def _enqueue_fallback(store: Any, name: str, pr_number: int) -> bool:
    return store.enqueue_fallback_job(
        install_id=INSTALL_ID, repo=REPO, pr_number=pr_number, head_sha=name,
        payload={"job": name},
    )


LANES = {
    "rerun": Lane(
        table="grug_rerun_job",
        rows_sql="SELECT request_id, state, attempts, lease_epoch, result, "
                 "lease_expires_at "
                 "FROM grug_rerun_job WHERE install_id = %s",
        worker_log="grug.webhook.pg_rerun_worker",
        reconnect_event="elder_rerun_pg_reconnecting",
        complete_name="complete_rerun_job",
        load=_load_rerun,
        enqueue=_enqueue_rerun,
        request_id=lambda name, _pr: name,
    ),
    "fallback": Lane(
        table="grug_fallback_job",
        rows_sql="SELECT request_id, state, attempts, lease_epoch, result, "
                 "lease_expires_at "
                 "FROM grug_fallback_job WHERE install_id = %s",
        worker_log="grug.webhook.pg_fallback_worker",
        reconnect_event="elder_fallback_pg_reconnecting",
        complete_name="complete_fallback_job",
        load=_load_fallback,
        enqueue=_enqueue_fallback,
        request_id=lambda name, pr: f"{INSTALL_ID}:{REPO}:{pr}:{name}",
    ),
}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Proxy:
    """TCP forwarder that can switch target ports, cut live sockets, or cut a
    connection at its COMMIT packet for a requested mode."""

    def __init__(self, listen_port: int, target_port: int) -> None:
        self.listen_port = listen_port
        self.target_port = target_port
        self._lock = threading.Lock()
        self._socks: list[socket.socket] = []
        self._stop = threading.Event()
        self._arm_mode: str | None = None
        self.arm_log: list[str] = []
        self._listen = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listen.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listen.bind(("127.0.0.1", listen_port))
        self._listen.listen(64)
        self._listen.settimeout(0.2)
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._listen.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with self._lock:
                self._socks.append(client)
            threading.Thread(
                target=self._serve, args=(client,), daemon=True,
            ).start()

    def arm_commit_cut(self, mode: str) -> None:
        with self._lock:
            self._arm_mode = mode

    def _consume_arm(self) -> str | None:
        with self._lock:
            mode = self._arm_mode
            self._arm_mode = None
            if mode:
                self.arm_log.append(mode)
            return mode

    @staticmethod
    def _close_pair(first: socket.socket, second: socket.socket) -> None:
        for sock in (first, second):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def _serve(self, client: socket.socket) -> None:
        try:
            server = socket.create_connection(
                ("127.0.0.1", self.target_port), timeout=2)
        except OSError:
            client.close()
            return
        # The timeout is for connecting only: kept, it cuts an idle connection.
        server.settimeout(None)
        with self._lock:
            self._socks.extend([client, server])
        drop_answers = {"drop": False}
        first = threading.Thread(
            target=self._pipe_to_server,
            args=(client, server, drop_answers), daemon=True)
        second = threading.Thread(
            target=self._pipe_to_client,
            args=(server, client, drop_answers), daemon=True)
        first.start()
        second.start()
        first.join()
        second.join()
        for sock in (client, server):
            try:
                sock.close()
            except OSError:
                pass

    def _pipe_to_server(
        self, client: socket.socket, server: socket.socket,
        drop_answers: dict[str, bool],
    ) -> None:
        try:
            while True:
                data = client.recv(65536)
                if not data:
                    break
                if b"COMMIT" in data:
                    mode = self._consume_arm()
                    if mode == "cut_before_commit":
                        self._close_pair(client, server)
                        return
                    if mode == "commit_then_cut":
                        drop_answers["drop"] = True
                        server.sendall(data)
                        time.sleep(0.15)
                        self._close_pair(client, server)
                        return
                server.sendall(data)
        except OSError:
            pass
        finally:
            try:
                server.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    @staticmethod
    def _pipe_to_client(
        server: socket.socket, client: socket.socket,
        drop_answers: dict[str, bool],
    ) -> None:
        try:
            while True:
                data = server.recv(65536)
                if not data:
                    break
                if not drop_answers["drop"]:
                    client.sendall(data)
        except OSError:
            pass
        finally:
            try:
                client.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def switch(self, target_port: int) -> int:
        with self._lock:
            self.target_port = target_port
            socks = list(self._socks)
            self._socks.clear()
        for sock in socks:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        return len(socks)

    def close(self) -> None:
        self._stop.set()
        try:
            self._listen.close()
        except OSError:
            pass

class ReconnectLogs(logging.Handler):
    def __init__(self, event: str) -> None:
        super().__init__()
        self.event = event
        self.events: list[tuple[str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if message == self.event:
            self.events.append((message, str(getattr(record, "kind", ""))))


class Drill:
    def __init__(self, lane: Lane, pg_bin: Path, work: Path) -> None:
        self.lane = lane
        # Stored request id -> the drill's own short job name.
        self.names: dict[str, str] = {}
        self.pg_bin = pg_bin
        self.work = work
        self.primary_dir = work / "primary"
        self.standby_dir = work / "standby"
        self.primary_port = _free_port()
        self.standby_port = _free_port()
        self.proxy_port = _free_port()
        self.proxy: Proxy | None = None
        self.reconnect = ReconnectLogs(lane.reconnect_event)
        self.switchover_reconnects = 0
        self.switchover_reconnect_kinds: Counter[str] = Counter()
        logging.getLogger(lane.worker_log).addHandler(self.reconnect)
        logging.getLogger(lane.worker_log).setLevel(logging.WARNING)

    def _run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(self.pg_bin / args[0]), *args[1:]],
            check=True, capture_output=True, text=True,
        )

    def _sql(self, port: int, query: str, params: tuple = ()) -> list[tuple]:
        with psycopg.connect(
            f"postgresql://postgres@127.0.0.1:{port}/grug_test",
            autocommit=True, connect_timeout=2,
        ) as conn:
            cur = conn.execute(query, params)
            return cur.fetchall() if cur.description else []

    def _wait(self, predicate, timeout: float, what: str) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if predicate():
                    return
            except psycopg.Error:
                pass
            time.sleep(0.05)
        raise SystemExit(f"timeout waiting for {what}")

    def start(self) -> None:
        self.primary_dir.mkdir()
        self._run("initdb", "-D", str(self.primary_dir), "-U", "postgres",
                  "--auth=trust", "--no-locale", "-E", "UTF8")
        with (self.primary_dir / "postgresql.conf").open("a") as conf:
            conf.write(
                f"port = {self.primary_port}\n"
                "listen_addresses = '127.0.0.1'\n"
                f"unix_socket_directories = '{self.work}'\n"
                "wal_level = replica\n"
                "max_wal_senders = 5\n"
                "hot_standby = on\n"
            )
        self._start_cluster(self.primary_dir)
        self._run("createdb", "-h", "127.0.0.1", "-p", str(self.primary_port),
                  "-U", "postgres", "grug_test")
        self._run("pg_basebackup", "-h", "127.0.0.1", "-p",
                  str(self.primary_port), "-U", "postgres",
                  "-D", str(self.standby_dir), "-R", "-X", "stream",
                  "-c", "fast")
        with (self.standby_dir / "postgresql.auto.conf").open("a") as conf:
            conf.write(f"\nport = {self.standby_port}\n")
        self._start_cluster(self.standby_dir)
        self._wait(
            lambda: self._sql(self.standby_port,
                              "SELECT pg_is_in_recovery()")[0][0],
            10.0, "standby recovery",
        )

    def _start_cluster(self, data_dir: Path, *options: str) -> None:
        args = ["pg_ctl", "-D", str(data_dir), "-l", str(data_dir / "server.log")]
        if options:
            args += ["-o", " ".join(options)]
        args.append("start")
        self._run(*args)

    def _stop_cluster(self, data_dir: Path, mode: str = "fast") -> None:
        subprocess.run(
            [str(self.pg_bin / "pg_ctl"), "-D", str(data_dir), "-m", mode,
             "stop"],
            check=False, capture_output=True, text=True,
        )

    def stop(self) -> None:
        if self.proxy is not None:
            self.proxy.close()
        self._stop_cluster(self.primary_dir)
        self._stop_cluster(self.standby_dir)

    def _enqueue(self, store: Any, name: str, pr_number: int) -> None:
        self.names[self.lane.request_id(name, pr_number)] = name
        assert self.lane.enqueue(store, name, pr_number)

    def _stored(self) -> list[tuple]:
        return self._sql(self.standby_port, self.lane.rows_sql, (INSTALL_ID,))

    def _rows(self) -> dict[str, tuple[str, int, int]]:
        """Every job's (state, attempts, lease_epoch) on the new primary."""
        return {self.names[row[0]]: tuple(row[1:4]) for row in self._stored()}

    def _results(self) -> dict[str, Any]:
        """Every job's stored result on the new primary."""
        return {self.names[row[0]]: row[4] for row in self._stored()}

    def _lease(self, name: str) -> Any:
        """When the named job's lease ends, on the new primary."""
        return {self.names[row[0]]: row[5] for row in self._stored()}[name]

    def _wait_replay(self) -> None:
        lsn = self._sql(
            self.primary_port, "SELECT pg_current_wal_lsn()::text")[0][0]
        self._wait(
            lambda: self._sql(
                self.standby_port,
                "SELECT pg_last_wal_replay_lsn() >= %s::pg_lsn", (lsn,),
            )[0][0],
            10.0, "standby replay",
        )

    def _switchover(self, release: threading.Event, expected_jobs: int) -> tuple[int, int]:
        self._run("pg_ctl", "-D", str(self.standby_dir), "promote")
        self._wait(
            lambda: self._sql(
                self.standby_port, "SELECT NOT pg_is_in_recovery()")[0][0],
            15.0, "standby promotion",
        )
        self._stop_cluster(self.primary_dir)
        self._start_cluster(
            self.primary_dir, "-c", "default_transaction_read_only=on")
        cut_read_only = self.proxy.switch(self.primary_port)
        self._wait(
            lambda: any(kind == "ReadOnlySqlTransaction"
                        for _message, kind in self.reconnect.events),
            45.0, "worker met the read-only server",
        )
        lease_before = self._lease("switch-1")
        cut_new_primary = self.proxy.switch(self.standby_port)
        self._stop_cluster(self.primary_dir)
        # The job is let go only when its lease was renewed over a fresh
        # connection. The pool pauses a caller that was handed dead ones, for
        # at most its timeout of 30 s.
        self._wait(
            lambda: self._lease("switch-1") > lease_before,
            45.0, "held lease renewed on the new primary",
        )
        release.set()
        self._wait(
            lambda: [state for state, _, _ in self._rows().values()]
            == ["done"] * expected_jobs,
            45.0, "switchover jobs done",
        )
        reconnects = [kind for _message, kind in self.reconnect.events]
        self.switchover_reconnects = len(reconnects)
        self.switchover_reconnect_kinds = Counter(reconnects)
        return cut_read_only, cut_new_primary

    def _case_commit_lost(
        self, store, complete_modes: dict[str, str],
    ) -> None:
        complete_modes["commit-lost-1"] = "commit_then_cut"
        self._enqueue(store, "commit-lost-1", 51)
        self._wait(
            lambda: self._rows().get("commit-lost-1") == ("done", 1, 1),
            10.0, "committed-then-cut row done",
        )
        time.sleep(0.4)

    def _case_commit_cut(self, store, complete_modes: dict[str, str]) -> None:
        complete_modes["commit-cut-1"] = "cut_before_commit"
        self._enqueue(store, "commit-cut-1", 52)
        self._wait(
            lambda: self._rows().get("commit-cut-1") == ("leased", 1, 1),
            10.0, "cut-before-commit first lease",
        )
        self._wait(
            lambda: self._rows().get("commit-cut-1") == ("done", 2, 2),
            20.0, "cut-before-commit row done on attempt 2",
        )
        time.sleep(0.4)

    def _summary(
        self,
        *,
        cut_read_only: int,
        cut_new_primary: int,
        handler_runs: Counter[str],
        complete_attempts: Counter[str],
        accepted: Counter[str],
        rows: dict[str, tuple[str, int]],
    ) -> dict:
        summary = {
            "table": self.lane.table,
            "jobs_enqueued": 6,
            "cut_read_only_sockets": cut_read_only,
            "cut_new_primary_sockets": cut_new_primary,
            "reconnect_events": self.switchover_reconnects,
            "reconnect_log": dict(self.switchover_reconnect_kinds),
            "arm_log": list(self.proxy.arm_log),
            "handler_runs": dict(handler_runs),
            "complete_attempts": dict(complete_attempts),
            "accepted_completions": dict(accepted),
            "rows": {rid: {"state": state, "attempts": attempts}
                     for rid, (state, attempts) in rows.items()},
        }
        print(json.dumps(summary, indent=2))
        return summary

    def _verify(
        self,
        *,
        summary: dict,
        handler_runs: Counter[str],
        complete_attempts: Counter[str],
        accepted: Counter[str],
        rows: dict[str, tuple[str, int]],
    ) -> None:
        switch_jobs = [f"switch-{n}" for n in range(1, 5)]
        assert summary["reconnect_events"] >= 1, "no reconnect was logged"
        assert "ReadOnlySqlTransaction" in summary["reconnect_log"]
        assert sorted(summary["arm_log"]) == [
            "commit_then_cut", "cut_before_commit",
        ]
        for request_id in switch_jobs:
            assert rows[request_id] == ("done", 1)
            assert handler_runs[request_id] == 1
            assert accepted[request_id] == 1
        assert rows["commit-lost-1"] == ("done", 1)
        assert handler_runs["commit-lost-1"] == 1
        # Committed, but the answer never reached the worker.
        assert accepted["commit-lost-1"] == 0
        assert complete_attempts["commit-lost-1"] == 1
        assert rows["commit-cut-1"] == ("done", 2)
        assert handler_runs["commit-cut-1"] == 2
        assert accepted["commit-cut-1"] == 1

    def run(self) -> dict:
        self.start()
        self.proxy = Proxy(self.proxy_port, self.primary_port)
        os.environ["GRUG_DATABASE_URL"] = (
            f"postgresql://postgres@127.0.0.1:{self.proxy_port}/grug_test"
        )
        from adapters import pg_base

        store, worker_class, worker_options = self.lane.load()

        accepted: Counter[str] = Counter()
        complete_attempts: Counter[str] = Counter()
        base_complete = getattr(store, self.lane.complete_name)
        complete_modes: dict[str, str] = {}

        def tracked_complete(request_id, **kwargs):
            name = self.names[request_id]
            complete_attempts[name] += 1
            mode = complete_modes.pop(name, "")
            if mode:
                self.proxy.arm_commit_cut(mode)
            ok = base_complete(request_id, **kwargs)
            if ok:
                accepted[name] += 1
            return ok

        setattr(store, self.lane.complete_name, tracked_complete)

        switch_jobs = [f"switch-{n}" for n in range(1, 5)]
        for n, request_id in enumerate(switch_jobs, start=1):
            self._enqueue(store, request_id, 40 + n)
        self._wait_replay()

        handler_runs: Counter[str] = Counter()
        claimed = threading.Event()
        release = threading.Event()

        def handler(job):
            name = self.names[job.request_id]
            handler_runs[name] += 1
            if name == "switch-1":
                claimed.set()
                release.wait(timeout=110)
            return {"job": name, "ran": handler_runs[name]}

        stop = threading.Event()
        worker = worker_class(
            owner="drill-worker",
            handler=handler,
            lease_seconds=120,  # outlives the whole switchover
            heartbeat_interval_seconds=0.15,
            poll_interval_seconds=0.05,
            **worker_options,
        )
        worker_thread = threading.Thread(
            target=worker.run_forever, args=(stop,), daemon=True)
        worker_thread.start()
        assert claimed.wait(timeout=10), "worker never claimed switch-1"
        # A claim the standby never saw would rightly run again there.
        self._wait_replay()

        cut_read_only, cut_new_primary = self._switchover(release, len(switch_jobs))
        worker.lease_seconds = 4  # the cut completion waits for it to end
        self._case_commit_lost(store, complete_modes)
        self._case_commit_cut(store, complete_modes)
        stop.set()
        worker_thread.join(timeout=10)
        pg_base.reset_pool_for_tests()

        rows = {name: (state, attempts)
                for name, (state, attempts, _) in sorted(self._rows().items())}
        summary = self._summary(
            cut_read_only=cut_read_only,
            cut_new_primary=cut_new_primary,
            handler_runs=handler_runs,
            complete_attempts=complete_attempts,
            accepted=accepted,
            rows=rows,
        )
        # Each handler result names its run, so a lost or older one shows.
        assert self._results() == {
            name: {"job": name, "ran": runs} for name, runs in handler_runs.items()
        }, self._results()
        self._verify(
            summary=summary,
            handler_runs=handler_runs,
            complete_attempts=complete_attempts,
            accepted=accepted,
            rows=rows,
        )
        return summary

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--lane", choices=sorted(LANES), required=True)
    parser.add_argument("--pg-bin", default=os.environ.get("PG_BIN", ""))
    args = parser.parse_args()
    pg_bin = Path(args.pg_bin) if args.pg_bin else Path(
        shutil.which("pg_ctl") or "").parent
    if not (pg_bin / "initdb").is_file():
        raise SystemExit("set PG_BIN to the Postgres bin directory")
    work = Path(tempfile.mkdtemp(prefix=f"{args.lane}-switchover-drill-"))
    drill = Drill(LANES[args.lane], pg_bin, work)
    try:
        drill.run()
    finally:
        drill.stop()
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
