"""``sccp node`` commands: run a full node and query its read-only views."""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Thread
from typing import Annotated
from urllib.parse import quote

import typer

from sccp.chain.storage import Storage
from sccp.config import NetworkParams
from sccp.crypto.address import validate_address
from sccp.errors import SccpError
from sccp.node.abuse import forwarded_allow_ips, trust_proxy_enabled
from sccp.node.app import create_app as create_node_app
from sccp.node.app import web_dist_root
from sccp.node.discovery import (
    discover,
    load_seed_lists,
    load_seeds,
    vet_peer,
)
from sccp.node.drand import DEFAULT_DRAND_URL, DrandFeed
from sccp.node.miner import NodeMiner, proof_summary
from sccp.node.service import HttpPeerClient, NodeService, sync_peers
from sccp.token_notes import (
    token_is_locally_approved,
)

from ._apps import node_app
from ._node_client import _node_array, _node_document
from ._support import (
    _coins,
    _document_bool,
    _document_int,
    _document_mapping,
    _document_number,
    _document_sequence,
    _document_text,
    _echo_json,
    _fail,
    _local_token_notes,
    _open_in_browser,
    _optional_int,
    _options,
    _resolve_network,
    _run,
    _short,
    _transaction_digest,
    _transaction_in_block,
)


@dataclass(frozen=True, slots=True)
class _NodeRunLimits:
    """The admission caps ``node run`` lets an operator override."""

    mempool_bytes: int | None
    proof_bytes: int | None
    max_pending_per_sender: int | None
    fee_per_byte: int | None


def _check_node_run_limits(
    limits: _NodeRunLimits, peer: list[str] | None, peer_poll_seconds: float
) -> None:
    """Reject impossible admission caps before any file or socket is touched."""
    if peer_poll_seconds < 0:
        _fail("--peer-poll-seconds cannot be negative", code=2)
    if peer_poll_seconds > 0 and not peer:
        _fail("--peer-poll-seconds needs --peer", code=2)
    if limits.mempool_bytes is not None and limits.mempool_bytes < 0:
        _fail("--mempool-bytes cannot be negative", code=2)
    if limits.proof_bytes is not None and limits.proof_bytes < 0:
        _fail("--max-proof-bytes cannot be negative", code=2)
    if limits.max_pending_per_sender is not None and limits.max_pending_per_sender < 0:
        _fail("--max-pending-per-sender cannot be negative", code=2)
    if limits.fee_per_byte is not None and limits.fee_per_byte < 0:
        _fail("--fee-per-byte cannot be negative", code=2)


