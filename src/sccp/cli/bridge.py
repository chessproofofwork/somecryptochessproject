"""``sccp bridge`` commands: ETH/ZQWX orders and HTLCs."""

from __future__ import annotations

import secrets
import time
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path
from typing import Annotated

import typer

from sccp.bridge import (
    EthEnvironment,
    OrderError,
    bridge_environment,
    sccp_timelock_height,
    sign_cancel,
    sign_order,
    sign_take,
)
from sccp.bridge.eth import (
    assert_environment,
    check_eth_timelock,
    claim_eth,
    get_lock,
    lock_eth,
    read_private_key_file,
    refund_eth,
)
from sccp.bridge.evm import eth_address as derive_eth_address
from sccp.chain.state import HtlcRecord
from sccp.chain.tx import htlc_id
from sccp.config import (
    NetworkParams,
    coins_to_units,
)
from sccp.errors import SccpError

from ._apps import bridge_app
from ._node_client import _account_source, _node_document, _report_transaction, _transaction_summary
from ._support import (
    DEFAULT_NODE_URL,
    _coins,
    _document_int,
    _document_text,
    _echo_json,
    _fail,
    _options,
    _resolve_network,
    _run,
    _submit_transaction,
    _wallet_for,
)


def _bridge_environment_for(
    params: NetworkParams,
) -> EthEnvironment:
    """Resolve the bridge environment, turning a ValueError into a CLI error."""
    try:
        return bridge_environment(params)
    except ValueError as exc:
        _fail(str(exc))
    raise AssertionError("unreachable")


def _eth_endpoint(
    ctx: typer.Context,
    *,
    node: str | None,
    network: str | None,
    rpc_url: str | None,
    contract: str | None,
    confirmations: int | None,
) -> tuple[EthEnvironment, str, str, int]:
    """Resolve and verify the RPC, contract and confirmation policy for an ETH action."""
    params = _resolve_network(ctx, network)
    environment = _bridge_environment_for(params)
    document = _node_document(node, "/v1/bridge")
    if _document_text(document, "network") != params.network_id:
        _fail("the node answers for a different network")
    document_rpc = document.get("eth_rpc_url")
    resolved_rpc = rpc_url or (document_rpc if isinstance(document_rpc, str) else None)
    resolved_rpc = resolved_rpc or environment.rpc_url
    if resolved_rpc is None:
        _fail(
            f"no {environment.chain_name} RPC is configured; set SCCP_ETH_RPC_URL or pass --rpc-url"
        )
    document_contract = document.get("eth_htlc_contract")
    resolved_contract = contract or (
        document_contract if isinstance(document_contract, str) else None
    )
    if resolved_contract is None:
        _fail(
            f"no {environment.chain_name} HTLC contract is configured; set "
            "SCCP_ETH_HTLC_CONTRACT on the node or pass --contract"
        )
    resolved_confirmations = (
        confirmations if confirmations is not None else _document_int(document, "eth_confirmations")
    )
    assert_environment(environment, url=resolved_rpc)
    return environment, resolved_rpc, resolved_contract, resolved_confirmations


def _eth_signer(key_file: Path | None, sender: str | None) -> tuple[int | None, str]:
    """Resolve who pays for an ETH transaction and return ``(private_key, address)``.

    ``--eth-key-file`` signs locally, so the RPC never needs an unlocked
    account; the address then comes from the key, and a ``--from`` that names
    anything else is refused rather than silently ignored. Without a key file
    the endpoint signs from an account it has unlocked, and ``--from`` is
    required because the CLI cannot know which one that is.
    """
    if key_file is None:
        if sender is None:
            _fail("pass --from (an unlocked RPC account) or --eth-key-file", code=2)
        return None, sender
    private_key = _run(lambda: read_private_key_file(key_file))
    derived = derive_eth_address(private_key)
    if sender is not None and sender.lower() != derived:
        _fail(f"{key_file} controls {derived}, not --from {sender}", code=2)
    return private_key, derived


