"""``sccp matchmaker`` commands: run and inspect the relay."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from threading import Event, Thread
from typing import Annotated

import typer

from sccp.config import NetworkParams
from sccp.crypto.wallet import (
    load_wallet,
)
from sccp.errors import SccpError
from sccp.miner.engine_miner import NodeClient
from sccp.miner.epoch_follower import EpochFollower, relay_config_from_chain
from sccp.miner.matchmaker import Matchmaker
from sccp.miner.matchmaker import create_app as create_matchmaker_app

from ._apps import matchmaker_app
from ._node_client import _node_variants
from ._support import _check_network, _fail, _passphrase, _read_json, _resolve_network, _run


def _relay_document(
    config: Path | None,
    roster_source: str | None,
    node: str | None,
    params: NetworkParams,
    *,
    round_number: int | None,
    round_seconds: float | None,
    allow_unwitnessed_rounds: bool,
) -> tuple[dict[str, object], NodeClient | None]:
    """Read the relay policy and, in chain mode, replace its roster from a node."""
    raw_document = _read_json(config) if config is not None else {}
    if not isinstance(raw_document, Mapping):
        _fail(f"{config} must contain a JSON object")
    document = dict(raw_document)
    configured_source = document.get("roster_source", "config")
    if not isinstance(configured_source, str) or configured_source not in ("config", "chain"):
        _fail("roster_source must be 'config' or 'chain'", code=2)
    source = roster_source or configured_source
    if source not in ("config", "chain"):
        _fail("--roster-source must be 'config' or 'chain'", code=2)
    if source == "config" and config is None:
        _fail("--config is required unless --roster-source chain is selected", code=2)
    if source == "chain" and node is None:
        _fail("--roster-source chain requires --node", code=2)
    if round_number is not None:
        document["open_round"] = round_number
    if round_seconds is not None:
        document["round_seconds"] = round_seconds
    if allow_unwitnessed_rounds:
        document["require_witnesses"] = False
    node_client = NodeClient(node) if node is not None else None
    if source == "chain":
        assert node_client is not None
        document = _run(lambda: relay_config_from_chain(node_client, params, policy=document))
    return document, node_client


@matchmaker_app.command("run")
def matchmaker_run(
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            help=(
                "Relay policy JSON: network, beacon, roster and engines. Optional with "
                "--roster-source chain, where the beacon and roster come from the node."
            ),
        ),
    ] = None,
    roster_source: Annotated[
        str | None,
        typer.Option(
            "--roster-source",
            help=(
                "Where the epoch roster comes from: config (default) or chain. chain "
                "requires --node and polls /v1/epochs/{e}; no relay.json roster is read."
            ),
        ),
    ] = None,
    host: Annotated[str, typer.Option("--host", help="Interface to bind.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="Port to bind.")] = 8646,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the config to be for this network."),
    ] = None,
    store: Annotated[
        Path | None,
        typer.Option("--store", help="JSON store that survives a relay restart."),
    ] = None,
    round_number: Annotated[
        int | None,
        typer.Option("--round", help="Open this round at startup."),
    ] = None,
    witness_key: Annotated[
        Path | None,
        typer.Option(
            "--witness-key",
            help="Keyfile whose key signs the relay's clock receipts (its witness identity).",
        ),
    ] = None,
    round_seconds: Annotated[
        float | None,
        typer.Option(
            "--round-seconds",
            help="Open the next round this many seconds after the last one (0 disables).",
        ),
    ] = None,
    sweep_seconds: Annotated[
        float,
        typer.Option(
            "--sweep-seconds",
            help="How often the relay checks clocks and the round schedule.",
        ),
    ] = 1.0,
    node: Annotated[
        str | None,
        typer.Option(
            "--node",
            help=(
                "Follow this node: move the relay onto each later epoch's beacon and "
                "roster as the chain opens it."
            ),
        ),
    ] = None,
    node_poll_seconds: Annotated[
        float,
        typer.Option("--node-poll-seconds", help="How often to ask the node for the tip height."),
    ] = 2.0,
    allow_unwitnessed_rounds: Annotated[
        bool,
        typer.Option(
            "--allow-unwitnessed-rounds",
            help=(
                "Pair even when the epoch has fewer clock witnesses than "
                "clock_witness_quorum plus the match's two seats (devnet only: such "
                "flags cannot be settled)."
            ),
        ),
    ] = False,
    origin: Annotated[
        list[str] | None,
        typer.Option(
            "--origin",
            help=(
                "Browser origin allowed to call this relay (repeatable), e.g. "
                "--origin http://127.0.0.1:8645. Needed only when a web client plays."
            ),
        ),
    ] = None,
) -> None:
    """Serve the matchmaking relay over HTTP (uvicorn).

    The relay runs timed sessions: it starts both clocks when a match activates,
    charges moves against the mover, signs a receipt for every accepted move and
    flags a clock that reaches zero. ``--round-seconds`` adds the round schedule
    on top: round 0 opens at startup and the next round opens on the interval.
    With ``--node`` the relay also follows the chain: the configured epoch is
    only the starting point, and each later epoch the chain opens replaces the
    beacon and roster, so matches always reference the epoch whose proofs the
    chain accepts. ``--roster-source chain`` removes ``relay.json`` from the
    admission path entirely: the relay bootstraps from the node's current
    ``/v1/epochs/{e}`` and keeps following it, so a miner that registers and
    covers an epoch with availability is admitted without an operator edit. The
    relay also counts that epoch's clock witnesses and refuses to pair while the
    count is under ``clock_witness_quorum`` plus the match's own two seats -- the
    players are in that count and neither may witness its own match -- because a
    flag played there could never be settled on chain;
    ``--allow-unwitnessed-rounds`` turns the check off for a devnet that has no
    witness fleet.
    """
    if sweep_seconds <= 0:
        _fail("--sweep-seconds must be positive", code=2)
    if node_poll_seconds <= 0:
        _fail("--node-poll-seconds must be positive", code=2)
    params = _resolve_network(ctx, network)
    document, node_client = _relay_document(
        config,
        roster_source,
        node,
        params,
        round_number=round_number,
        round_seconds=round_seconds,
        allow_unwitnessed_rounds=allow_unwitnessed_rounds,
    )
    witness = None
    if witness_key is not None:
        passphrase = _passphrase(ctx, confirm=False)
        wallet = _run(lambda: load_wallet(witness_key, passphrase))
        _check_network(ctx, network, wallet.network)
        witness = wallet.signer
    state = _run(
        lambda: Matchmaker.from_document(
            document,
            params=params,
            store=store,
            witness_keypair=witness,
            variants=_node_variants(node, params) if node is not None else None,
        )
    )
    typer.echo(
        f"matchmaker on {host}:{port} for {params.network_id} epoch {state.beacon.epoch} "
        f"({len(state.matches())} matches, round {state.current_round}, "
        f"witness {state.witness or 'none'})"
    )
    stop = Event()

    def service() -> None:  # pragma: no cover - runs in the uvicorn process
        while not stop.wait(sweep_seconds):
            try:
                flagged = state.sweep()
                for match_id in flagged:
                    typer.echo(f"clock flagged: {match_id}")
                opened = state.maybe_open_next_round(state.round_seconds)
                if opened:
                    typer.echo(f"opened round {state.current_round} with {len(opened)} matches")
            except SccpError as exc:
                typer.echo(f"relay sweep failed: {exc}", err=True)
            except Exception as exc:  # pragma: no cover - a background thread must survive
                typer.echo(f"relay sweep crashed: {exc}", err=True)

    thread = Thread(target=service, name="relay-service", daemon=True)
    thread.start()
    follower: EpochFollower | None = None
    follower_thread: Thread | None = None
    if node_client is not None:
        follower = _run(lambda: EpochFollower(params=params, matchmaker=state, node=node_client))

        def follow() -> None:  # pragma: no cover - runs in the relay process
            assert follower is not None
            while not stop.wait(node_poll_seconds):
                try:
                    advance = follower.step()
                except SccpError as exc:
                    typer.echo(f"epoch follower failed: {exc}", err=True)
                    continue
                if advance is not None:
                    typer.echo(f"relay moved to {advance.describe()}")

        follower_thread = Thread(target=follow, name="epoch-follower", daemon=True)
        follower_thread.start()
    import uvicorn

    try:
        uvicorn.run(
            create_matchmaker_app(state, origins=tuple(origin or ())),
            host=host,
            port=port,
        )
    finally:
        stop.set()
        thread.join(timeout=5)
        if follower_thread is not None:
            follower_thread.join(timeout=5)
        if node_client is not None:
            node_client.close()