def _load_peer_file(path: Path) -> list[str]:
    """Read peer URLs from a file: one per line, ``#`` starts a comment."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        _fail(f"--peer-file {path}: {exc}", code=2)
    peers: list[str] = []
    for line in text.splitlines():
        entry = line.split("#", 1)[0].strip()
        if entry:
            peers.append(entry)
    return peers


def _host_is_loopback(host: str) -> bool:
    """Whether ``host`` binds a loopback interface only."""
    if host in ("", "localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_node_serving(
    host: str,
    *,
    tls_cert: Path | None,
    tls_key: Path | None,
    i_terminate_tls_elsewhere: bool,
) -> None:
    """Refuse to serve plaintext on an interface other machines can reach.

    The node API has no transport authentication: HTTP gossip signatures
    protect the *objects*, but anyone on the path can read them and can answer
    in the node's place. Binding a non-loopback interface without TLS is
    therefore a silent downgrade, so it is an explicit decision - either pass a
    certificate and key, or say that a reverse proxy terminates TLS in front of
    this process.
    """
    if (tls_cert is None) != (tls_key is None):
        _fail("--tls-cert and --tls-key must be given together", code=2)
    for label, path in (("--tls-cert", tls_cert), ("--tls-key", tls_key)):
        if path is not None and not path.is_file():
            _fail(f"{label} {path} does not exist", code=2)
    if _host_is_loopback(host):
        return
    if tls_cert is None and not i_terminate_tls_elsewhere:
        _fail(
            f"refusing to serve plaintext on {host}: pass --tls-cert/--tls-key, or "
            "--i-terminate-tls-elsewhere when a reverse proxy in front of this node "
            "terminates TLS",
            code=2,
        )


def _check_node_mining(
    params: NetworkParams,
    mine: bool,
    miner_address: str | None,
    mine_poll_seconds: float,
    mine_interval_seconds: int,
) -> None:
    """Check the settlement-miner options, which only matter with ``--mine``."""
    if not mine:
        return
    if miner_address is None:
        _fail("--mine needs --miner-address", code=2)
    if not validate_address(miner_address, params):
        _fail(f"{miner_address!r} is not a valid {params.network_id} address", code=2)
    if mine_poll_seconds <= 0:
        _fail("--mine-poll-seconds must be positive", code=2)
    if mine_interval_seconds < 0:
        _fail("--mine-interval-seconds must not be negative", code=2)


def _configure_node_service(service: NodeService, limits: _NodeRunLimits, no_faucet: bool) -> None:
    """Apply the per-node caps before the first request is served."""
    if no_faucet:
        service.faucet = None
    if limits.mempool_bytes is not None:
        service.mempool.max_bytes = limits.mempool_bytes
    if limits.proof_bytes is not None:
        service.mempool.max_proof_bytes = limits.proof_bytes
    if limits.max_pending_per_sender is not None:
        service.mempool.max_per_sender = limits.max_pending_per_sender
    if limits.fee_per_byte is not None:
        service.mempool.fee_per_byte = limits.fee_per_byte
    _run(service.check_startup)


def _add_node_peers(service: NodeService, peer: list[str] | None) -> None:
    """Trust every operator-named peer.

    An operator-named peer is trusted: it may live at a private address, it is
    never aged out, and it is the only kind of peer gossip is relayed to. A URL
    learned from gossip is never dialled.
    """
    for url in peer or ():
        try:
            service.add_peer(url, trusted=True)
        except SccpError as exc:
            _fail(f"--peer {url}: {exc}", code=2)


def _report_node_startup(
    ctx: typer.Context,
    service: NodeService,
    *,
    host: str,
    port: int,
    data_dir: Path,
    peers: list[str],
) -> None:
    """Pull once from every peer and print the height the node starts at."""
    reports = sync_peers(service, tuple(peers))
    status = service.status()
    synced = {report.peer for report in reports}
    for url in peers:
        if url not in synced:
            typer.echo(f"warning: peer {url} did not answer; continuing without it", err=True)
    if len(peers) < 2 and not _options(ctx).json_output:
        typer.echo(
            "warning: fewer than two peers are configured; one peer is a single point "
            "of failure and can eclipse this node. Name peers operated by different "
            "people with --peer, or use --peer-file.",
            err=True,
        )
    if _options(ctx).json_output:
        _echo_json(
            {
                **status.model_dump(mode="json"),
                "data_dir": str(data_dir),
                "synced": [report.model_dump(mode="json") for report in reports],
            }
        )
        return
    typer.echo(
        f"node on {host}:{port} for {status.network} height {status.height} "
        f"({status.mempool.transactions} txs, {status.mempool.proofs} proofs pending)"
    )
    typer.echo(f"tip: {status.tip_hash}")
    typer.echo(f"genesis: {status.genesis_hash}")
    for report in reports:
        typer.echo(f"synced {report.peer}: +{report.adopted} blocks to height {report.height}")


def _start_peer_replication(
    service: NodeService, peer: list[str], peer_poll_seconds: float
) -> tuple[Event, Thread]:
    """Keep pulling from --peer in the background, for a read replica."""
    peer_stop = Event()

    def replicate() -> None:  # pragma: no cover - runs in the node process
        while not peer_stop.wait(peer_poll_seconds):
            try:
                pulled = sync_peers(service, tuple(peer))
            except SccpError as exc:
                typer.echo(f"peer sync failed: {exc}", err=True)
                continue
            for report in pulled:
                if report.adopted:
                    typer.echo(
                        f"replicated {report.peer}: +{report.adopted} blocks "
                        f"to height {report.height}",
                        err=True,
                    )

    peer_thread = Thread(target=replicate, name="sccp-peer-sync", daemon=True)
    peer_thread.start()
    typer.echo(f"replicating from {', '.join(peer)} every {peer_poll_seconds:g}s")
    return peer_stop, peer_thread


def _pinned_peer_client(url: str) -> HttpPeerClient:
    """A client for a discovered peer: re-vet, then pin the connection.

    The name is resolved again for every sync, not once at startup: a seed that
    moved is followed, and a seed that now answers with a private address is
    refused instead of dialled. The request itself goes to a vetted address, so
    a second answer cannot redirect an in-flight connection.
    """
    peer = vet_peer(url)
    return HttpPeerClient(url, pinned_address=peer.address, trust_env=False)


def _relay_client(url: str) -> HttpPeerClient:
    """The client the gossip relay dials one fanout target with.

    A fanout target is always a peer the operator named, so its URL was vetted
    when it entered the table -- a loopback replica is legitimate there, which is
    why this does not re-resolve the name the way discovery does, and why nothing
    is pinned: the operator's address is the address to dial. ``trust_env=False``
    keeps a proxy variable from moving the request, and ``broadcast`` closes the
    one-shot client after the delivery.

    The timeout is shorter than the sync client's ten seconds on purpose: a
    delivery is best effort, and it runs inside one of the node's two gossip
    slots, so a peer that has stopped answering must not hold a slot for longer
    than a transaction is worth.
    """
    return HttpPeerClient(url, trust_env=False, timeout=5.0)


def _start_peer_discovery(
    service: NodeService, seeds: tuple[str, ...], discover_seconds: float
) -> tuple[Event, Thread]:
    """Pull-sync from the seed list now, then every ``discover_seconds``."""
    stop = Event()

    def discover_once() -> None:
        peers = discover(seeds)
        if not peers:
            typer.echo("discovery: no seed answered; keeping the static peers", err=True)
            return
        urls: list[str] = []
        for peer in peers:
            try:
                service.add_peer(peer.url)
            except SccpError as exc:
                typer.echo(f"discovery: {peer.url}: {exc}", err=True)
                continue
            urls.append(peer.url)
        if not urls:
            return
        for report in sync_peers(service, tuple(urls), client_factory=_pinned_peer_client):
            if report.adopted:
                typer.echo(
                    f"discovered {report.peer}: +{report.adopted} blocks to height {report.height}",
                    err=True,
                )

    def loop() -> None:  # pragma: no cover - runs in the node process
        discover_once()
        while not stop.wait(discover_seconds):
            try:
                discover_once()
            except SccpError as exc:
                typer.echo(f"discovery failed: {exc}", err=True)

    thread = Thread(target=loop, name="sccp-discovery", daemon=True)
    thread.start()
    typer.echo(
        f"discovering peers from {len(seeds)} seed(s) every {discover_seconds:g}s",
        err=True,
    )
    return stop, thread


def _start_node_miner(
    service: NodeService,
    miner_address: str,
    *,
    mine_bootstrap: bool,
    mine_interval_seconds: int,
    mine_poll_seconds: float,
) -> tuple[Event, Thread]:
    """Settle eligible proofs in the background around one miner address."""
    node_miner = NodeMiner(
        service,
        miner_address,
        clock=service.clock,
        mine_bootstrap=mine_bootstrap,
        min_interval_seconds=mine_interval_seconds,
        drand=service.drand,
    )
    stop = Event()
    thread = Thread(
        target=node_miner.run,
        kwargs={
            "stop": stop,
            "poll_seconds": mine_poll_seconds,
            "on_block": lambda block: typer.echo(f"mined {proof_summary(block)}", err=True),
        },
        name="sccp-node-miner",
        daemon=True,
    )
    thread.start()
    typer.echo(f"mining proof blocks for {miner_address}")
    return stop, thread


def _configure_drand(service: NodeService, url: str | None) -> None:
    """Attach the verified-round feed a drand network's boundaries need.

    A drand network cannot open an epoch without the round, so "no feed" is not
    a neutral default: it means boundaries stall. The default is therefore
    quicknet itself, ``--drand-url ''`` disables the feed on purpose (a node
    that only validates blocks needs no outbound HTTPS), and a URL containing
    ``{round}`` points at a peer's ``/v1/drand/{round}`` proxy for a deployment
    without egress.
    """
    if url == "":
        return
    if url is None and not service.params.drand_required:
        return
    feed = DrandFeed(network=service.params.network_id, base_url=url or DEFAULT_DRAND_URL)
    service.drand = feed
    typer.echo(f"drand: {feed.base_url}", err=True)


def _serve_node(
    service: NodeService,
    *,
    host: str,
    port: int,
    web_root: Path | None,
    trust_proxy: bool | None,
    tls_cert: Path | None = None,
    tls_key: Path | None = None,
) -> None:
    """Hand the service to uvicorn, which blocks until the process is stopped."""
    import uvicorn

    # The proxy headers are an explicit decision, not a default: without
    # --trust-proxy the client address is the socket's peer, which is what
    # the write guard and the faucet key on. With it, uvicorn rewrites
    # request.client from X-Forwarded-For, and only for a connection from a
    # trusted proxy -- so a direct caller cannot pick its own bucket.
    believe_proxy = trust_proxy_enabled() if trust_proxy is None else trust_proxy
    uvicorn.run(
        create_node_app(service, web_root=web_root),
        host=host,
        port=port,
        proxy_headers=believe_proxy,
        forwarded_allow_ips=",".join(forwarded_allow_ips()),
        ssl_certfile=None if tls_cert is None else str(tls_cert),
        ssl_keyfile=None if tls_key is None else str(tls_key),
    )


def _stop_worker(stop: Event | None, thread: Thread | None) -> None:
    """Ask a background worker to stop and wait briefly for it."""
    if stop is not None:
        stop.set()
    if thread is not None:
        thread.join(timeout=5)


@node_app.command("run")
def node_run(
    ctx: typer.Context,
    host: Annotated[str, typer.Option("--host", help="Interface to bind.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="Port to bind.")] = 8645,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Network id: mainnet, testnet or devnet."),
    ] = None,
    genesis: Annotated[
        Path | None,
        typer.Option("--genesis", help="Genesis document override (tests)."),
    ] = None,
    peer: Annotated[
        list[str] | None,
        typer.Option("--peer", help="Peer base URL to pull-sync from at startup (repeatable)."),
    ] = None,
    peer_file: Annotated[
        Path | None,
        typer.Option(
            "--peer-file",
            help="File of peer base URLs, one per line ('#' starts a comment).",
        ),
    ] = None,
    discover: Annotated[
        bool,
        typer.Option(
            "--discover",
            help=(
                "Opt in to seed-list discovery: vetted, IP-pinned pull-sync from the "
                "seeds in --seed/--seed-file (or the bundled data/seeds.json)."
            ),
        ),
    ] = False,
    seed: Annotated[
        list[str] | None,
        typer.Option("--seed", help="Seed base URL for --discover (repeatable)."),
    ] = None,
    seed_file: Annotated[
        list[Path] | None,
        typer.Option(
            "--seed-file",
            help=(
                "JSON seed list for --discover (repeatable: one file per publisher). "
                "Omit it and --seed to use the bundled data/seeds.json."
            ),
        ),
    ] = None,
    discover_seconds: Annotated[
        float,
        typer.Option("--discover-seconds", help="Seconds between discovery rounds."),
    ] = 300.0,
    tls_cert: Annotated[
        Path | None,
        typer.Option("--tls-cert", help="PEM certificate to serve HTTPS with."),
    ] = None,
    tls_key: Annotated[
        Path | None,
        typer.Option("--tls-key", help="PEM private key for --tls-cert."),
    ] = None,
    i_terminate_tls_elsewhere: Annotated[
        bool,
        typer.Option(
            "--i-terminate-tls-elsewhere",
            help=(
                "Allow a plaintext bind on a non-loopback interface because a reverse "
                "proxy in front of this node terminates TLS."
            ),
        ),
    ] = False,
    peer_poll_seconds: Annotated[
        float,
        typer.Option(
            "--peer-poll-seconds",
            help=(
                "Keep pulling from --peer every N seconds (0 syncs once at startup). "
                "A read replica needs this; a startup sync alone goes stale."
            ),
        ),
    ] = 0.0,
    relay: Annotated[
        bool,
        typer.Option(
            "--relay/--no-relay",
            help=(
                "Relay an accepted gossip envelope to the operator-named peers the "
                "fanout plan picks. Off makes this node a leaf: it serves what it "
                "holds and only learns by pulling."
            ),
        ),
    ] = True,
    approved_token: Annotated[
        list[str] | None,
        typer.Option(
            "--approved-token",
            help=(
                "Ticket, token id or internal variant name to approve for wallet "
                "display (repeatable). Omit to approve every registered token."
            ),
        ),
    ] = None,
    no_faucet: Annotated[
        bool,
        typer.Option("--no-faucet", help="Do not expose the testnet faucet endpoint."),
    ] = False,
    mine: Annotated[
        bool,
        typer.Option("--mine", help="Settle eligible proofs around a miner address."),
    ] = False,
    miner_address: Annotated[
        str | None,
        typer.Option("--miner-address", help="Address that receives coinbases for --mine."),
    ] = None,
    mine_poll_seconds: Annotated[
        float,
        typer.Option("--mine-poll-seconds", help="Seconds between --mine attempts."),
    ] = 1.0,
    mine_interval_seconds: Annotated[
        int,
        typer.Option(
            "--mine-interval-seconds",
            help="Minimum seconds between --mine blocks (0 mines as fast as it can).",
        ),
    ] = 0,
    mine_bootstrap: Annotated[
        bool,
        typer.Option(
            "--mine-bootstrap/--no-mine-bootstrap",
            help="Let --mine extend the empty bootstrap window (off for pre-built chains).",
        ),
    ] = True,
    drand_url: Annotated[
        str | None,
        typer.Option(
            "--drand-url",
            help=(
                "drand endpoint for the epoch beacon's round; include '{round}' to use a "
                "template such as a peer's /v1/drand/{round}. Empty string disables the "
                "feed. Defaults to quicknet on a network that requires drand."
            ),
        ),
    ] = None,
    web: Annotated[
        bool,
        typer.Option(
            "--web",
            help="Serve the built explorer (src/web/dist) at / next to the JSON API.",
        ),
    ] = False,
    mempool_bytes: Annotated[
        int | None,
        typer.Option(
            "--mempool-bytes",
            help=(
                "Cap the canonical size of pending transactions (0 means unbounded, "
                "default keeps the built-in 16 MiB)."
            ),
        ),
    ] = None,
    proof_bytes: Annotated[
        int | None,
        typer.Option(
            "--max-proof-bytes",
            help=(
                "Cap the canonical size of pending proofs (0 means unbounded, default "
                "keeps the built-in 16 MiB)."
            ),
        ),
    ] = None,
    max_pending_per_sender: Annotated[
        int | None,
        typer.Option(
            "--max-pending-per-sender",
            help="How many transactions one sender may keep pending (default 128).",
        ),
    ] = None,
    fee_per_byte: Annotated[
        int | None,
        typer.Option(
            "--fee-per-byte",
            help=(
                "Refuse transactions paying less than this per canonical byte, on top "
                "of the consensus minimum (default 0)."
            ),
        ),
    ] = None,
    trust_proxy: Annotated[
        bool | None,
        typer.Option(
            "--trust-proxy/--no-trust-proxy",
            help=(
                "Believe X-Forwarded-For from the reverse proxy in front of this node, "
                "for per-client limits (default: SCCP_TRUST_PROXY, else off)."
            ),
        ),
    ] = None,
) -> None:
    """Serve the node API over HTTP, replaying the chain in ``--data-dir``."""
    params = _resolve_network(ctx, network)
    limits = _NodeRunLimits(
        mempool_bytes=mempool_bytes,
        proof_bytes=proof_bytes,
        max_pending_per_sender=max_pending_per_sender,
        fee_per_byte=fee_per_byte,
    )
    peers = list(peer or ())
    if peer_file is not None:
        peers.extend(_load_peer_file(peer_file))
    seed_urls = list(seed or ())
    if discover:
        if discover_seconds <= 0:
            _fail("--discover-seconds must be positive", code=2)
        try:
            # One document per publisher, unioned: an operator who trusts three
            # curators more than one names all three here.
            lists = load_seed_lists(tuple(seed_file or ()))
            if not seed_file:
                lists = (load_seeds(),)
        except SccpError as exc:
            _fail(f"seed list: {exc}", code=2)
        for seeds in lists:
            if seeds.network not in ("*", params.network_id):
                attribution = (
                    f" (published by {seeds.publisher})" if seeds.publisher else " (unattributed)"
                )
                _fail(
                    f"seed list is for {seeds.network!r}{attribution}, this node is "
                    f"{params.network_id!r}",
                    code=2,
                )
            seed_urls.extend(seeds.urls)
        seed_urls = list(dict.fromkeys(seed_urls))
        if not seed_urls:
            _fail("--discover needs at least one seed (--seed or a seed file)", code=2)
        for seeds in lists:
            typer.echo(
                f"seeds: {len(seeds.urls)} from {seeds.publisher or '(unpublished list)'}"
                f" ({seeds.network})",
                err=True,
            )
            if seeds.publisher is None:
                typer.echo(
                    "warning: a seed list without a 'publisher' field cannot be attributed "
                    "to anyone; treat its peers as unattributed",
                    err=True,
                )
    elif seed_urls or seed_file:
        _fail("--seed/--seed-file only apply with --discover", code=2)
    _check_node_run_limits(limits, peers, peer_poll_seconds)
    _check_node_mining(params, mine, miner_address, mine_poll_seconds, mine_interval_seconds)
    _check_node_serving(
        host,
        tls_cert=tls_cert,
        tls_key=tls_key,
        i_terminate_tls_elsewhere=i_terminate_tls_elsewhere,
    )
    data_dir = _options(ctx).data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    web_root = None
    if web:
        web_root = web_dist_root()
        if web_root is None:
            _fail(
                "no built explorer found; run `npm install && npm run build` in src/web "
                "or point SCCP_WEB_DIST at a directory holding index.html",
                code=2,
            )
    service = _run(
        lambda: NodeService.open(
            params,
            genesis_path=genesis,
            storage=Storage(data_dir / "chain.sqlite"),
            approved_tokens=approved_token,
        )
    )
    stop: Event | None = None
    thread: Thread | None = None
    peer_stop: Event | None = None
    peer_thread: Thread | None = None
    discovery_stop: Event | None = None
    discovery_thread: Thread | None = None
    try:
        _configure_node_service(service, limits, no_faucet)
        _configure_drand(service, drand_url)
        _add_node_peers(service, peers)
        if relay:
            # The outbound transport the relay dials its fanout plan with. Injected
            # here, not built inside the service, so an embedded service or a unit
            # test never acquires an HTTP client it did not ask for (audit D-03).
            service.relay_client = _relay_client
        else:
            service.relay_enabled = False
        _report_node_startup(ctx, service, host=host, port=port, data_dir=data_dir, peers=peers)
        if peers and peer_poll_seconds > 0:
            peer_stop, peer_thread = _start_peer_replication(service, peers, peer_poll_seconds)
        if discover:
            discovery_stop, discovery_thread = _start_peer_discovery(
                service, tuple(seed_urls), discover_seconds
            )
        if mine:
            assert miner_address is not None
            stop, thread = _start_node_miner(
                service,
                miner_address,
                mine_bootstrap=mine_bootstrap,
                mine_interval_seconds=mine_interval_seconds,
                mine_poll_seconds=mine_poll_seconds,
            )
        _serve_node(
            service,
            host=host,
            port=port,
            web_root=web_root,
            trust_proxy=trust_proxy,
            tls_cert=tls_cert,
            tls_key=tls_key,
        )
    finally:
        _stop_worker(stop, thread)
        _stop_worker(peer_stop, peer_thread)
        _stop_worker(discovery_stop, discovery_thread)
        service.close()


@node_app.command("policy")
def node_policy(
    ctx: typer.Context,
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
) -> None:
    """Print this node's admission policy, which is not consensus.

    ``sccp params`` prints the network's consensus constants; these numbers are
    one node's choices about what to hold and how fast to accept it. Reading them
    first is how a wallet sizes a transaction or a proof instead of learning the
    bound from a ``413`` or a ``429``.
    """
    document = _node_document(node, "/v1/policy")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    rate = _document_number(document, "write_rate_per_second")
    typer.echo(f"network:             {_document_text(document, 'network')}")
    typer.echo(f"consensus min fee:   {_document_int(document, 'min_fee')}")
    typer.echo(f"fee per byte:        {_document_int(document, 'fee_per_byte')}")
    typer.echo(f"mempool bytes:       {_document_int(document, 'max_mempool_bytes')}")
    typer.echo(f"proof bytes:         {_document_int(document, 'max_proof_bytes')}")
    typer.echo(f"pending per sender:  {_document_int(document, 'max_pending_per_sender')}")
    typer.echo(f"largest body:        {_document_int(document, 'max_request_bytes')} bytes")
    typer.echo(f"writes per second:   {rate:g}")
    typer.echo(f"write burst:         {_document_int(document, 'write_burst')}")
    reads = _document_number(document, "read_rate_per_second")
    typer.echo(f"proofs per second:   {reads:g}")
    typer.echo(f"proof burst:         {_document_int(document, 'read_burst')}")


@node_app.command("status")
def node_status(
    ctx: typer.Context,
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    web: Annotated[
        str | None,
        typer.Option("--web", help="Web explorer base URL; defaults to --node."),
    ] = None,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the explorer page in a browser.")
    ] = False,
) -> None:
    """Print a node's height, tip, peers, supply and mempool depth."""
    document = _node_document(node, "/v1/status")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    mempool = _document_mapping(document, "mempool")
    typer.echo(f"network:      {_document_text(document, 'network')}")
    typer.echo(f"protocol:     {_document_int(document, 'protocol_version')}")
    typer.echo(f"height:       {_document_int(document, 'height')}")
    typer.echo(f"tip:          {_document_text(document, 'tip_hash')}")
    typer.echo(f"genesis:      {_document_text(document, 'genesis_hash')}")
    typer.echo(f"peers:        {_document_int(document, 'peers')}")
    typer.echo(f"syncing:      {_document_bool(document, 'syncing')}")
    typer.echo(
        f"mempool:      {_document_int(mempool, 'transactions')} transactions, "
        f"{_document_int(mempool, 'proofs')} proofs"
    )
    typer.echo(f"witnesses:    {_document_int(document, 'witnesses')}")
    typer.echo(f"minted:       {_document_int(document, 'minted')} base units")
    typer.echo(f"minted (sub): {_document_int(document, 'minted_subsidy')} base units")
    typer.echo(f"burned:       {_document_int(document, 'burned')} base units")
    assets = document.get("minted_assets")
    if isinstance(assets, Mapping) and assets:
        typer.echo("minted assets:")
        for asset, amount in sorted(assets.items()):
            typer.echo(f"  {_short(str(asset))}  {amount}")
    _open_in_browser(ctx, node, web, "/", open_browser)