@bridge_app.command("info")
def bridge_info(
    ctx: typer.Context,
    node: Annotated[str | None, typer.Option("--node", help="Node that serves /v1/bridge.")] = None,
) -> None:
    """Show the Ethereum environment this node is paired with."""
    document = _node_document(node, "/v1/bridge")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    typer.echo(
        f"{document.get('network')} -> {document.get('eth_chain_name')} "
        f"(chain {document.get('eth_chain_id')})"
    )
    typer.echo(f"contract: {document.get('eth_htlc_contract') or 'not configured'}")
    typer.echo(f"rpc: {document.get('eth_rpc_url') or 'not configured'}")
    typer.echo(
        f"confirmations: {document.get('eth_confirmations')} "
        f"sccp margin: {document.get('sccp_margin')}"
    )


@bridge_app.command("orders")
def bridge_orders(
    ctx: typer.Context,
    maker: Annotated[
        str | None, typer.Option("--maker", help="Filter by maker SCCP address.")
    ] = None,
    node: Annotated[
        str | None, typer.Option("--node", help="Node that serves the order book.")
    ] = None,
) -> None:
    """List open sell-ZQWX orders, best price first."""
    path = "/v1/orders" if maker is None else f"/v1/orders?maker_sccp={maker}"
    document = _node_document(node, path)
    if _options(ctx).json_output:
        _echo_json(document)
        return
    rows = document.get("orders")
    if not isinstance(rows, list) or not rows:
        typer.echo("no open orders")
        return
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        typer.echo(
            f"{row.get('order_id')} {_coins(int(row.get('give_amount', 0)))} ZQWX "
            f"for {row.get('want_amount')} wei maker {row.get('maker_sccp')}"
        )


@bridge_app.command("order")
def bridge_order(
    ctx: typer.Context,
    order_id: Annotated[str, typer.Option("--order-id", help="Order id to inspect.")],
    node: Annotated[
        str | None, typer.Option("--node", help="Node that serves the order book.")
    ] = None,
) -> None:
    """Show one order and its take, if a taker has locked ETH."""
    document = _node_document(node, f"/v1/orders/{order_id}")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    order = document.get("order")
    if not isinstance(order, Mapping):
        _fail("the node returned no order")
    typer.echo(
        f"{order_id} {_coins(int(order.get('give_amount', 0)))} ZQWX for "
        f"{order.get('want_amount')} wei"
    )
    take = document.get("take")
    if isinstance(take, Mapping):
        typer.echo(f"take: {take.get('take_id')}")
        typer.echo(f"  taker ZQWX {take.get('taker_sccp')}")
        typer.echo(f"  taker ETH  {take.get('taker_eth')}")
        typer.echo(f"  hashlock   {take.get('hashlock')}")
        typer.echo(f"  ETH tx     {take.get('eth_tx_hash')}")
        typer.echo(f"  ETH lock   {take.get('eth_timelock')}")
        typer.echo(f"  ZQWX lock  {take.get('sccp_timelock_height')}")
    else:
        typer.echo("take: none")


@bridge_app.command("htlcs")
def bridge_htlcs(
    ctx: typer.Context,
    address: Annotated[str | None, typer.Option("--address", help="Filter by participant.")] = None,
    hashlock: Annotated[str | None, typer.Option("--hashlock", help="Filter by hashlock.")] = None,
    node: Annotated[str | None, typer.Option("--node", help="Node that serves the locks.")] = None,
) -> None:
    """List SCCP HTLCs involving an address or one hashlock."""
    query = []
    if address is not None:
        query.append(f"address={address}")
    if hashlock is not None:
        query.append(f"hashlock={hashlock}")
    path = "/v1/htlcs" + ("?" + "&".join(query) if query else "")
    document = _node_document(node, path)
    if _options(ctx).json_output:
        _echo_json(document)
        return
    rows = document.get("htlcs")
    if not isinstance(rows, list) or not rows:
        typer.echo("no locks")
        return
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        typer.echo(
            f"{row.get('htlc_id')} {row.get('status')} {row.get('amount')} "
            f"lock {row.get('timelock_height')} "
            f"{row.get('sender')} -> {row.get('beneficiary')}"
        )


@bridge_app.command("secret")
def bridge_secret(ctx: typer.Context) -> None:
    """Generate a 32-byte preimage and its SHA-256 hashlock."""
    preimage = secrets.token_hex(32)
    digest = sha256(bytes.fromhex(preimage)).hexdigest()
    if _options(ctx).json_output:
        _echo_json({"preimage": preimage, "hashlock": digest})
        return
    typer.echo(f"preimage: {preimage}")
    typer.echo(f"hashlock: {digest}")


