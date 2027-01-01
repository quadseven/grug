"""The drill's TCP proxy must not fail a connection on its own (#2260).

A cut the drill did not order looks like a fault of the worker under test.
"""
from __future__ import annotations

import socket
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rerun_worker_switchover_drill as drill  # noqa: E402

_connect = socket.create_connection


@pytest.fixture()
def line(monkeypatch):
    """A client and the server's end of one proxied connection. The proxy's
    connect timeout is cut short, so that idling past it takes no time."""
    monkeypatch.setattr(
        drill.socket, "create_connection",
        lambda address, timeout: _connect(address, timeout=min(timeout, 0.2)),
    )
    with socket.create_server(("127.0.0.1", 0)) as upstream:
        upstream.settimeout(5)
        with socket.create_server(("127.0.0.1", 0)) as free:
            port = free.getsockname()[1]
        proxy = drill.Proxy(port, upstream.getsockname()[1])
        with _connect(("127.0.0.1", port), timeout=5) as client:
            server, _ = upstream.accept()
            with server:
                server.settimeout(5)
                yield proxy, client, server
        proxy.close()


def test_an_idle_connection_outlives_the_connect_timeout(line):
    _proxy, client, server = line
    time.sleep(0.5)
    server.sendall(b"still here")
    assert client.recv(64) == b"still here"
    client.sendall(b"and here")
    assert server.recv(64) == b"and here"


def test_a_switch_cuts_the_live_connection(line):
    proxy, client, server = line
    client.sendall(b"up")
    assert server.recv(64) == b"up"
    assert proxy.switch(1) == 3
    assert client.recv(64) == b""