@node_app.command("mempool")
def node_mempool(
    ctx: typer.Context,
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
) -> None:
    """List the transaction and proof ids waiting for the next block."""
    document = _node_document(node, "/v1/mempool")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    transactions = _document_sequence(document, "transactions")
    proofs = _document_sequence(document, "proofs")
    typer.echo(f"network:      {_document_text(document, 'network')}")
    typer.echo(f"transactions: {len(transactions)}")
    for digest in transactions:
        typer.echo(f"  {digest}")
    typer.echo(f"proofs:       {len(proofs)}")
    for digest in proofs:
        typer.echo(f"  {digest}")


@node_app.command("difficulty")
def node_difficulty(
    ctx: typer.Context,
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
) -> None:
    """Print the current seal target and the retarget history."""
    document = _node_document(node, "/v1/difficulty")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    typer.echo(f"network:           {_document_text(document, 'network')}")
    typer.echo(f"height:            {_document_int(document, 'height')}")
    typer.echo(f"wins required:     {_document_int(document, 'wins_required')}")
    typer.echo(f"seal bits:         {_document_int(document, 'seal_bits')}")
    typer.echo(f"retarget interval: {_document_int(document, 'retarget_interval')}")
    typer.echo(f"retarget enabled:  {_document_bool(document, 'retarget_enabled')}")
    history = _document_sequence(document, "history")
    if history:
        typer.echo("history:")
        for raw in history:
            if not isinstance(raw, Mapping):
                continue
            typer.echo(
                f"  {_document_int(raw, 'height'):>10}  "
                f"wins {_document_int(raw, 'wins_required'):>3}  "
                f"bits {_document_int(raw, 'seal_bits'):>2}"
            )


