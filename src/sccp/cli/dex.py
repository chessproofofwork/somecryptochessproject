"""``sccp dex`` commands: pools, liquidity and swaps."""

from __future__ import annotations

import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer

from sccp.chain import dex
from sccp.chain.tx import txid
from sccp.config import (
    DEFAULT_TIME_CONTROL_DELAY_MS,
    DEFAULT_TIME_CONTROL_INCREMENT_MS,
    DEFAULT_TIME_CONTROL_INITIAL_MS,
    NetworkParams,
    coins_to_units,
    derive_token_asset_id,
    token_variant_name,
)
from sccp.crypto.wallet import Wallet
from sccp.miner.engine_miner import NodeClient
from sccp.protocol.clocks import time_control_from_tag, time_control_tag
from sccp.protocol.models import TimeControl, Transaction
from sccp.wallet.service import WalletService

from ._apps import dex_app
from ._node_client import (
    _account_source,
    _asset_id,
    _node_document,
    _report_transaction,
    _transaction_summary,
)
from ._support import (
    DEFAULT_NODE_URL,
    _coins,
    _document_int,
    _echo_json,
    _fail,
    _options,
    _resolve_network,
    _run,
    _submit_transaction,
    _wallet_for,
)


def _pool_document(node: str | None, pool_id: str) -> Mapping[str, object]:
    """Fetch one pool and check it names reserves this CLI can read."""
    document = _node_document(node, f"/v1/pools/{pool_id}")
    for key in ("reserve_a", "reserve_b", "total_shares", "fee_bps"):
        _document_int(document, key)
    return document


@dex_app.command("tokens")
def dex_tokens(
    ctx: typer.Context,
    node: Annotated[str | None, typer.Option("--node", help="Node that serves the tokens.")] = None,
) -> None:
    """List every variant token registered on the node's chain."""
    document = _node_document(node, "/v1/tokens")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    rows = document.get("tokens")
    if not isinstance(rows, list) or not rows:
        typer.echo("no registered tokens on this chain")
        return
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        maximum = row.get("max_supply")
        cap = f" cap {maximum} coins" if maximum is not None else " uncapped"
        ticket = row.get("ticket")
        identity = f"ticket {ticket} " if isinstance(ticket, str) else ""
        internal = row.get("name")
        label = row.get("display_name") or internal
        variant = f" [{internal}]" if internal is not None and internal != label else ""
        typer.echo(
            f"{label}{variant} ({row.get('symbol')}) {identity}{row.get('ruleset')} "
            f"asset {row.get('asset')}{cap}"
        )
        typer.echo(
            f"  minted {row.get('minted')} of initial {row.get('initial_supply')}, "
            f"subsidy {row.get('subsidy')} base units every win, "
            f"{row.get('decimals')} decimals"
        )


@dataclass(frozen=True, slots=True)
class _TokenRegistration:
    """Everything one registration commits the chain to.

    The options are resolved into this once, then handed both to the wallet
    service and to the ``--json`` document, so the transaction and the printed
    receipt cannot disagree about a field.
    """

    ticket: str
    variant: str
    ruleset: str
    symbol: str
    display_name: str
    subsidy: int
    initial_supply: int
    decimals: int
    halving_interval: int | None
    max_supply: int | None
    min_plies: int | None
    start_fen: str | None
    opening_book: str | None
    openings: tuple[str, ...]
    control: TimeControl
    fee: int | None


def _registration_clock(
    time_control: str | None,
    initial_ms: int | None,
    increment_ms: int | None,
    delay_ms: int | None,
) -> TimeControl:
    """The clock a token pins, from a PGN tag or the three raw millisecond flags."""
    if time_control is not None:
        if any(value is not None for value in (initial_ms, increment_ms, delay_ms)):
            _fail(
                "--time-control cannot be combined with --time-control-initial-ms, "
                "--time-control-increment-ms or --time-control-delay-ms",
                code=2,
            )
        return _run(lambda: time_control_from_tag(time_control))
    return _run(
        lambda: TimeControl(
            initial_ms=DEFAULT_TIME_CONTROL_INITIAL_MS if initial_ms is None else initial_ms,
            increment_ms=(
                DEFAULT_TIME_CONTROL_INCREMENT_MS if increment_ms is None else increment_ms
            ),
            delay_ms=DEFAULT_TIME_CONTROL_DELAY_MS if delay_ms is None else delay_ms,
        )
    )


