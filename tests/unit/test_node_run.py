"""The node runtime: its workers, its server and its shutdown (audit D-13).

``serve``/``stop`` are the supervisor that used to live inside ``sccp node run``
with ``# pragma: no cover`` on both thread bodies. These tests start the real
runtime -- a real uvicorn server on an ephemeral port, and real worker threads --
so the concurrency and the teardown are exercised rather than mocked.
"""

from __future__ import annotations

import socket
import threading
import time
from typing import Any

import httpx
import pytest

from sccp.errors import SccpError
from sccp.node.run import MinerOptions, NodeRuntime
from support import open_test_node


def _wait_for(predicate: Any, *, timeout: float = 10.0) -> Any:
    """Poll ``predicate`` until it returns something truthy, or fail."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("timed out waiting for the runtime")


def _closed(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(0.2)
        return probe.connect_ex(("127.0.0.1", port)) != 0


def test_serve_starts_and_stops_its_workers() -> None:
    """Serve, answer ``/v1/status``, stop, and leave nothing running.

    That single path covers the class of shutdown bug the audit names: a worker
    still reading storage after uvicorn returned, or a port still bound because
    the server was never told to exit.
    """
    messages: list[str] = []
    runtime = NodeRuntime(
        open_test_node(),
        host="127.0.0.1",
        port=0,
        miner=MinerOptions(
            address="sccpt1qyldp0gjpp2rj9c4hjtpygttkyceufmjnse3ncgu8w9ng4759xqmjsy30hw"
        ),
        notify=messages.append,
    )
    serving = threading.Thread(target=runtime.serve, name="runtime", daemon=True)
    serving.start()
    try:
        port = _wait_for(runtime.bound_port)
        with httpx.Client(timeout=5.0) as client:
            status = client.get(f"http://127.0.0.1:{port}/v1/status")
        assert status.status_code == 200
        assert status.json()["network"] == "devnet"
        # The worker started by ``serve`` is running and named for an operator.
        assert any(thread.name == "sccp-node-miner" for thread in threading.enumerate())
        assert any("mining proof blocks" in message for message in messages)
    finally:
        runtime.stop()
        serving.join(timeout=10)
    assert not serving.is_alive()
    assert _closed(port)
    assert not [
        thread
        for thread in threading.enumerate()
        if thread.name.startswith("sccp-") and thread.is_alive()
    ]


def test_a_worker_that_fails_is_reported_and_the_loop_survives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing pull is an operator message, not a dead thread.

    ``sync_peers`` already swallows a peer that is simply down; this is the path
    where the pull itself raises, which must not take the replication loop with
    it -- the node still has to catch up when the peer recovers.
    """
    calls: list[tuple[str, ...]] = []

    def failing(service: Any, urls: Any) -> Any:
        calls.append(tuple(urls))
        raise SccpError("peer exploded")

    monkeypatch.setattr("sccp.node.run.sync_peers", failing)
    messages: list[str] = []
    runtime = NodeRuntime(
        open_test_node(),
        peers=("http://127.0.0.1:1",),
        peer_poll_seconds=0.01,
        notify=messages.append,
    )
    with runtime:
        _wait_for(lambda: len(calls) >= 2)
    assert len(calls) >= 2, "the loop kept polling after the failure"
    assert any("peer sync failed: peer exploded" in message for message in messages)
    assert not [
        thread
        for thread in threading.enumerate()
        if thread.name == "sccp-peer-sync" and thread.is_alive()
    ]