@node_app.command("epoch")
def node_epoch(
    ctx: typer.Context,
    epoch: Annotated[int, typer.Option("--epoch", help="Epoch number to read.")],
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
) -> None:
    """Print one epoch's beacon, roster, availability and quotas."""
    document = _node_document(node, f"/v1/epochs/{epoch}")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    typer.echo(f"network:      {_document_text(document, 'network')}")
    typer.echo(f"epoch:        {_document_int(document, 'epoch')}")
    typer.echo(f"matchable:    {_document_bool(document, 'matchable')}")
    typer.echo(f"roster root:  {_document_text(document, 'roster_root')}")
    ended = _optional_int(document, "ended_at_height")
    typer.echo(f"ended at:     {ended if ended is not None else 'not ended'}")
    beacon = document.get("beacon")
    if isinstance(beacon, Mapping):
        typer.echo(
            f"beacon:       height {_document_int(beacon, 'height')} / "
            f"{_document_text(beacon, 'hash')}"
        )
    roster = _document_mapping(document, "roster")
    availability = _document_mapping(document, "availability")
    quotas = _document_mapping(document, "quotas")
    typer.echo(f"roster:       {len(roster)} members")
    for address in sorted(roster):
        revealed = "available" if address in availability else "no reveal"
        quota = quotas.get(address, 0)
        typer.echo(f"  {address}  {revealed}  quota {quota}")


