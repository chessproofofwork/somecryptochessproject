"""``sccp witness`` commands: run an independent clock witness."""

from __future__ import annotations

from pathlib import Path
from threading import Event, Thread
from typing import Annotated

import typer

from sccp.chain.tx import txid
from sccp.crypto.wallet import (
    load_wallet,
)
from sccp.wallet.service import WalletService
from sccp.witness import WitnessService, create_witness_app

from ._apps import witness_app
from ._node_client import _local_node, _node_variants
from ._support import (
    DEFAULT_NODE_URL,
    _check_network,
    _echo_json,
    _fail,
    _options,
    _passphrase,
    _resolve_network,
    _run,
    _submit_transaction,
    _witness_keys,
)


@witness_app.command("register")
def witness_register(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile registering as a clock witness.")],
    node: Annotated[
        str | None,
        typer.Option("--node", help="Node base URL that receives the transaction."),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
) -> None:
    """Register a clock witness.

    A witness seat is standing and bond-free: it counts toward
    ``clock_witness_quorum`` for as long as the record exists, and running this
    again for the same key refreshes it for the fee (docs/design/NO_BOND.md §3).
    Clock duty is also folded into the miner set, so any registered miner can sign
    receipts; a dedicated witness key still works and costs only the fee.
    """
    passphrase = _passphrase(ctx, confirm=False)
    wallet = _run(lambda: load_wallet(key, passphrase))
    _check_network(ctx, network, wallet.network)
    params = wallet.network_params
    with _local_node(ctx, params.network_id) as service:
        tx = _run(
            lambda: WalletService(
                params, service.chain.state, chain=service.chain
            ).build_register_witness(wallet.signer)
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    payload = {
        "txid": txid(tx),
        "network": params.network_id,
        "witness": wallet.address,
        "accepted": receipt.get("accepted"),
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(f"registered {wallet.address} as a standing clock witness")
    typer.echo(f"txid: {payload['txid']}")


@witness_app.command("run")
def witness_run(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile the witness signs with.")],
    relay: Annotated[
        str,
        typer.Option("--relay", help="Matchmaking relay to observe."),
    ] = "http://127.0.0.1:8646",
    node: Annotated[
        str | None,
        typer.Option(
            "--node",
            help="Node base URL; its /v1/tokens registry teaches the witness custom tokens.",
        ),
    ] = None,
    host: Annotated[str, typer.Option("--host", help="Interface to bind.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="Port to bind.")] = 8647,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
    relay_witness_key: Annotated[
        list[str] | None,
        typer.Option(
            "--relay-witness-key",
            help="Public key (hex) of a witness whose receipts to verify (repeatable).",
        ),
    ] = None,
    relay_witness_key_file: Annotated[
        list[Path] | None,
        typer.Option(
            "--relay-witness-key-file",
            help="File holding a witness's hybrid public key (repeatable).",
        ),
    ] = None,
    poll_seconds: Annotated[
        float,
        typer.Option("--poll-seconds", help="Seconds between relay polls."),
    ] = 2.0,
) -> None:
    """Observe a relay and publish evidence signed with this key.

    The witness is read-only towards the relay: it fetches every open match's
    receipts, checks the clock arithmetic with the protocol's own verifier, and
    co-signs what it observed. Its bundle is served on
    ``GET /v1/matches/{id}/receipts``, so ``sccp miner run --witness-url`` can
    settle a timeout even when the relay cannot produce the evidence itself.

    ``--relay-witness-key``/``--relay-witness-key-file`` name the keys whose
    signatures the witness checks before adding its own. A receipt carrying no
    signature at all is signed anyway and reported: that is a relay running
    without ``--witness-key``, which attests to nothing on its own.
    """
    if poll_seconds <= 0:
        _fail("--poll-seconds must be positive", code=2)
    params = _resolve_network(ctx, network)
    passphrase = _passphrase(ctx, confirm=False)
    wallet = _run(lambda: load_wallet(key, passphrase))
    _check_network(ctx, network, wallet.network)
    trusted = dict(_witness_keys(params, relay_witness_key or [], relay_witness_key_file or []))
    variants = _node_variants(node, params) if node is not None else None
    service = WitnessService(
        params,
        wallet.signer,
        relay_url=relay,
        relay_keys=trusted,
        variants=variants,
    )
    state = service.status()
    typer.echo(
        f"witness {state['address']} on {params.network_id} watching {relay} "
        f"({len(trusted)} trusted key(s), quorum {params.clock_witness_quorum})"
    )
    stop = Event()

    def follow() -> None:  # pragma: no cover - runs in the uvicorn process
        while not stop.wait(poll_seconds):
            try:
                signed = service.poll()
            except Exception as exc:
                # ``poll`` swallows relay trouble itself, so anything reaching
                # here is a bug. Letting it end the thread would leave the API
                # up and answering /v1/status while nothing was ever signed
                # again -- a witness that looks healthy and attests to nothing.
                typer.echo(f"witness poll failed: {exc}", err=True)
                continue
            for match_id in signed:
                typer.echo(f"signed receipts for {match_id}", err=True)

    service.poll()
    thread = Thread(target=follow, name="witness-poll", daemon=True)
    thread.start()
    import uvicorn

    try:
        uvicorn.run(create_witness_app(service), host=host, port=port)
    finally:
        stop.set()
        thread.join(timeout=5)
        service.close()