def _register_token_transaction(
    service: WalletService, wallet: Wallet, registration: _TokenRegistration
) -> Transaction:
    """Build and sign the registration on the node's account, without submitting it."""
    return _run(
        lambda: service.build_register_token(
            wallet.signer,
            ticket=registration.ticket,
            ruleset=registration.ruleset,
            symbol=registration.symbol,
            display_name=registration.display_name,
            subsidy=registration.subsidy,
            initial_supply=registration.initial_supply,
            decimals=registration.decimals,
            halving_interval=registration.halving_interval,
            max_supply=registration.max_supply,
            min_plies=registration.min_plies,
            start_fen=registration.start_fen,
            opening_book=registration.opening_book,
            openings=registration.openings,
            time_control_initial_ms=registration.control.initial_ms,
            time_control_increment_ms=registration.control.increment_ms,
            time_control_delay_ms=registration.control.delay_ms,
            time_control_first_moves=registration.control.first_period_moves,
            time_control_periods=tuple(registration.control.periods),
            fee=registration.fee,
        )
    )


def _registration_payload(
    registration: _TokenRegistration, tx: Transaction, receipt: Mapping[str, object]
) -> dict[str, object]:
    """The document ``--json`` prints; the plain-text lines read the same fields."""
    control: dict[str, object] = {
        "initial_ms": registration.control.initial_ms,
        "increment_ms": registration.control.increment_ms,
    }
    if registration.control.delay_ms:
        control["delay_ms"] = registration.control.delay_ms
    payload: dict[str, object] = {
        **_transaction_summary(tx, receipt),
        "ticket": registration.ticket,
        "variant": registration.variant,
        "asset": derive_token_asset_id(
            registration.ticket, registration.decimals, registration.ruleset
        ),
        "name": registration.display_name,
        "symbol": registration.symbol,
        "ruleset": registration.ruleset,
        "initial_supply": registration.initial_supply,
        "subsidy": registration.subsidy,
        "time_control": control,
    }
    if "start_fen" in tx.payload:
        payload["start_fen"] = tx.payload["start_fen"]
    return payload