@node_app.command("peers")
def node_peers(
    ctx: typer.Context,
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
) -> None:
    """List known gossip peers, their height and their ban state."""
    rows = _node_array(node, "/v1/peers")
    if _options(ctx).json_output:
        _echo_json(rows)
        return
    typer.echo(f"peers: {len(rows)}")
    for raw in rows:
        if not isinstance(raw, Mapping):
            continue
        address = raw.get("address")
        label = address if isinstance(address, str) and address else raw.get("url", "?")
        trust = "trusted" if raw.get("trusted") is True else "gossip"
        banned = _optional_int(raw, "banned_until") or 0
        typer.echo(
            f"  {label}  height {_optional_int(raw, 'height') or 0}  "
            f"failures {_optional_int(raw, 'failures') or 0}  {trust}"
            + (f"  banned until {banned}" if banned else "")
        )


@node_app.command("account")
def node_account(
    ctx: typer.Context,
    address: Annotated[str, typer.Argument(help="Address to read.")],
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    web: Annotated[
        str | None,
        typer.Option("--web", help="Web explorer base URL; defaults to --node."),
    ] = None,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the explorer page in a browser.")
    ] = False,
) -> None:
    """Print one account's balances, nonce, registration and HTLCs."""
    document = _node_document(node, f"/v1/accounts/{quote(address, safe='')}")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    typer.echo(f"network:      {_document_text(document, 'network')}")
    typer.echo(f"address:      {_document_text(document, 'address')}")
    typer.echo(f"spendable:    {_coins(_document_int(document, 'balance'))}")
    typer.echo(f"immature:     {_coins(_document_int(document, 'immature'))}")
    typer.echo(f"bonded:       {_coins(_document_int(document, 'bonded'))}")
    typer.echo(f"total:        {_coins(_document_int(document, 'total'))}")
    typer.echo(f"nonce:        {_document_int(document, 'nonce')}")
    registered = _optional_int(document, "registered_until_epoch")
    typer.echo(
        f"registered:   {'until epoch ' + str(registered) if registered is not None else 'no'}"
    )
    typer.echo(f"variant:      {_document_text(document, 'variant')}")
    for key in ("engine", "public_key"):
        value = document.get(key)
        if isinstance(value, str) and value:
            typer.echo(f"{key + ':':<14}{value}")
    banned = _optional_int(document, "banned_until") or 0
    if banned:
        typer.echo(f"banned until: {banned}")
    assets = document.get("assets")
    if isinstance(assets, Mapping) and assets:
        typer.echo("assets:")
        for asset, amount in sorted(assets.items()):
            if isinstance(amount, int):
                typer.echo(f"  {_short(str(asset))}  {_coins(amount)}")
    immature_assets = document.get("immature_assets")
    if isinstance(immature_assets, Mapping) and immature_assets:
        typer.echo("immature assets:")
        for asset, amount in sorted(immature_assets.items()):
            if isinstance(amount, int):
                typer.echo(f"  {_short(str(asset))}  {_coins(amount)}")
    htlcs = document.get("htlcs")
    if isinstance(htlcs, list) and htlcs:
        typer.echo(f"htlcs:        {len(htlcs)}")
        for raw in htlcs:
            if isinstance(raw, Mapping):
                amount = raw.get("amount")
                shown = _coins(amount) if isinstance(amount, int) else str(amount)
                asset = raw.get("asset")
                if isinstance(asset, str):
                    shown = f"{shown} {_short(asset)}"
                typer.echo(
                    f"  {raw.get('htlc_id')}  {raw.get('status')}  "
                    f"{shown}  beneficiary {raw.get('beneficiary')}  "
                    f"until height {raw.get('timelock_height')}"
                )
    _open_in_browser(ctx, node, web, f"/accounts/{quote(address, safe='')}", open_browser)