@bridge_app.command("sell")
def bridge_sell(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Maker's SCCP keyfile.")],
    eth_address: Annotated[str, typer.Option("--eth-address", help="Maker's Ethereum address.")],
    amount: Annotated[int, typer.Option("--amount", help="ZQWX to sell, in whole coins.")],
    price_wei: Annotated[
        str,
        typer.Option("--price-wei", help="ETH price as a positive wei decimal string."),
    ],
    expiry_hours: Annotated[
        float,
        typer.Option("--expiry-hours", help="How long the order stays open."),
    ] = 24.0,
    min_sccp_timelock: Annotated[
        int | None,
        typer.Option("--min-sccp-timelock", help="Minimum SCCP timelock height."),
    ] = None,
    nonce: Annotated[
        int | None,
        typer.Option("--order-nonce", help="Order nonce (default: current milliseconds)."),
    ] = None,
    node: Annotated[str | None, typer.Option("--node", help="Node that accepts the order.")] = None,
    network: Annotated[str | None, typer.Option("--network", help="Require this network.")] = None,
) -> None:
    """Publish a signed order to sell ZQWX for ETH."""
    if amount <= 0:
        _fail("--amount must be positive", code=2)
    if expiry_hours <= 0:
        _fail("--expiry-hours must be positive", code=2)
    params = _resolve_network(ctx, network)
    wallet = _wallet_for(ctx, key, network)
    bridge = _node_document(node, "/v1/bridge")
    if bridge.get("configured") is not True:
        _fail(
            "the node has no Ethereum HTLC contract configured; set "
            "SCCP_ETH_HTLC_CONTRACT before publishing an order"
        )
    give_amount = coins_to_units(amount)
    account = _node_document(node, f"/v1/accounts/{wallet.address}")
    if _document_int(account, "balance") < give_amount + params.min_fee:
        _fail(
            f"{wallet.address} holds {_coins(_document_int(account, 'balance'))} ZQWX; "
            f"the order needs {_coins(give_amount + params.min_fee)}"
        )
    status = _node_document(node, "/v1/status")
    minimum = min_sccp_timelock or _document_int(status, "height") + 1
    order = _run(
        lambda: sign_order(
            wallet.signer,
            params,
            maker_eth=eth_address,
            give_amount=give_amount,
            want_amount=price_wei,
            min_sccp_timelock=minimum,
            expiry=int(time.time()) + int(expiry_hours * 3600),
            nonce=nonce if nonce is not None else int(time.time() * 1000),
        )
    )
    accepted = _node_document(node, "/v1/orders", order.model_dump(mode="json"))
    if _options(ctx).json_output:
        _echo_json({**accepted, "order": order.model_dump(mode="json")})
        return
    typer.echo(f"published order {_document_text(accepted, 'order_id')}")
    typer.echo(f"  {_coins(give_amount)} ZQWX for {price_wei} wei")


