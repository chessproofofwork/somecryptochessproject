"""``sccp chain`` commands: read the chain stored in ``--data-dir``."""

from __future__ import annotations

from typing import Annotated

import typer

from ._apps import chain_app
from ._node_client import _local_node
from ._support import _coins, _echo_json, _fail, _options, _resolve_network


@chain_app.command("info")
def chain_info(
    ctx: typer.Context,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the database to belong to this network."),
    ] = None,
) -> None:
    """Print height, tip, genesis and the current difficulty target."""
    with _local_node(ctx, network) as service:
        status = service.status()
        difficulty = service.difficulty()
    if _options(ctx).json_output:
        _echo_json(
            {
                **status.model_dump(mode="json"),
                "difficulty": difficulty.model_dump(mode="json"),
            }
        )
        return
    typer.echo(f"network: {status.network} (protocol {status.protocol_version})")
    typer.echo(f"height: {status.height}")
    typer.echo(f"tip: {status.tip_hash}")
    typer.echo(f"genesis: {status.genesis_hash}")
    typer.echo(
        f"target: wins_required {difficulty.wins_required}, seal_bits {difficulty.seal_bits} "
        f"(retarget every {difficulty.retarget_interval} blocks)"
    )


@chain_app.command("blocks")
def chain_blocks(
    ctx: typer.Context,
    limit: Annotated[int, typer.Option("--limit", help="How many recent blocks to print.")] = 10,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the database to belong to this network."),
    ] = None,
) -> None:
    """List the most recent blocks on the adopted branch."""
    if limit < 1:
        _fail("--limit must be at least 1", code=2)
    with _local_node(ctx, network) as service:
        stored = service.chain.main_chain()[-limit:]
        rows = [
            {
                "height": item.height,
                "hash": item.block_hash,
                "timestamp": item.header.timestamp,
                "epoch": item.header.epoch,
                "transactions": len(item.block.transactions),
                "proofs": len(item.block.proofs),
            }
            for item in stored
        ]
    if _options(ctx).json_output:
        _echo_json(rows)
        return
    for row in rows:
        typer.echo(
            f"{row['height']:>6} {row['hash']} ts={row['timestamp']} epoch={row['epoch']} "
            f"{row['transactions']}tx {row['proofs']}proofs"
        )


@chain_app.command("account")
def chain_account(
    ctx: typer.Context,
    address: Annotated[str, typer.Argument(help="Address to inspect.")],
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the database to belong to this network."),
    ] = None,
) -> None:
    """Print balance, bond, nonce and registration for one address."""
    params = _resolve_network(ctx, network)
    with _local_node(ctx, params.network_id) as service:
        account = service.account(address)
    if _options(ctx).json_output:
        _echo_json(account.model_dump(mode="json"))
        return
    typer.echo(f"{account.address} ({params.network_id})")
    typer.echo(
        f"total {_coins(account.total)}: spendable {_coins(account.balance)}, "
        f"bonded {_coins(account.bonded)}, immature {_coins(account.immature)}"
    )
    typer.echo(f"nonce {account.nonce}")
    if account.registered_until_epoch is not None:
        typer.echo(
            f"registered until epoch {account.registered_until_epoch} "
            f"({account.engine}, {account.endpoint})"
        )
    else:
        typer.echo("not registered")


@chain_app.command("verify")
def chain_verify(
    ctx: typer.Context,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the database to belong to this network."),
    ] = None,
) -> None:
    """Replay every stored block through full validation and report the tip."""
    with _local_node(ctx, network) as service:
        payload = {
            "network": service.params.network_id,
            "ok": True,
            "blocks": len(service.chain.main_chain()),
            "height": service.height,
            "tip_hash": service.tip_hash,
            "genesis_hash": service.genesis_hash,
        }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(
        f"ok: {payload['blocks']} blocks replay to height {payload['height']} "
        f"({payload['tip_hash']})"
    )