@node_app.command("block")
def node_block(
    ctx: typer.Context,
    reference: Annotated[str, typer.Argument(help="Block height or 64-hex hash.")],
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    pgn: Annotated[bool, typer.Option("--pgn", help="Print every proof's PGN.")] = False,
    web: Annotated[
        str | None,
        typer.Option("--web", help="Web explorer base URL; defaults to --node."),
    ] = None,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the explorer page in a browser.")
    ] = False,
) -> None:
    """Print one block's header, transactions and win proofs."""
    encoded = quote(reference, safe="")
    document = _node_document(node, f"/v1/blocks/{encoded}")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    block = _document_mapping(document, "block")
    header = _document_mapping(block, "header")
    typer.echo(f"network:      {_document_text(document, 'network')}")
    typer.echo(f"height:       {_document_int(document, 'height')}")
    typer.echo(f"hash:         {_document_text(document, 'hash')}")
    typer.echo(f"parent:       {_document_text(document, 'parent_hash')}")
    typer.echo(f"chain work:   {_document_int(document, 'chain_work')}")
    typer.echo(f"main chain:   {_document_bool(document, 'main_chain')}")
    typer.echo(f"timestamp:    {_document_int(header, 'timestamp')}")
    typer.echo(f"epoch:        {_document_int(header, 'epoch')}")
    typer.echo(f"miner:        {_document_text(header, 'miner')}")
    typer.echo(f"beacon:       {_document_text(header, 'beacon_hash')}")
    typer.echo(
        f"target:       wins {_document_int(header, 'wins_required')}, "
        f"{_document_int(header, 'seal_bits')} seal bits"
    )
    coinbase = block.get("coinbase")
    if isinstance(coinbase, Mapping):
        typer.echo(f"coinbase:     {_transaction_digest(coinbase)}")
    transactions = block.get("transactions")
    rows = transactions if isinstance(transactions, list) else []
    typer.echo(f"transactions: {len(rows)}")
    for raw in rows:
        if not isinstance(raw, Mapping):
            continue
        typer.echo(
            f"  {_transaction_digest(raw)}  {raw.get('type')}  "
            f"{raw.get('from')}  fee {raw.get('fee')}"
        )
    proofs = block.get("proofs")
    proof_rows = proofs if isinstance(proofs, list) else []
    typer.echo(f"proofs:       {len(proof_rows)}")
    for raw in proof_rows:
        if not isinstance(raw, Mapping):
            continue
        typer.echo(
            f"  {raw.get('proof_id')}  {raw.get('variant')}  "
            f"{raw.get('result')} ({raw.get('termination')})  "
            f"winner {raw.get('winner')}"
        )
        opening = raw.get("opening")
        if isinstance(opening, Mapping):
            moves = opening.get("moves")
            if isinstance(moves, list) and moves:
                typer.echo(f"    opening: {' '.join(str(move) for move in moves)}")
        if pgn and isinstance(raw.get("pgn"), str):
            typer.echo(str(raw["pgn"]))
    _open_in_browser(ctx, node, web, f"/blocks/{encoded}", open_browser)


