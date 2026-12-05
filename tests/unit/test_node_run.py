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
from pathlib import Path
from typing import Any

import httpx
import pytest

from sccp.chain.storage import Storage
from sccp.config import DEVNET
from sccp.errors import SccpError
from sccp.node.miner import NodeMiner
from sccp.node.run import MinerOptions, NodeRuntime
from sccp.node.service import NodeService
from support import open_test_node

MINER_ADDRESS = "sccpt1qyldp0gjpp2rj9c4hjtpygttkyceufmjnse3ncgu8w9ng4759xqmjsy30hw"
"""A devnet address the runtime can mine with; not a genesis validator."""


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


def test_stop_snapshots_the_tip_so_a_restart_does_not_replay_the_chain() -> None:
    """A stop leaves a state snapshot at the tip, not the one from genesis.

    ``_persist`` snapshots every ``snapshot_interval`` blocks, and on a stalled or
    young testnet that interval is longer than the chain: ``chain.sqlite`` then
    holds no snapshot but genesis, so every start replays every block. That
    replay is a full core for as long as it takes, which is the window in which a
    supervisor that restarted the node for being unresponsive sees it fail to
    answer again.
    """
    storage = Storage(":memory:")
    service = NodeService.open(DEVNET, storage=storage)
    miner = NodeMiner(service, MINER_ADDRESS)
    assert miner.mine_once() is not None
    height = service.height
    assert height not in storage.snapshot_heights()
    messages: list[str] = []
    try:
        NodeRuntime(service, notify=messages.append).stop()
        assert height in storage.snapshot_heights()
        assert any(f"state snapshot at height {height}" in message for message in messages)
    finally:
        storage.close()


def test_close_snapshots_the_tip_before_it_releases_the_storage(tmp_path: Path) -> None:
    """The lifespan closes the service, so the snapshot has to happen inside it.

    uvicorn shuts the app's lifespan down before the supervisor's ``stop`` runs,
    so a snapshot taken by ``stop`` alone finds a closed database -- and the
    ``ProgrammingError`` it raises is not an ``SccpError``, so it escapes and
    takes ``Storage.close`` with it. Writing the snapshot in ``close``, before
    the handle goes, puts it on every teardown path: the container stop, the
    Ctrl-C, and an embedder that never calls ``stop`` at all.
    """
    path = tmp_path / "chain.sqlite"
    service = NodeService.open(DEVNET, storage=Storage(path))
    assert NodeMiner(service, MINER_ADDRESS).mine_once() is not None
    height = service.height
    service.close()
    assert service.storage is None
    service.close()  # idempotent: a second teardown path must not raise
    reopened = Storage(path)
    try:
        assert height in reopened.snapshot_heights()
    finally:
        reopened.close()


def test_the_serving_server_does_not_re_raise_the_signal_that_stopped_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A signalled server must return to ``serve``, not kill the interpreter.

    ``uvicorn.Server.capture_signals`` finishes its graceful shutdown and then
    re-raises the signal it handled, with the original handler restored. That
    ends the process inside ``server.run()``, so ``serve``'s ``finally`` -- the
    worker joins, the ``Storage.close`` and the tip snapshot -- never runs. A
    supervisor's restart and ``docker stop`` are both SIGTERM, which made the
    snapshot the thing that keeps a restart cheap the one thing a restarted node
    never wrote; the runtime therefore installs uvicorn's handler itself.
    """
    import signal

    import uvicorn

    from sccp.node.run import _signal_safe_server

    server = _signal_safe_server(uvicorn.Config(lambda scope, receive, send: None))
    raised: list[int] = []
    monkeypatch.setattr(signal, "raise_signal", raised.append)
    with server.capture_signals():
        server.handle_exit(signal.SIGTERM, None)
    assert server.should_exit
    assert raised == []


def test_serve_bounds_the_graceful_shutdown_so_a_stalled_client_cannot_pin_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server must give up draining after a bounded wait.

    uvicorn drains connections with no deadline by default, so one client that
    opened a connection and stopped reading -- a relay mid-retry, a peer on a
    stalled TCP window -- keeps the process alive after the stop. A container
    supervisor reads that as a node refusing to stop, waits out its grace period
    and force-kills it, so every restart spends that whole period serving
    nothing. The bound is what turns the stop into a restart.
    """
    import uvicorn

    from sccp.node import run as node_run

    configured: list[dict[str, Any]] = []
    real_config = uvicorn.Config

    class Config(real_config):  # type: ignore[misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            configured.append(kwargs)
            super().__init__(*args, **kwargs)

    class Server:
        should_exit = False

        def run(self) -> None:
            return

    monkeypatch.setattr(uvicorn, "Config", Config)
    monkeypatch.setattr(node_run, "_signal_safe_server", lambda config: Server())
    service = NodeService.open(DEVNET)
    try:
        NodeRuntime(service).serve()
    finally:
        service.close()
    assert configured and configured[0]["timeout_graceful_shutdown"] == (
        node_run.SHUTDOWN_TIMEOUT_SECONDS
    )
    assert node_run.SHUTDOWN_TIMEOUT_SECONDS > 0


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