@bridge_app.command("take")
def bridge_take(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Taker's SCCP keyfile.")],
    order_id: Annotated[str, typer.Option("--order-id", help="Order to take.")],
    eth_address: Annotated[str, typer.Option("--eth-address", help="Taker's Ethereum address.")],
    hashlock: Annotated[str, typer.Option("--hashlock", help="SHA-256 of the shared preimage.")],
    eth_timelock: Annotated[
        int,
        typer.Option(
            "--eth-timelock",
            help=(
                "ETH unlock time, Unix seconds. Must be in the future and at most "
                "seven days away: EthHtlc, the order book and this command all cap it."
            ),
        ),
    ],
    eth_tx_hash: Annotated[str, typer.Option("--eth-tx-hash", help="The lock transaction hash.")],
    sccp_timelock: Annotated[
        int | None,
        typer.Option("--sccp-timelock-height", help="ZQWX expiry height (default: safe maximum)."),
    ] = None,
    nonce: Annotated[
        int | None,
        typer.Option("--take-nonce", help="Take nonce (default: current milliseconds)."),
    ] = None,
    node: Annotated[str | None, typer.Option("--node", help="Node that accepts the take.")] = None,
    network: Annotated[str | None, typer.Option("--network", help="Require this network.")] = None,
) -> None:
    """Publish the take after locking the ETH leg."""
    params = _resolve_network(ctx, network)
    # The node refuses a take whose ETH leg is past the cap, and there is nothing
    # to sign in that case: check first, as `bridge eth-lock` does, so a lock made
    # from a stale plan fails before a document is built. The node re-checks the
    # same bound, because a lock near the ceiling can cross it while the taker
    # waits for confirmations.
    try:
        check_eth_timelock(eth_timelock, int(time.time()))
    except SccpError as exc:
        _fail(str(exc))
    wallet = _wallet_for(ctx, key, network)
    detail = _node_document(node, f"/v1/orders/{order_id}")
    order = detail.get("order")
    if not isinstance(order, Mapping):
        _fail(f"order {order_id} is not open")
    environment = _bridge_environment_for(params)
    if sccp_timelock is None:
        status = _node_document(node, "/v1/status")
        minimum = _document_int(order, "min_sccp_timelock")
        try:
            sccp_timelock = sccp_timelock_height(
                _document_int(status, "height"),
                eth_timelock,
                int(time.time()),
                params.target_block_seconds,
                environment.sccp_margin,
                minimum,
            )
        except OrderError as exc:
            _fail(str(exc))
    take = _run(
        lambda: sign_take(
            wallet.signer,
            params,
            order=order_id,
            taker_eth=eth_address,
            hashlock=hashlock,
            eth_timelock=eth_timelock,
            sccp_timelock_height=sccp_timelock,
            eth_tx_hash=eth_tx_hash,
            nonce=nonce if nonce is not None else int(time.time() * 1000),
        )
    )
    accepted = _node_document(node, f"/v1/orders/{order_id}/takes", take.model_dump(mode="json"))
    if _options(ctx).json_output:
        _echo_json({**accepted, "take": take.model_dump(mode="json")})
        return
    typer.echo(f"published take {_document_text(accepted, 'take_id')}")
    typer.echo(f"  SCCP timelock height {sccp_timelock}; ETH timelock {eth_timelock}")


@bridge_app.command("cancel")
def bridge_cancel(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Maker's SCCP keyfile.")],
    order: Annotated[str, typer.Option("--order-id", help="Order to withdraw.")],
    node: Annotated[
        str | None, typer.Option("--node", help="Node that accepts the cancel.")
    ] = None,
    network: Annotated[str | None, typer.Option("--network", help="Require this network.")] = None,
) -> None:
    """Withdraw an untaken order with the maker's own signature.

    The node needs no operator credential: a cancel is signed by the same hybrid
    key that signed the order. A taken order cannot be withdrawn, because the
    taker's ETH is locked against it; that swap runs to its claim or timelock.
    """
    params = _resolve_network(ctx, network)
    wallet = _wallet_for(ctx, key, network)
    detail = _node_document(node, f"/v1/orders/{order}")
    open_order = detail.get("order")
    if not isinstance(open_order, Mapping):
        _fail(f"order {order} is not open")
    if open_order.get("maker_sccp") != wallet.address:
        _fail(f"{wallet.address} is not the maker of order {order}")
    cancel = _run(lambda: sign_cancel(wallet.signer, params, order=order))
    accepted = _node_document(node, f"/v1/orders/{order}/cancels", cancel.model_dump(mode="json"))
    if _options(ctx).json_output:
        _echo_json({**accepted, "cancel": cancel.model_dump(mode="json")})
        return
    if accepted.get("removed") is True:
        typer.echo(f"withdrew order {order}")
    else:
        typer.echo(f"order {order} was already gone; nothing to withdraw")


@bridge_app.command("htlc")
def bridge_htlc(
    ctx: typer.Context,
    htlc_id_value: Annotated[str, typer.Option("--htlc-id", help="Lock id to inspect.")],
    node: Annotated[str | None, typer.Option("--node", help="Node that serves the lock.")] = None,
) -> None:
    """Show one SCCP HTLC, including the preimage once claimed."""
    document = _node_document(node, f"/v1/htlcs/{htlc_id_value}")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    for key in (
        "htlc_id",
        "status",
        "sender",
        "beneficiary",
        "hashlock",
        "timelock_height",
        "amount",
        "created_at_height",
        "closed_at_height",
        "preimage",
    ):
        typer.echo(f"{key}: {document.get(key)}")