@node_app.command("tx")
def node_tx(
    ctx: typer.Context,
    txid_value: Annotated[str, typer.Argument(help="32-byte hex transaction id.")],
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    web: Annotated[
        str | None,
        typer.Option("--web", help="Web explorer base URL; defaults to --node."),
    ] = None,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the explorer page in a browser.")
    ] = False,
) -> None:
    """Print where one transaction is, and its body once it is sealed."""
    encoded = quote(txid_value, safe="")
    document = _node_document(node, f"/v1/transactions/{encoded}")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    typer.echo(f"txid:         {_document_text(document, 'txid')}")
    typer.echo(f"network:      {_document_text(document, 'network')}")
    typer.echo(f"type:         {_document_text(document, 'type')}")
    in_mempool = _document_bool(document, "in_mempool")
    typer.echo(f"in mempool:   {in_mempool}")
    height = _optional_int(document, "height")
    if height is None:
        _open_in_browser(ctx, node, web, f"/transactions/{encoded}", open_browser)
        return
    typer.echo(f"height:       {height}")
    block_hash = document.get("block_hash")
    typer.echo(f"block:        {block_hash if isinstance(block_hash, str) else 'unknown'}")
    if not isinstance(block_hash, str):
        _open_in_browser(ctx, node, web, f"/transactions/{encoded}", open_browser)
        return
    block = _node_document(node, f"/v1/blocks/{quote(block_hash, safe='')}")
    body = _transaction_in_block(block, txid_value)
    if body is None:
        typer.echo("body:         not held by this node")
    else:
        typer.echo(f"from:         {_document_text(body, 'from')}")
        typer.echo(f"nonce:        {_document_int(body, 'nonce')}")
        typer.echo(f"fee:          {_document_int(body, 'fee')}")
        payload = body.get("payload")
        if isinstance(payload, Mapping) and payload:
            for key in sorted(payload):
                typer.echo(f"  {key}: {payload[key]}")
    _open_in_browser(ctx, node, web, f"/transactions/{encoded}", open_browser)


@node_app.command("match")
def node_match(
    ctx: typer.Context,
    match_id: Annotated[str, typer.Argument(help="Match id to read.")],
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    pgn: Annotated[bool, typer.Option("--pgn", help="Print the certified PGN.")] = False,
) -> None:
    """Print a match's seats, certificate and certified transcript."""
    document = _node_document(node, f"/v1/matches/{quote(match_id, safe='')}")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    typer.echo(f"match:        {_document_text(document, 'match_id')}")
    typer.echo(f"network:      {_document_text(document, 'network')}")
    typer.echo(f"epoch:        {_document_int(document, 'epoch')}")
    typer.echo(f"round:        {_document_int(document, 'round')}")
    typer.echo(f"variant:      {_document_text(document, 'variant')}")
    seats = _document_sequence(document, "seats")
    for seat, address in zip(("white", "black"), seats, strict=False):
        typer.echo(f"{seat + ':':<14}{address}")
    certificate = document.get("certificate")
    if isinstance(certificate, Mapping):
        opening = certificate.get("opening")
        if isinstance(opening, Mapping):
            typer.echo(f"start FEN:    {opening.get('start_fen')}")
            moves = opening.get("moves")
            if isinstance(moves, list) and moves:
                typer.echo(f"opening:      {' '.join(str(move) for move in moves)}")
        control = certificate.get("time_control")
        if isinstance(control, Mapping):
            typer.echo(
                f"time control: {control.get('initial_ms')} ms + "
                f"{control.get('increment_ms')} ms / {control.get('delay_ms')} ms delay"
            )
        typer.echo(f"engine white: {certificate.get('engine_white')}")
        typer.echo(f"engine black: {certificate.get('engine_black')}")
    transcript = document.get("transcript")
    if isinstance(transcript, Mapping):
        result = transcript.get("result")
        typer.echo(f"result:       {result.get('result') if isinstance(result, Mapping) else '?'}")
        if isinstance(result, Mapping):
            typer.echo(f"termination:  {result.get('termination')}")
            typer.echo(f"plies:        {result.get('plies')}")
        if pgn and isinstance(transcript.get("pgn"), str):
            typer.echo(str(transcript["pgn"]))
        else:
            typer.echo("transcript:   stored (use --pgn to print it)")
    else:
        typer.echo("transcript:   not held by this node")


