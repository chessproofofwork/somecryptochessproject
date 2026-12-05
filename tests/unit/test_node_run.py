"""The node runtime: its workers, its server and its shutdown (audit D-13).

``serve``/``stop`` are the supervisor that used to live inside ``sccp node run``
with ``# pragma: no cover`` on both thread bodies. These tests start the real
runtime -- a real uvicorn server on an ephemeral port, and real worker threads --
so the concurrency and the teardown are exercised rather than mocked. One of
them goes one level further out and runs the CLI as a separate process, because
the bug it pins lives between ``uvicorn`` and the interpreter: no in-process
test can see a signal re-raised past ``server.run()``.
"""

from __future__ import annotations

import contextlib
import os
import signal
import socket
import sqlite3
import subprocess
import sys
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

REPO_ROOT = Path(__file__).resolve().parents[2]
"""The checkout the child process imports ``sccp`` from."""

GENESIS_DIR = REPO_ROOT / "genesis"
"""Where the shipped genesis documents live; the child is pointed at it."""

CLI_AS_A_PROCESS = (
    "import runpy; runpy.run_module('sccp.cli', run_name='__main__', alter_sys=True)"
)
"""The console script's own entry, as a ``-c`` program.

``runpy`` with ``alter_sys`` rewrites ``sys.argv[0]`` and leaves the rest, so
``python -c <this> --data-dir … node run …`` parses exactly like ``sccp`` does.
"""


def _stored_height(path: Path) -> int:
    """The height another process has committed to ``path``, or ``0``.

    The node holds the database open for as long as it serves, so the only way to
    see progress from outside is a second connection. Every failure means "not
    yet" rather than "broken": the file appears when the node initialises its
    schema, and a read that lands mid-write waits ``timeout`` and retries.
    """
    if not path.exists():
        return 0
    try:
        with contextlib.closing(sqlite3.connect(path, timeout=2.0)) as connection:
            row = connection.execute("SELECT value FROM meta WHERE key = 'height'").fetchone()
    except sqlite3.Error:
        return 0
    return int(row[0]) if row else 0


def _snapshot_heights(path: Path) -> list[int]:
    """The snapshot heights in a database no process is holding any more."""
    storage = Storage(path)
    try:
        return storage.snapshot_heights()
    finally:
        storage.close()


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


def test_close_survives_a_volume_that_refuses_the_snapshot(tmp_path: Path) -> None:
    """A read-only or full volume must not turn a shutdown into an exception.

    ``persist_snapshot`` writes a cache, and SQLite answering a write with
    ``SQLITE_READONLY`` / ``SQLITE_FULL`` is a ``sqlite3.Error``, not an
    ``SccpError``: a guard that catches only the latter lets the shutdown raise
    out of ``close`` and the storage handle stays open. That is the worst of
    both -- no snapshot *and* no teardown -- on exactly the host that is out of
    disk and being restarted.
    """
    path = tmp_path / "chain.sqlite"
    service = NodeService.open(DEVNET, storage=Storage(path))
    assert NodeMiner(service, MINER_ADDRESS).mine_once() is not None
    storage = service.storage
    assert storage is not None
    storage._connection.execute("PRAGMA query_only=ON")
    service.close()
    assert service.storage is None
    reopened = Storage(path)
    try:
        assert reopened.tip_hash() is not None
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
    import uvicorn

    from sccp.node.server import signal_safe_server

    server = signal_safe_server(uvicorn.Config(lambda scope, receive, send: None))
    raised: list[int] = []
    monkeypatch.setattr(signal, "raise_signal", raised.append)
    with server.capture_signals():
        server.handle_exit(signal.SIGTERM, None)
    assert server.should_exit
    assert raised == []


def test_a_supervised_process_leaves_its_tip_on_disk_and_exits_cleanly(
    tmp_path: Path,
) -> None:
    """The whole stop path in a real process: SIGTERM in, snapshot out, exit 0.

    The tests above drive ``serve``/``stop`` in-process, which cannot see the bug
    they are about: a signal re-raised past ``server.run()`` kills the
    interpreter, and an in-process caller never gets killed. So this runs the CLI
    the way a supervisor does -- a separate process, a real SIGTERM once it has
    mined -- and reads the result from outside: the exit status, the log, and the
    database.

    The exit status is the assertion that pins the re-raise. A killed
    interpreter ends at 143 (128 + SIGTERM) and never returns from
    ``server.run()``, so ``finally`` -- the worker joins, ``stop``, the storage
    teardown -- is skipped; with the stock ``uvicorn.Server`` restored under
    ``signal_safe_server`` this process ends at 143. A snapshot at the tip is
    asserted too: it is what makes the restart after a stop cheap, and it must
    survive the *combination* of the lifespan closing storage and ``stop``
    running afterwards.
    """
    data = tmp_path / "data"
    data.mkdir()
    log_path = tmp_path / "node.log"
    database = data / "chain.sqlite"
    with log_path.open("wb") as sink:
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                CLI_AS_A_PROCESS,
                "--data-dir",
                str(data),
                "node",
                "run",
                "--network",
                "devnet",
                "--host",
                "127.0.0.1",
                "--port",
                "0",
                "--mine",
                "--miner-address",
                MINER_ADDRESS,
                "--mine-poll-seconds",
                "0.2",
                "--no-faucet",
            ],
            cwd=REPO_ROOT,
            env={**os.environ, "SCCP_GENESIS_DIR": str(GENESIS_DIR)},
            stdout=sink,
            stderr=subprocess.STDOUT,
        )
        try:
            try:
                _wait_for(lambda: _stored_height(database) or None, timeout=60.0)
            except AssertionError:
                # The log is the only record of why it never mined; show it.
                raise AssertionError(
                    log_path.read_text(encoding="utf-8", errors="replace")
                ) from None
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
            status = process.wait(timeout=60.0)
    output = log_path.read_text(encoding="utf-8", errors="replace")
    # The tip may have moved between the poll and the signal, so the height to
    # expect is the one the process left behind, not the one that was seen.
    height = _stored_height(database)
    assert status == 0, output
    assert "Application shutdown complete" in output, output
    assert height >= 1, output
    assert height in _snapshot_heights(database), output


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
    monkeypatch.setattr(node_run, "signal_safe_server", lambda config: Server())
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