@bridge_app.command("lock")
def bridge_lock(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="SCCP keyfile that locks the funds.")],
    hashlock: Annotated[str, typer.Option("--hashlock", help="SHA-256 of the shared preimage.")],
    timelock_height: Annotated[
        int,
        typer.Option("--timelock-height", help="Absolute SCCP height after which refund is valid."),
    ],
    beneficiary: Annotated[str, typer.Option("--beneficiary", help="SCCP address that may claim.")],
    amount: Annotated[int, typer.Option("--amount", help="Amount to lock, in whole coins.")],
    asset: Annotated[
        str | None,
        typer.Option("--asset", help="Asset id/name/symbol (omit for ZQWX)."),
    ] = None,
    fee: Annotated[int | None, typer.Option("--fee", help="Fee in base units.")] = None,
    node: Annotated[
        str | None, typer.Option("--node", help="Node that receives the transaction.")
    ] = None,
    network: Annotated[str | None, typer.Option("--network", help="Require this network.")] = None,
) -> None:
    """Lock ZQWX under a hashlock for a bridge counterparty."""
    if amount <= 0:
        _fail("--amount must be positive", code=2)
    params = _resolve_network(ctx, network)
    wallet = _wallet_for(ctx, key, network)
    with _account_source(ctx, params, wallet.address, node) as accounts:
        tx = _run(
            lambda: accounts.service.build_htlc_lock(
                wallet.signer,
                hashlock=hashlock,
                timelock_height=timelock_height,
                beneficiary=beneficiary,
                amount=coins_to_units(amount),
                fee=fee,
                asset=asset,
            )
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    payload = {**_transaction_summary(tx, receipt), "htlc_id": htlc_id(tx.sender, tx.nonce)}
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(f"locked {_coins(coins_to_units(amount))}")
    typer.echo(f"htlc: {payload['htlc_id']}")
    typer.echo(f"txid: {payload['txid']}")


@bridge_app.command("claim")
def bridge_claim(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Beneficiary's SCCP keyfile.")],
    htlc_id_value: Annotated[str, typer.Option("--htlc-id", help="Lock id to claim.")],
    preimage: Annotated[
        str, typer.Option("--preimage", help="32-byte secret that opens the lock.")
    ],
    fee: Annotated[int | None, typer.Option("--fee", help="Fee in base units.")] = None,
    node: Annotated[
        str | None, typer.Option("--node", help="Node that receives the transaction.")
    ] = None,
    network: Annotated[str | None, typer.Option("--network", help="Require this network.")] = None,
) -> None:
    """Claim ZQWX and reveal the preimage."""
    params = _resolve_network(ctx, network)
    wallet = _wallet_for(ctx, key, network)
    document = _node_document(node, f"/v1/htlcs/{htlc_id_value}")
    record = _run(lambda: HtlcRecord.from_dict(htlc_id_value, document))
    with _account_source(ctx, params, wallet.address, node) as accounts:
        tx = _run(
            lambda: accounts.service.build_htlc_claim(
                wallet.signer,
                htlc_id=htlc_id_value,
                preimage=preimage,
                fee=fee,
                record=record,
            )
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    _report_transaction(ctx, tx, receipt, "claimed ZQWX and revealed the preimage")


@bridge_app.command("refund")
def bridge_refund(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="SCCP keyfile that created the lock.")],
    htlc_id_value: Annotated[str, typer.Option("--htlc-id", help="Lock id to refund.")],
    fee: Annotated[int | None, typer.Option("--fee", help="Fee in base units.")] = None,
    node: Annotated[
        str | None, typer.Option("--node", help="Node that receives the transaction.")
    ] = None,
    network: Annotated[str | None, typer.Option("--network", help="Require this network.")] = None,
) -> None:
    """Refund an expired ZQWX lock to its creator."""
    params = _resolve_network(ctx, network)
    wallet = _wallet_for(ctx, key, network)
    document = _node_document(node, f"/v1/htlcs/{htlc_id_value}")
    record = _run(lambda: HtlcRecord.from_dict(htlc_id_value, document))
    with _account_source(ctx, params, wallet.address, node) as accounts:
        tx = _run(
            lambda: accounts.service.build_htlc_refund(
                wallet.signer,
                htlc_id=htlc_id_value,
                fee=fee,
                record=record,
            )
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    _report_transaction(ctx, tx, receipt, "refunded ZQWX")


@bridge_app.command("eth-lock")
def bridge_eth_lock(
    ctx: typer.Context,
    hashlock: Annotated[str, typer.Option("--hashlock", help="SHA-256 of the shared preimage.")],
    timelock: Annotated[int, typer.Option("--timelock", help="ETH unlock time, Unix seconds.")],
    beneficiary: Annotated[
        str, typer.Option("--beneficiary", help="Maker's Ethereum address that may claim.")
    ],
    value_wei: Annotated[int, typer.Option("--value-wei", help="ETH to lock, in wei.")],
    sender: Annotated[
        str | None,
        typer.Option("--from", help="Unlocked RPC account that locks ETH (not needed with a key)."),
    ] = None,
    key_file: Annotated[
        Path | None,
        typer.Option("--eth-key-file", help="Mode-600 file holding the depositor's private key."),
    ] = None,
    rpc_url: Annotated[
        str | None, typer.Option("--rpc-url", help="Override the bridge RPC.")
    ] = None,
    contract: Annotated[
        str | None, typer.Option("--contract", help="Override the HTLC address.")
    ] = None,
    confirmations: Annotated[
        int | None, typer.Option("--confirmations", help="Override the confirmation depth.")
    ] = None,
    node: Annotated[
        str | None, typer.Option("--node", help="Node that publishes /v1/bridge.")
    ] = None,
    network: Annotated[str | None, typer.Option("--network", help="Require this network.")] = None,
) -> None:
    """Lock ETH through the node's configured EthHtlc contract.

    Pass ``--eth-key-file`` to sign the transaction here; otherwise the JSON-RPC
    node must have ``--from`` unlocked, which is the default on Anvil. A
    production network needs no browser wallet either way.
    """
    if value_wei <= 0:
        _fail("--value-wei must be positive", code=2)
    private_key, depositor = _eth_signer(key_file, sender)
    _, rpc, address, depth = _eth_endpoint(
        ctx,
        node=node,
        network=network,
        rpc_url=rpc_url,
        contract=contract,
        confirmations=confirmations,
    )
    tx_hash, lock_id = _run(
        lambda: lock_eth(
            rpc,
            address,
            sender=depositor,
            hashlock=hashlock,
            timelock=timelock,
            beneficiary=beneficiary,
            value=value_wei,
            confirmations=depth,
            private_key=private_key,
            now=int(time.time()),
        )
    )
    payload = {"tx_hash": tx_hash, "lock_id": lock_id, "value_wei": value_wei}
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(f"locked {value_wei} wei")
    typer.echo(f"lock: {lock_id}")
    typer.echo(f"tx:   {tx_hash}")


@bridge_app.command("eth-claim")
def bridge_eth_claim(
    ctx: typer.Context,
    lock_id: Annotated[str, typer.Option("--lock-id", help="Ethereum lock id.")],
    preimage: Annotated[str, typer.Option("--preimage", help="Revealed 32-byte secret.")],
    sender: Annotated[
        str | None, typer.Option("--from", help="Unlocked RPC account that claims.")
    ] = None,
    key_file: Annotated[
        Path | None,
        typer.Option("--eth-key-file", help="Mode-600 file holding the claimant's private key."),
    ] = None,
    rpc_url: Annotated[
        str | None, typer.Option("--rpc-url", help="Override the bridge RPC.")
    ] = None,
    contract: Annotated[
        str | None, typer.Option("--contract", help="Override the HTLC address.")
    ] = None,
    confirmations: Annotated[
        int | None, typer.Option("--confirmations", help="Override the confirmation depth.")
    ] = None,
    node: Annotated[
        str | None, typer.Option("--node", help="Node that publishes /v1/bridge.")
    ] = None,
    network: Annotated[str | None, typer.Option("--network", help="Require this network.")] = None,
) -> None:
    """Claim the ETH leg with the preimage the ZQWX claim revealed."""
    private_key, claimant = _eth_signer(key_file, sender)
    _, rpc, address, depth = _eth_endpoint(
        ctx,
        node=node,
        network=network,
        rpc_url=rpc_url,
        contract=contract,
        confirmations=confirmations,
    )
    tx_hash = _run(
        lambda: claim_eth(
            rpc,
            address,
            sender=claimant,
            lock_id=lock_id,
            preimage=preimage,
            confirmations=depth,
            private_key=private_key,
        )
    )
    if _options(ctx).json_output:
        _echo_json({"tx_hash": tx_hash, "lock_id": lock_id})
        return
    typer.echo(f"claimed ETH lock {lock_id}")
    typer.echo(f"tx: {tx_hash}")


@bridge_app.command("eth-refund")
def bridge_eth_refund(
    ctx: typer.Context,
    lock_id: Annotated[str, typer.Option("--lock-id", help="Ethereum lock id.")],
    sender: Annotated[
        str | None, typer.Option("--from", help="Unlocked RPC account that refunds.")
    ] = None,
    key_file: Annotated[
        Path | None,
        typer.Option("--eth-key-file", help="Mode-600 file holding the depositor's private key."),
    ] = None,
    rpc_url: Annotated[
        str | None, typer.Option("--rpc-url", help="Override the bridge RPC.")
    ] = None,
    contract: Annotated[
        str | None, typer.Option("--contract", help="Override the HTLC address.")
    ] = None,
    confirmations: Annotated[
        int | None, typer.Option("--confirmations", help="Override the confirmation depth.")
    ] = None,
    node: Annotated[
        str | None, typer.Option("--node", help="Node that publishes /v1/bridge.")
    ] = None,
    network: Annotated[str | None, typer.Option("--network", help="Require this network.")] = None,
) -> None:
    """Refund an expired ETH lock to the account that deposited it."""
    private_key, depositor = _eth_signer(key_file, sender)
    _, rpc, address, depth = _eth_endpoint(
        ctx,
        node=node,
        network=network,
        rpc_url=rpc_url,
        contract=contract,
        confirmations=confirmations,
    )
    tx_hash = _run(
        lambda: refund_eth(
            rpc,
            address,
            sender=depositor,
            lock_id=lock_id,
            confirmations=depth,
            private_key=private_key,
        )
    )
    if _options(ctx).json_output:
        _echo_json({"tx_hash": tx_hash, "lock_id": lock_id})
        return
    typer.echo(f"refunded ETH lock {lock_id}")
    typer.echo(f"tx: {tx_hash}")


@bridge_app.command("eth-lock-info")
def bridge_eth_lock_info(
    ctx: typer.Context,
    lock_id: Annotated[str, typer.Option("--lock-id", help="Ethereum lock id.")],
    rpc_url: Annotated[
        str | None, typer.Option("--rpc-url", help="Override the bridge RPC.")
    ] = None,
    contract: Annotated[
        str | None, typer.Option("--contract", help="Override the HTLC address.")
    ] = None,
    node: Annotated[
        str | None, typer.Option("--node", help="Node that publishes /v1/bridge.")
    ] = None,
    network: Annotated[str | None, typer.Option("--network", help="Require this network.")] = None,
) -> None:
    """Read one EthHtlc lock."""
    _, rpc, address, _ = _eth_endpoint(
        ctx,
        node=node,
        network=network,
        rpc_url=rpc_url,
        contract=contract,
        confirmations=None,
    )
    stored = _run(lambda: get_lock(rpc, address, lock_id))
    if _options(ctx).json_output:
        _echo_json(
            {
                "lock_id": lock_id,
                "depositor": stored.depositor,
                "beneficiary": stored.beneficiary,
                "hashlock": stored.hashlock,
                "timelock": stored.timelock,
                "amount": stored.amount,
                "claimed": stored.claimed,
                "refunded": stored.refunded,
            }
        )
        return
    typer.echo(f"lock {lock_id}")
    typer.echo(f"depositor:   {stored.depositor}")
    typer.echo(f"beneficiary: {stored.beneficiary}")
    typer.echo(f"hashlock:    {stored.hashlock}")
    typer.echo(f"timelock:    {stored.timelock}")
    typer.echo(f"amount:      {stored.amount} wei")
    typer.echo(f"closed:      claimed={stored.claimed} refunded={stored.refunded}")