@node_app.command("ratings")
def node_ratings(
    ctx: typer.Context,
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    limit: Annotated[int, typer.Option("--limit", help="Rows to return.")] = 25,
    web: Annotated[
        str | None,
        typer.Option("--web", help="Web explorer base URL; defaults to --node."),
    ] = None,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the explorer page in a browser.")
    ] = False,
) -> None:
    """Print the Glicko-2 miner leaderboard and its distribution."""
    if not 1 <= limit <= 1000:
        _fail("--limit must be between 1 and 1000", code=2)
    document = _node_document(node, f"/v1/ratings?limit={limit}")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    distribution = _document_mapping(document, "distribution")
    typer.echo(f"network:      {_document_text(document, 'network')}")
    typer.echo(f"height:       {_document_int(document, 'height')}")
    typer.echo(f"rated:        {_document_int(distribution, 'rated')}")
    typer.echo(f"mean:         {_document_number(distribution, 'mean'):.1f}")
    typer.echo(f"median:       {_document_number(distribution, 'median'):.1f}")
    buckets = distribution.get("buckets")
    if isinstance(buckets, list):
        for raw in buckets:
            if isinstance(raw, Mapping):
                typer.echo(f"  {raw.get('label')}: {raw.get('count')}")
    miners = _document_sequence(document, "miners")
    typer.echo(f"miners:       {len(miners)}")
    for raw in miners:
        if not isinstance(raw, Mapping):
            continue
        provisional = " (provisional)" if raw.get("provisional") else ""
        typer.echo(
            f"  {_document_int(raw, 'rank'):>3}  {raw.get('address')}  "
            f"{_document_number(raw, 'rating'):.0f} ± "
            f"{_document_number(raw, 'deviation'):.0f}{provisional}"
        )
    _open_in_browser(ctx, node, web, "/ratings", open_browser)


@node_app.command("miner-rating")
def node_miner_rating(
    ctx: typer.Context,
    address: Annotated[str, typer.Argument(help="Miner address to read.")],
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    web: Annotated[
        str | None,
        typer.Option("--web", help="Web explorer base URL; defaults to --node."),
    ] = None,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the explorer page in a browser.")
    ] = False,
) -> None:
    """Print one miner's rating, record and rating history."""
    encoded = quote(address, safe="")
    document = _node_document(node, f"/v1/ratings/{encoded}")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    typer.echo(f"network:      {_document_text(document, 'network')}")
    typer.echo(f"address:      {_document_text(document, 'address')}")
    rank = _optional_int(document, "rank")
    typer.echo(f"rank:         {rank if rank is not None else 'unranked'}")
    typer.echo(
        f"rating:       {_document_number(document, 'rating'):.1f} ± "
        f"{_document_number(document, 'deviation'):.1f}"
    )
    typer.echo(f"volatility:   {_document_number(document, 'volatility'):.6f}")
    typer.echo(f"variant:      {_document_text(document, 'variant')}")
    typer.echo(f"provisional:  {_document_bool(document, 'provisional')}")
    typer.echo(
        f"record:       {_document_int(document, 'wins')}W "
        f"{_document_int(document, 'draws')}D {_document_int(document, 'losses')}L "
        f"in {_document_int(document, 'games')} games"
    )
    history = _document_sequence(document, "history")
    typer.echo(f"history:      {len(history)} periods")
    for raw in history:
        if not isinstance(raw, Mapping):
            continue
        typer.echo(
            f"  epoch {_document_int(raw, 'epoch'):>5} (height "
            f"{_document_int(raw, 'height'):>7})  "
            f"{_document_number(raw, 'rating'):.0f} ± "
            f"{_document_number(raw, 'deviation'):.0f}  "
            f"{raw.get('games')} games"
        )
    _open_in_browser(ctx, node, web, f"/miners/{encoded}", open_browser)


@node_app.command("tokens")
def node_tokens(
    ctx: typer.Context,
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
) -> None:
    """List every token the node serves and this machine's review status."""
    document = _node_document(node, "/v1/tokens")
    network = _resolve_network(ctx, None).network_id
    tokens = _document_sequence(document, "tokens")
    notes = _local_token_notes(ctx)
    if _options(ctx).json_output:
        _echo_json(document)
        return
    served = _document_text(document, "network")
    if served != network:
        _fail(f"node serves {served!r}, but this command is on {network!r}")
    typer.echo(f"network:      {network}")
    typer.echo(f"tokens:       {len(tokens)}")
    for raw in tokens:
        if not isinstance(raw, Mapping):
            continue
        approved = "approved" if raw.get("approved") is not False else "NOT APPROVED"
        local = ", local note" if token_is_locally_approved(raw, notes) else ""
        typer.echo(
            f"  {raw.get('symbol')}: {raw.get('display_name')}  "
            f"ticket {raw.get('ticket') or '-'}  {approved}{local}"
        )
