"""``sccp witness`` commands: run an independent clock witness."""

from __future__ import annotations

from pathlib import Path
from threading import Event, Thread
from typing import Annotated

import typer

from sccp.chain.tx import txid
from sccp.config import coins_to_units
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
    _coins,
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
    bond: Annotated[
        int,
        typer.Option("--bond", help="Bond to lock, in whole coins; defaults to the network's."),
    ] = 0,
    node: Annotated[
        str | None,
        typer.Option("--node", help="Node base URL that receives the transaction."),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
) -> None:
    """Register a clock witness, or renew the seat this key already holds.

    A witness seat lasts ``registration_epochs``. Below ``clock_witness_quorum``
    active witnesses a flag cannot settle, so the relay refuses to pair: a fleet
    that lets its seats lapse stops being able to play a game whose result would
    reach the chain. Running this again for the same key is the renewal -- the
    chain carries the bond the seat already holds and locks only an increase, so
    the cost of keeping a seat alive is the fee.
    """
    passphrase = _passphrase(ctx, confirm=False)
    wallet = _run(lambda: load_wallet(key, passphrase))
    _check_network(ctx, network, wallet.network)
    params = wallet.network_params
    with _local_node(ctx, params.network_id) as service:
        state = service.chain.state
        existing = state.witnesses.get(wallet.address)
        tx = _run(
            lambda: WalletService(params, state, chain=service.chain).build_register_witness(
                wallet.signer,
                bond=coins_to_units(bond) if bond else None,
            )
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    bond_field = tx.payload.get("bond")
    if not isinstance(bond_field, int):  # the builder always locks a bond
        _fail("the built registration carries no bond")
    locked = bond_field
    carried = existing.bond if existing is not None else 0
    payload = {
        "txid": txid(tx),
        "network": params.network_id,
        "witness": wallet.address,
        "bond": locked,
        "carried_bond": carried,
        "renewal": existing is not None,
        "registration_epochs": params.registration_epochs,
        "accepted": receipt.get("accepted"),
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    if existing is None:
        typer.echo(
            f"registered {wallet.address} as a clock witness with a {_coins(locked)} bond "
            f"for {params.registration_epochs} epoch(s)"
        )
    else:
        typer.echo(
            f"renewed the witness seat of {wallet.address}: {_coins(carried)} bond carried, "
            f"{_coins(locked - carried)} added, {params.registration_epochs} epoch(s) from now"
        )
    typer.echo(f"txid: {payload['txid']}")


@witness_app.command("unregister")
def witness_unregister(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile to release the seat of.")],
    node: Annotated[
        str | None,
        typer.Option("--node", help="Node base URL that receives the transaction."),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
) -> None:
    """Stop witnessing and start unbonding the seat's bond.

    A witness seat locks its bond and nothing returns it on its own: the miner
    ``unregister`` needs a registration lease, which a witness-only key never
    has. This starts ``unbond_delay``; the bond itself moves back to spendable
    with a later ``sccp witness withdraw``, so evidence against the seat can
    still land in between.

    The seat keeps signing for the rest of the current epoch and drops out of
    ``active_witnesses`` at the boundary, so stopping does not change the quorum
    a flag in flight is settled against.
    """
    passphrase = _passphrase(ctx, confirm=False)
    wallet = _run(lambda: load_wallet(key, passphrase))
    _check_network(ctx, network, wallet.network)
    params = wallet.network_params
    with _local_node(ctx, params.network_id) as service:
        state = service.chain.state
        record = state.witnesses.get(wallet.address)
        bond = record.bond if record is not None else state.account(wallet.address).bonded
        tx = _run(
            lambda: WalletService(params, state, chain=service.chain).build_unregister_witness(
                wallet.signer
            )
        )
        unbonding_height = state.height + 1 + params.unbond_delay
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    payload = {
        "txid": txid(tx),
        "network": params.network_id,
        "witness": wallet.address,
        "bond": bond,
        "unbond_delay": params.unbond_delay,
        "withdraw_after_height": unbonding_height,
        "accepted": receipt.get("accepted"),
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(f"unregistered the witness seat of {wallet.address}")
    typer.echo(
        f"{_coins(bond)} bond starts unbonding; withdraw it with "
        f"`sccp witness withdraw --key {key}` at height {unbonding_height}"
    )
    typer.echo(f"txid: {payload['txid']}")


@witness_app.command("withdraw")
def witness_withdraw(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile whose bond to withdraw.")],
    node: Annotated[
        str | None,
        typer.Option("--node", help="Node base URL that receives the transaction."),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
) -> None:
    """Move an unbonded clock-witness bond back to spendable.

    The second half of ``sccp witness unregister``: once ``unbond_delay`` blocks
    have passed, this pays the whole bonded balance back and drops the witness
    record. Run it before the delay and the chain refuses, saying which height
    the bond frees at.
    """
    passphrase = _passphrase(ctx, confirm=False)
    wallet = _run(lambda: load_wallet(key, passphrase))
    _check_network(ctx, network, wallet.network)
    params = wallet.network_params
    with _local_node(ctx, params.network_id) as service:
        state = service.chain.state
        bonded = state.account(wallet.address).bonded
        tx = _run(
            lambda: WalletService(params, state, chain=service.chain).build_withdraw_bond(
                wallet.signer
            )
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    payload = {
        "txid": txid(tx),
        "network": params.network_id,
        "witness": wallet.address,
        "bond": bonded,
        "accepted": receipt.get("accepted"),
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(f"withdrew the {_coins(bonded)} bond of {wallet.address} to its spendable balance")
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
            for match_id in service.poll():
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
