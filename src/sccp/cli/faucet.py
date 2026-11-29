"""``sccp faucet`` commands: send testnet coins from the public faucet."""

from __future__ import annotations

from typing import Annotated

import typer

from sccp.chain.genesis import faucet_keypair
from sccp.chain.tx import txid
from sccp.config import (
    coins_to_units,
)
from sccp.crypto.address import encode_address
from sccp.errors import WalletServiceError

from ._apps import faucet_app
from ._node_client import _account_source
from ._support import (
    DEFAULT_NODE_URL,
    _coins,
    _echo_json,
    _fail,
    _options,
    _require_test_network,
    _resolve_network,
    _run,
    _submit_transaction,
    _warn_empty_chain,
)


@faucet_app.command("send")
def faucet_send(
    ctx: typer.Context,
    to: Annotated[str, typer.Option("--to", help="Recipient address.")],
    amount: Annotated[int, typer.Option("--amount", help="Amount to send, in whole coins.")] = 1000,
    node: Annotated[
        str | None,
        typer.Option(
            "--node",
            help="Node that reports the faucet's balance and nonce and receives the transfer.",
        ),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Test network whose faucet sends the coins."),
    ] = None,
) -> None:
    """Send testnet coins from the network's documented faucet key."""
    params = _resolve_network(ctx, network)
    _require_test_network(params)
    keypair = _run(lambda: faucet_keypair(params.network_id))
    sender = encode_address(keypair.public_key_bytes, params)
    with _account_source(ctx, params, sender, node) as accounts:
        try:
            tx = _run(lambda: accounts.service.build_transfer(keypair, to, coins_to_units(amount)))
        except WalletServiceError as exc:
            if accounts.chain_height == 0:
                _warn_empty_chain(_options(ctx).data_dir / "chain.sqlite")
            _fail(str(exc))
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    payload = {
        "txid": txid(tx),
        "network": params.network_id,
        "from": sender,
        "to": to,
        "amount": coins_to_units(amount),
        "accepted": receipt.get("accepted"),
        "source": accounts.origin,
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(f"faucet sent {_coins(coins_to_units(amount))} to {to}")
    typer.echo(f"txid: {payload['txid']}")