@dex_app.command("register-token")
def dex_register_token(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile that registers and funds the token.")],
    name: Annotated[
        str,
        typer.Option(
            "--name",
            help="Display name, e.g. 'Gold Coin'. Another token may use the same name.",
        ),
    ],
    ticker: Annotated[
        str,
        typer.Option(
            "--ticker",
            help="Printable ticker, e.g. GOLD. It is display metadata and may be reused.",
        ),
    ],
    ruleset: Annotated[
        str,
        typer.Option(
            "--ruleset",
            help=(
                "Ruleset that settles the token's games: standard, chess960 or any "
                "python-chess variant (antichess, atomic, crazyhouse, giveaway, "
                "horde, kingofthehill, racingkings, suicide, threecheck)."
            ),
        ),
    ],
    ticket: Annotated[
        str | None,
        typer.Option(
            "--ticket",
            help=(
                "Unique registration serial: 16 lowercase hex characters "
                "(recommended) or a short four-digit id. Omit to generate one. "
                "It salts the token id and derives the internal variant name; "
                "it is not the ticker."
            ),
        ),
    ] = None,
    subsidy: Annotated[int, typer.Option("--subsidy", help="Reward per win, in whole coins.")] = 10,
    initial_supply: Annotated[
        int,
        typer.Option(
            "--initial-supply", help="Coins minted to the registering key, in whole coins."
        ),
    ] = 0,
    max_supply: Annotated[
        int | None,
        typer.Option("--max-supply", help="Lifetime coin cap; requires --halving-interval."),
    ] = None,
    halving_interval: Annotated[
        int | None,
        typer.Option("--halving-interval", help="Blocks between subsidy halvings."),
    ] = None,
    min_plies: Annotated[
        int | None,
        typer.Option("--min-plies", help="Minimum game length (default: the network's)."),
    ] = None,
    start_fen: Annotated[
        str | None,
        typer.Option(
            "--start-fen",
            help=(
                "Pin the position every game starts from, in FEN. The halfmove and "
                "fullmove counters are canonicalised away. Omit to use the ruleset's "
                "own start or the beacon-selected Chess960 position."
            ),
        ),
    ] = None,
    opening_book: Annotated[
        str | None,
        typer.Option(
            "--opening-book",
            help=(
                "Opening-book version recorded for the token (default: the network's, "
                "or 'none' for a start FEN with no token lines)."
            ),
        ),
    ] = None,
    openings: Annotated[
        list[str] | None,
        typer.Option(
            "--opening",
            help=(
                "A token-specific opening line in SAN or UCI, e.g. 'e4 e5 Nf3' "
                "(at most 40 plies), replayed from --start-fen when one is pinned. "
                "Repeat for several lines; the beacon selects one per match."
            ),
        ),
    ] = None,
    decimals: Annotated[
        int, typer.Option("--decimals", help="Decimal places, fixed at registration.")
    ] = 8,
    time_control: Annotated[
        str | None,
        typer.Option(
            "--time-control",
            help=(
                "PGN clock tag in whole seconds: '600+0' sudden death, '600+5' "
                "increment, or '600+5d' delay. Cannot be combined with the raw "
                "millisecond flags."
            ),
        ),
    ] = None,
    time_control_initial_ms: Annotated[
        int | None,
        typer.Option(
            "--time-control-initial-ms",
            help=f"Starting clock, in milliseconds (default: {DEFAULT_TIME_CONTROL_INITIAL_MS}).",
        ),
    ] = None,
    time_control_increment_ms: Annotated[
        int | None,
        typer.Option(
            "--time-control-increment-ms",
            help=(
                "Fischer increment added after every move, in milliseconds "
                f"(default: {DEFAULT_TIME_CONTROL_INCREMENT_MS})."
            ),
        ),
    ] = None,
    time_control_delay_ms: Annotated[
        int | None,
        typer.Option(
            "--time-control-delay-ms",
            help=(
                "Per-move delay that does not count down, in milliseconds "
                f"(default: {DEFAULT_TIME_CONTROL_DELAY_MS}). Cannot be combined "
                "with an increment."
            ),
        ),
    ] = None,
    fee: Annotated[int | None, typer.Option("--fee", help="Fee in base units.")] = None,
    node: Annotated[
        str | None, typer.Option("--node", help="Node that receives the transaction.")
    ] = None,
    network: Annotated[str | None, typer.Option("--network", help="Require this network.")] = None,
) -> None:
    """Register a token under a unique ticket; immutable once mined."""
    if initial_supply < 0:
        _fail("--initial-supply cannot be negative", code=2)
    if subsidy <= 0:
        _fail("--subsidy must be positive", code=2)
    if ticket is None:
        ticket = secrets.token_hex(8)
    control = _registration_clock(
        time_control, time_control_initial_ms, time_control_increment_ms, time_control_delay_ms
    )
    registration = _TokenRegistration(
        ticket=ticket,
        variant=_run(lambda: token_variant_name(ticket)),
        ruleset=ruleset,
        symbol=ticker,
        display_name=name,
        subsidy=coins_to_units(subsidy, decimals=decimals),
        initial_supply=coins_to_units(initial_supply, decimals=decimals),
        decimals=decimals,
        halving_interval=halving_interval,
        max_supply=max_supply,
        min_plies=min_plies,
        start_fen=start_fen,
        opening_book=opening_book,
        openings=tuple(openings or ()),
        control=control,
        fee=fee,
    )
    params = _resolve_network(ctx, network)
    wallet = _wallet_for(ctx, key, network)
    with _account_source(ctx, params, wallet.address, node) as accounts:
        tx = _register_token_transaction(accounts.service, wallet, registration)
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    payload = _registration_payload(registration, tx, receipt)
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(
        f"registered token {registration.ticket} as {registration.display_name} "
        f"({registration.symbol}), variant {registration.variant}, "
        f"asset {payload['asset']}"
    )
    typer.echo(f"time control: {time_control_tag(registration.control)}")
    typer.echo(f"txid: {payload['txid']}")


