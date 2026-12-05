"""The node process: its workers, its HTTP server and their teardown (audit D-13).

``create_app`` builds an ASGI app and stops there, which left the supervisor --
peer replication, discovery, the in-process miner, uvicorn and the shutdown path
-- inside the ``sccp node run`` command, where no test and no embedder could
reach it. That is the opposite of what the concurrency findings need: the parts
of the process this codebase is most careful about (a replication thread mutating
``syncing`` while request threads read, a miner thread ingesting on its own
schedule, a daemon thread reading storage while uvicorn returns) were excluded
from coverage by comment.

:class:`NodeRuntime` is that supervisor as a library object. It starts the
workers it is configured with, serves until :meth:`NodeRuntime.stop`, and joins
what it started. :func:`sccp.cli.node.node_run` is now argument parsing and a
call to it.

Progress and failures go through ``notify``. The CLI passes its own echo so
operator output is unchanged; the default is the module logger, so an embedder
keeps its own logging configuration and nothing writes to a terminal it does not
own.
"""

from __future__ import annotations

import contextlib
import logging
import signal
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Thread
from typing import Any

from sccp.errors import SccpError
from sccp.node.abuse import forwarded_allow_ips, trust_proxy_enabled
from sccp.node.app import create_app
from sccp.node.discovery import discover, vet_peer
from sccp.node.miner import NodeMiner, proof_summary
from sccp.node.service import HttpPeerClient, NodeService, sync_peers

logger = logging.getLogger(__name__)

JOIN_TIMEOUT_SECONDS = 5.0
"""How long ``stop`` waits for a worker before returning anyway.

A worker sleeps in ``Event.wait``, so it notices the stop event immediately; the
timeout bounds a worker stuck inside a request, it is not the normal path.
"""

SHUTDOWN_TIMEOUT_SECONDS = 5
"""How long uvicorn keeps the socket open draining connections after a stop.

Unbounded by default, which means a client that opened a connection and stopped
reading -- a relay mid-retry, a peer on a stalled TCP window -- keeps the process
alive until its supervisor kills it. A container supervisor reads that as the
node refusing to stop and force-kills it, so every restart spends the whole grace
period in a state that serves nothing: with the timeout the restart is bounded
and the time goes to serving again instead.
"""


def _signal_safe_server(config: Any) -> Any:
    """Build the uvicorn server that :meth:`NodeRuntime.serve` serves with.

    ``uvicorn.Server.capture_signals`` runs the graceful shutdown and then
    re-raises the signal it handled with the original handler restored, so the
    interpreter dies inside ``server.run()`` and ``serve``'s ``finally`` never
    runs: no worker joins, no ``Storage.close``, no tip snapshot. ``docker stop``
    and a supervisor's restart are both SIGTERM -- exactly the path where the tip
    snapshot decides whether the next start replays the whole chain -- so the
    runtime installs uvicorn's own handler (same flag, same double-Ctrl-C escape)
    itself and lets the shutdown return, so a signalled node still leaves its
    tip on disk.

    ``uvicorn`` is imported here rather than at module scope so the commands that
    never serve HTTP do not pay for it.
    """
    import uvicorn

    class Server(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self) -> Iterator[None]:
            # uvicorn's ``capture_signals`` without the ``raise_signal`` it does
            # after restoring the handlers.
            if threading.current_thread() is not threading.main_thread():
                yield
                return
            handlers = {
                signum: signal.signal(signum, self.handle_exit)
                for signum in (signal.SIGINT, signal.SIGTERM)
            }
            try:
                yield
            finally:
                for signum, handler in handlers.items():
                    signal.signal(signum, handler)

    return Server(config)


def pinned_peer_client(url: str) -> HttpPeerClient:
    """A client for a discovered peer: re-vet, then pin the connection.

    The name is resolved again for every sync, not once at startup: a seed that
    moved is followed, and a seed that now answers with a private address is
    refused instead of dialled. The request itself goes to a vetted address, so
    a second answer cannot redirect an in-flight connection.
    """
    peer = vet_peer(url)
    return HttpPeerClient(url, pinned_address=peer.address, trust_env=False)


@dataclass(frozen=True, slots=True)
class MinerOptions:
    """The in-process settlement miner ``sccp node run --mine`` configures."""

    address: str
    bootstrap: bool = False
    interval_seconds: int = 0
    poll_seconds: float = 30.0