@dex_app.command("pools")
def dex_pools(
    ctx: typer.Context,
    node: Annotated[str | None, typer.Option("--node", help="Node that serves the pools.")] = None,
) -> None:
    """List every constant-product pool on the node's chain."""
    document = _node_document(node, "/v1/pools")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    rows = document.get("pools")
    if not isinstance(rows, list) or not rows:
        typer.echo("no pools on this chain")
        return
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        typer.echo(
            f"{row.get('pool_id')} {row.get('asset_a') or 'ZQWX'}/"
            f"{row.get('asset_b') or 'ZQWX'} reserves "
            f"{row.get('reserve_a')}/{row.get('reserve_b')} "
            f"shares {row.get('total_shares')}"
        )


@dex_app.command("pool")
def dex_pool(
    ctx: typer.Context,
    pool_id: Annotated[str, typer.Option("--pool", help="Pool id to inspect.")],
    node: Annotated[str | None, typer.Option("--node", help="Node that serves the pool.")] = None,
) -> None:
    """Show one pool's reserves, fee and LP share ledger."""
    document = _pool_document(node, pool_id)
    if _options(ctx).json_output:
        _echo_json(document)
        return
    typer.echo(f"{pool_id} {document.get('asset_a') or 'ZQWX'}/{document.get('asset_b') or 'ZQWX'}")
    typer.echo(
        f"reserves {document['reserve_a']}/{document['reserve_b']} "
        f"shares {document['total_shares']} fee {document['fee_bps']} bps"
    )
    shares = document.get("shares")
    if isinstance(shares, Mapping):
        for address, amount in shares.items():
            typer.echo(f"  {address} {amount}")


@dex_app.command("quote")
def dex_quote(
    ctx: typer.Context,
    pool_id: Annotated[str, typer.Option("--pool", help="Pool id to quote.")],
    amount_in: Annotated[int, typer.Option("--amount-in", help="Input amount, in whole coins.")],
    asset_in: Annotated[
        str | None,
        typer.Option(
            "--asset-in",
            help=(
                "Asset id, or a built-in variant name/symbol (omit for ZQWX); "
                "registered tokens use their 64-character asset id."
            ),
        ),
    ] = None,
    slippage_bps: Annotated[
        int,
        typer.Option("--slippage-bps", help="Slippage used for the printed minimum."),
    ] = 50,
    node: Annotated[str | None, typer.Option("--node", help="Node that serves the pool.")] = None,
) -> None:
    """Quote a constant-product swap before signing it."""
    if amount_in <= 0:
        _fail("--amount-in must be positive", code=2)
    if not 0 <= slippage_bps < 10_000:
        _fail("--slippage-bps must be between 0 and 9999", code=2)
    params = _resolve_network(ctx, None)
    pool = _pool_document(node, pool_id)
    resolved = _asset_id(params, asset_in)
    left = pool.get("asset_a") or dex.NATIVE_ASSET
    right = pool.get("asset_b") or dex.NATIVE_ASSET
    if resolved not in (left, right):
        _fail(f"pool {pool_id} does not trade {asset_in or 'ZQWX'}")
    native_in = resolved == left
    reserve_in = _document_int(pool, "reserve_a" if native_in else "reserve_b")
    reserve_out = _document_int(pool, "reserve_b" if native_in else "reserve_a")
    fee_bps = _document_int(pool, "fee_bps")
    units_in = coins_to_units(amount_in)
    units_out = dex.swap_output(reserve_in, reserve_out, units_in, fee_bps)
    minimum = units_out * (10_000 - slippage_bps) // 10_000
    if _options(ctx).json_output:
        _echo_json(
            {
                "pool_id": pool_id,
                "asset_in": resolved,
                "amount_in": units_in,
                "amount_out": units_out,
                "min_amount_out": minimum,
                "fee_bps": fee_bps,
            }
        )
        return
    typer.echo(f"in   {_coins(units_in)} at {asset_in or 'ZQWX'}")
    typer.echo(f"out  {_coins(units_out)}")
    typer.echo(f"min  {_coins(minimum)} ({slippage_bps / 100:.2f}% slippage)")


@dex_app.command("create-pool")
def dex_create_pool(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="LP keyfile that funds both sides.")],
    amount_a: Annotated[int, typer.Option("--amount-a", help="First side, in whole coins.")],
    amount_b: Annotated[int, typer.Option("--amount-b", help="Second side, in whole coins.")],
    asset_a: Annotated[
        str | None,
        typer.Option(
            "--asset-a",
            help=(
                "First asset id, or a built-in variant name/symbol (omit for ZQWX); "
                "registered tokens use their 64-character asset id."
            ),
        ),
    ] = None,
    asset_b: Annotated[
        str | None,
        typer.Option(
            "--asset-b",
            help=(
                "Second asset id, or a built-in variant name/symbol (omit for ZQWX); "
                "registered tokens use their 64-character asset id."
            ),
        ),
    ] = None,
    fee: Annotated[int | None, typer.Option("--fee", help="Fee in base units.")] = None,
    node: Annotated[
        str | None, typer.Option("--node", help="Node that receives the transaction.")
    ] = None,
    network: Annotated[str | None, typer.Option("--network", help="Require this network.")] = None,
) -> None:
    """Create a pool and deposit the first two reserves."""
    params = _resolve_network(ctx, network)
    wallet = _wallet_for(ctx, key, network)
    with _account_source(ctx, params, wallet.address, node) as accounts:
        tx = _run(
            lambda: accounts.service.build_create_pool(
                wallet.signer,
                asset_a=asset_a,
                amount_a=coins_to_units(amount_a),
                asset_b=asset_b,
                amount_b=coins_to_units(amount_b),
                fee=fee,
            )
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    normalized_a, _, normalized_b, _ = dex.normalize_pair(
        _asset_id(params, asset_a), 1, _asset_id(params, asset_b), 1
    )
    payload = {
        **_transaction_summary(tx, receipt),
        "pool_id": dex.pool_id(normalized_a, normalized_b),
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(f"created pool {payload['pool_id']}")
    typer.echo(f"txid: {payload['txid']}")


@dex_app.command("add-liquidity")
def dex_add_liquidity(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="LP keyfile that funds the deposit.")],
    pool_id: Annotated[str, typer.Option("--pool", help="Pool id to add to.")],
    amount_a: Annotated[int, typer.Option("--amount-a", help="Pool asset_a, in whole coins.")],
    amount_b: Annotated[int, typer.Option("--amount-b", help="Pool asset_b, in whole coins.")],
    min_shares: Annotated[
        int | None,
        typer.Option(
            "--min-shares",
            help=(
                "Refuse the deposit unless it mints at least this many shares. "
                "Defaults to the shares the pool's current ratio promises."
            ),
        ),
    ] = None,
    fee: Annotated[int | None, typer.Option("--fee", help="Fee in base units.")] = None,
    node: Annotated[
        str | None, typer.Option("--node", help="Node that receives the transaction.")
    ] = None,
    network: Annotated[str | None, typer.Option("--network", help="Require this network.")] = None,
) -> None:
    """Add a proportional two-sided deposit to an existing pool."""
    params = _resolve_network(ctx, network)
    wallet = _wallet_for(ctx, key, network)
    with _account_source(ctx, params, wallet.address, node) as accounts:
        tx = _run(
            lambda: accounts.service.build_add_liquidity(
                wallet.signer,
                pool_id=pool_id,
                amount_a=coins_to_units(amount_a),
                amount_b=coins_to_units(amount_b),
                min_shares=min_shares,
                fee=fee,
            )
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    _report_transaction(ctx, tx, receipt, "added liquidity")


@dex_app.command("remove-liquidity")
def dex_remove_liquidity(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="LP keyfile that owns the shares.")],
    pool_id: Annotated[str, typer.Option("--pool", help="Pool id to redeem.")],
    shares: Annotated[int, typer.Option("--shares", help="Pool shares to redeem.")],
    fee: Annotated[int | None, typer.Option("--fee", help="Fee in base units.")] = None,
    node: Annotated[
        str | None, typer.Option("--node", help="Node that receives the transaction.")
    ] = None,
    network: Annotated[str | None, typer.Option("--network", help="Require this network.")] = None,
) -> None:
    """Redeem pool shares for both reserves."""
    params = _resolve_network(ctx, network)
    wallet = _wallet_for(ctx, key, network)
    with _account_source(ctx, params, wallet.address, node) as accounts:
        tx = _run(
            lambda: accounts.service.build_remove_liquidity(
                wallet.signer,
                pool_id=pool_id,
                shares=shares,
                fee=fee,
            )
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    _report_transaction(ctx, tx, receipt, "removed liquidity")


def _await_inclusion(node: str, digest: str, *, timeout: float) -> int:
    """Poll ``node`` until it has ``digest`` in a block; return that height.

    ``--private`` cannot reveal an order before the block that carries its
    commitment exists, and the chain deliberately refuses a reveal in the same
    block, so the wait is part of the protocol rather than a convenience.
    """
    client = NodeClient(node)
    give_up = time.monotonic() + timeout
    try:
        while True:
            document = _run(lambda: client.transaction(digest))
            height = document.get("height")
            if isinstance(height, int) and not isinstance(height, bool):
                return height
            if time.monotonic() >= give_up:
                _fail(
                    f"the commitment {digest} was not mined within {timeout:g}s. Nothing is "
                    "escrowed by a commitment, so no funds are at risk: sign the order again "
                    f"against a busy node, or raise --reveal-timeout"
                )
            time.sleep(1.0)
    finally:
        client.close()


def _private_swap(
    ctx: typer.Context,
    accounts_node: str | None,
    accounts_params: NetworkParams,
    wallet: Wallet,
    *,
    tip_height: int | None,
    pool_id: str,
    asset_in: str | None,
    amount_in: int,
    minimum: int,
    deadline_blocks: int,
    fee: int | None,
    reveal_timeout: float,
) -> None:
    """Commit an order, wait for its block, then reveal it in a later block.

    The salt never leaves this process and never reaches a command line, so a
    shell history or a process list cannot leak the order the commitment hides.
    If the process dies between the two submits, the commitment simply expires:
    it escrowed nothing, and only its fee is spent.
    """
    url = accounts_node or DEFAULT_NODE_URL
    salt = secrets.token_hex(32)
    with _account_source(ctx, accounts_params, wallet.address, accounts_node) as accounts:
        deadline_height = (
            tip_height if tip_height is not None else accounts.service.state.height
        ) + deadline_blocks
        commit = _run(
            lambda: accounts.service.build_swap_commit(
                wallet.signer,
                pool_id=pool_id,
                asset_in=asset_in,
                amount_in=amount_in,
                min_amount_out=minimum,
                deadline_height=deadline_height,
                salt=salt,
                fee=fee,
            )
        )
    commit_receipt = _submit_transaction(ctx, url, commit)
    if commit_receipt.get("accepted") is False:
        detail = commit_receipt.get("detail") or "no reason given"
        _fail(f"the node refused the commitment {txid(commit)}: {detail}")
    commit_height = _await_inclusion(url, txid(commit), timeout=reveal_timeout)
    if commit_height >= deadline_height:
        _fail(
            f"the commitment was mined at height {commit_height}, at or past its own deadline "
            f"{deadline_height}; nothing was traded, so run again with a larger "
            "--deadline-blocks"
        )
    with _account_source(ctx, accounts_params, wallet.address, accounts_node) as accounts:
        reveal = _run(
            lambda: accounts.service.build_swap(
                wallet.signer,
                pool_id=pool_id,
                asset_in=asset_in,
                amount_in=amount_in,
                min_amount_out=minimum,
                deadline_height=deadline_height,
                salt=salt,
                fee=fee,
            )
        )
    receipt = _submit_transaction(ctx, url, reveal)
    _report_transaction(
        ctx,
        reveal,
        receipt,
        f"committed at height {commit_height}, then swapped {_coins(amount_in)} for at least "
        f"{_coins(minimum)} (expires at height {deadline_height})",
        extra={"commit_txid": txid(commit), "commit_height": commit_height},
    )


@dex_app.command("swap")
def dex_swap(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile that pays the swap input.")],
    pool_id: Annotated[str, typer.Option("--pool", help="Pool id to swap through.")],
    amount_in: Annotated[int, typer.Option("--amount-in", help="Input amount, in whole coins.")],
    asset_in: Annotated[
        str | None,
        typer.Option(
            "--asset-in",
            help=(
                "Asset id, or a built-in variant name/symbol (omit for ZQWX); "
                "registered tokens use their 64-character asset id."
            ),
        ),
    ] = None,
    min_out: Annotated[
        int | None,
        typer.Option(
            "--min-out", help="Minimum output, in whole coins (default: quote minus slippage)."
        ),
    ] = None,
    slippage_bps: Annotated[
        int,
        typer.Option("--slippage-bps", help="Slippage used when --min-out is omitted."),
    ] = 50,
    fee: Annotated[int | None, typer.Option("--fee", help="Fee in base units.")] = None,
    deadline_blocks: Annotated[
        int,
        typer.Option(
            "--deadline-blocks",
            help="Blocks ahead of the chain head at which this swap expires.",
        ),
    ] = 20,
    private: Annotated[
        bool,
        typer.Option(
            "--private",
            help=(
                "Commit the order, wait for its block, then reveal it: the order's "
                "pool, size and floor stay off the mempool until it executes."
            ),
        ),
    ] = False,
    reveal_timeout: Annotated[
        float,
        typer.Option(
            "--reveal-timeout",
            help="Seconds --private waits for the commitment to be mined before giving up.",
        ),
    ] = 120.0,
    node: Annotated[
        str | None, typer.Option("--node", help="Node that receives the transaction.")
    ] = None,
    network: Annotated[str | None, typer.Option("--network", help="Require this network.")] = None,
) -> None:
    """Swap one pool side for the other, with a minimum output and an expiry.

    ``--private`` spends two transactions and two fees to keep the order off the
    mempool until it executes: a ``swap_commit`` first, then the ``swap`` that
    reveals it in a later block. It needs ``--node``, because the wait is a poll
    of that node for the commitment's block. Without ``--private`` the order is
    public before its block exists, which is the default because single-price
    clearing already makes ordering inside a block worthless (``PROTOCOL.md``
    section 10.7-10.8).
    """
    if min_out is not None and min_out < 0:
        _fail("--min-out cannot be negative", code=2)
    if not 1 <= deadline_blocks <= 1_000:
        _fail("--deadline-blocks must be between 1 and 1000", code=2)
    if private and deadline_blocks < 2:
        _fail(
            "--private needs --deadline-blocks of at least 2: the reveal is mined in a later "
            "block than the commitment",
            code=2,
        )
    if private and node is None:
        _fail(
            "--private needs --node: it polls that node for the block that carries the "
            "commitment, which is what tells it the reveal is allowed",
            code=2,
        )
    if private and reveal_timeout <= 0:
        _fail("--reveal-timeout must be positive", code=2)
    if not 0 <= slippage_bps < 10_000:
        _fail("--slippage-bps must be between 0 and 9999", code=2)
    params = _resolve_network(ctx, network)
    pool = _pool_document(node, pool_id)
    resolved = _asset_id(params, asset_in)
    left = pool.get("asset_a") or dex.NATIVE_ASSET
    right = pool.get("asset_b") or dex.NATIVE_ASSET
    if resolved not in (left, right):
        _fail(f"pool {pool_id} does not trade {asset_in or 'ZQWX'}")
    native_in = resolved == left
    reserve_in = _document_int(pool, "reserve_a" if native_in else "reserve_b")
    reserve_out = _document_int(pool, "reserve_b" if native_in else "reserve_a")
    quote = dex.swap_output(
        reserve_in, reserve_out, coins_to_units(amount_in), _document_int(pool, "fee_bps")
    )
    minimum = (
        coins_to_units(min_out)
        if min_out is not None
        else quote * (10_000 - slippage_bps) // 10_000
    )
    wallet = _wallet_for(ctx, key, network)
    head = _document_int(_node_document(node, "/v1/status"), "height") if node is not None else None
    if private:
        _private_swap(
            ctx,
            node,
            params,
            wallet,
            tip_height=head,
            pool_id=pool_id,
            asset_in=asset_in,
            amount_in=coins_to_units(amount_in),
            minimum=minimum,
            deadline_blocks=deadline_blocks,
            fee=fee,
            reveal_timeout=reveal_timeout,
        )
        return
    with _account_source(ctx, params, wallet.address, node) as accounts:
        deadline_height = (head if head is not None else accounts.service.state.height) + (
            deadline_blocks
        )
        tx = _run(
            lambda: accounts.service.build_swap(
                wallet.signer,
                pool_id=pool_id,
                asset_in=asset_in,
                amount_in=coins_to_units(amount_in),
                min_amount_out=minimum,
                deadline_height=deadline_height,
                fee=fee,
            )
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    _report_transaction(
        ctx,
        tx,
        receipt,
        f"swapped {_coins(coins_to_units(amount_in))} for at least {_coins(minimum)} "
        f"(expires at height {deadline_height})",
    )