@dataclass(slots=True)
class NodeRuntime:
    """Serve one :class:`NodeService`, with the workers it was given.

    Every field is a decision the CLI used to make inline: which peers to pull
    from and how often, whether to discover more, whether to mine, and how the
    socket is presented (TLS, proxy headers, a web root). ``stop`` is idempotent,
    so the ``finally`` block in the CLI and an embedder's ``with`` block can both
    call it.
    """

    service: NodeService
    host: str = "127.0.0.1"
    port: int = 8645
    peers: tuple[str, ...] = ()
    peer_poll_seconds: float = 0.0
    seeds: tuple[str, ...] = ()
    discover_seconds: float = 0.0
    miner: MinerOptions | None = None
    web_root: Path | None = None
    trust_proxy: bool | None = None
    tls_cert: Path | None = None
    tls_key: Path | None = None
    notify: Callable[[str], None] | None = None
    """Where operator-facing messages go; the module logger when unset."""
    discovery_client_factory: Callable[[str], HttpPeerClient] = pinned_peer_client
    """The client a discovered (untrusted) peer is dialled with."""
    _stop: Event = field(default_factory=Event, repr=False)
    _threads: list[Thread] = field(default_factory=list, repr=False)
    _server: object | None = field(default=None, repr=False)
    """The ``uvicorn.Server`` while :meth:`serve` runs, so :meth:`stop` can end it."""

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        """Start the workers this runtime was configured with."""
        if self.peers and self.peer_poll_seconds > 0:
            self._start_peer_replication()
        if self.seeds and self.discover_seconds > 0:
            self._start_peer_discovery()
        if self.miner is not None:
            self._start_miner(self.miner)

    def serve(self) -> None:
        """Start the workers and serve HTTP until :meth:`stop` (blocking).

        The app is built here rather than by the caller so an embedder cannot
        serve a different service than the one whose workers it started.
        """
        import uvicorn

        believe_proxy = trust_proxy_enabled() if self.trust_proxy is None else self.trust_proxy
        config = uvicorn.Config(
            create_app(self.service, web_root=self.web_root),
            host=self.host,
            port=self.port,
            proxy_headers=believe_proxy,
            forwarded_allow_ips=",".join(forwarded_allow_ips()),
            ssl_certfile=None if self.tls_cert is None else str(self.tls_cert),
            ssl_keyfile=None if self.tls_key is None else str(self.tls_key),
            timeout_graceful_shutdown=SHUTDOWN_TIMEOUT_SECONDS,
        )
        server = _signal_safe_server(config)
        self._server = server
        self.start()
        try:
            server.run()
        finally:
            self.stop()

    def stop(self) -> None:
        """Ask every worker and the server to stop, then join the workers."""
        self._stop.set()
        server = self._server
        if server is not None:
            server.should_exit = True  # type: ignore[attr-defined]
        for thread in self._threads:
            if thread.is_alive():
                thread.join(timeout=JOIN_TIMEOUT_SECONDS)
        self._threads.clear()
        self._snapshot_tip()

    def _snapshot_tip(self) -> None:
        """Persist the tip state so a restart does not replay the whole chain.

        A supervisor that restarts an unresponsive node reads the time to first
        answer as the node's health: replaying every block on the way up is a
        full core for as long as it takes, and the health check that triggered
        the restart fails again while it runs. Storage is optional (an embedder
        may run in memory) and this is a cache, so a failure is reported and
        never raised -- shutdown must not depend on it.
        """
        try:
            height = self.service.persist_snapshot()
        except SccpError as exc:
            self._report(f"could not snapshot the tip on shutdown: {exc}")
            return
        if height is not None:
            self._report(f"wrote a state snapshot at height {height}")

    def __enter__(self) -> NodeRuntime:
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()

    def bound_port(self) -> int | None:
        """The port the server actually bound, for a runtime started on port 0."""
        server = self._server
        if server is None or not getattr(server, "started", False):
            return None
        for candidate in getattr(server, "servers", None) or ():
            for socket in getattr(candidate, "sockets", ()) or ():
                return int(socket.getsockname()[1])
        return None

    # -- workers ------------------------------------------------------------

    def _report(self, message: str) -> None:
        if self.notify is not None:
            self.notify(message)
        else:
            logger.info("%s", message)

    def _spawn(self, target: Callable[[], None], name: str) -> None:
        thread = Thread(target=target, name=name, daemon=True)
        thread.start()
        self._threads.append(thread)

    def _start_peer_replication(self) -> None:
        """Keep pulling from ``peers`` in the background, for a read replica."""
        peers = self.peers

        def replicate() -> None:
            while not self._stop.wait(self.peer_poll_seconds):
                try:
                    pulled = sync_peers(self.service, peers)
                except SccpError as exc:
                    self._report(f"peer sync failed: {exc}")
                    continue
                for report in pulled:
                    if report.adopted:
                        self._report(
                            f"replicated {report.peer}: +{report.adopted} blocks "
                            f"to height {report.height}"
                        )

        self._spawn(replicate, "sccp-peer-sync")
        self._report(f"replicating from {', '.join(peers)} every {self.peer_poll_seconds:g}s")

    def _start_peer_discovery(self) -> None:
        """Pull-sync from the seed list now, then every ``discover_seconds``."""
        seeds = self.seeds

        def discover_once() -> None:
            found = discover(seeds)
            if not found:
                self._report("discovery: no seed answered; keeping the static peers")
                return
            urls: list[str] = []
            for peer in found:
                try:
                    self.service.add_peer(peer.url)
                except SccpError as exc:
                    self._report(f"discovery: {peer.url}: {exc}")
                    continue
                urls.append(peer.url)
            if not urls:
                return
            reports = sync_peers(
                self.service, tuple(urls), client_factory=self.discovery_client_factory
            )
            for report in reports:
                if report.adopted:
                    self._report(
                        f"discovered {report.peer}: +{report.adopted} blocks "
                        f"to height {report.height}"
                    )

        def loop() -> None:
            discover_once()
            while not self._stop.wait(self.discover_seconds):
                try:
                    discover_once()
                except SccpError as exc:
                    self._report(f"discovery failed: {exc}")

        self._spawn(loop, "sccp-discovery")
        self._report(
            f"discovering peers from {len(seeds)} seed(s) every {self.discover_seconds:g}s"
        )

    def _start_miner(self, options: MinerOptions) -> None:
        """Settle eligible proofs in the background around one miner address."""
        miner = NodeMiner(
            self.service,
            options.address,
            clock=self.service.clock,
            mine_bootstrap=options.bootstrap,
            min_interval_seconds=options.interval_seconds,
            drand=self.service.drand,
        )

        def run() -> None:
            miner.run(
                self._stop,
                poll_seconds=options.poll_seconds,
                on_block=lambda block: self._report(f"mined {proof_summary(block)}"),
            )

        self._spawn(run, "sccp-node-miner")
        self._report(f"mining proof blocks for {options.address}")


__all__ = [
    "JOIN_TIMEOUT_SECONDS",
    "MinerOptions",
    "NodeRuntime",
    "pinned_peer_client",
]
