"""``sccp node token`` commands: one token, its holders and local notes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Annotated
from urllib.parse import quote

import typer

from sccp.token_notes import (
    TokenNote,
    TokenNoteError,
    forget_token_note,
    remember_token_note,
    token_is_locally_approved,
    token_notes_path,
    token_prose,
)

from ._apps import token_app, token_note_app
from ._node_client import _node_document
from ._support import (
    _coins,
    _document_int,
    _document_mapping,
    _document_sequence,
    _document_text,
    _echo_json,
    _fail,
    _local_token_notes,
    _open_in_browser,
    _optional_int,
    _options,
    _resolve_network,
    _short,
    _time_control_text,
    _token_amount,
)


def _token_time_control(token: Mapping[str, object]) -> str:
    """A token's clock, including every later period of a multi-period control."""
    initial = _document_int(token, "time_control_initial_ms")
    increment = _document_int(token, "time_control_increment_ms")
    delay = _document_int(token, "time_control_delay_ms")
    first = _time_control_text(initial, increment, delay)
    first_moves = _optional_int(token, "time_control_first_moves")
    periods = token.get("time_control_periods")
    if first_moves is None or not isinstance(periods, list) or not periods:
        return first
    stages = [f"{first_moves}/{first}"]
    for period in periods:
        if not isinstance(period, Mapping):
            continue
        moves = _optional_int(period, "moves")
        if moves is None:
            continue
        segment = _time_control_text(
            _optional_int(period, "initial_ms") or 0,
            _optional_int(period, "increment_ms") or 0,
            _optional_int(period, "delay_ms") or 0,
        )
        stages.append(f"{moves}/{segment}")
    return ":".join(stages)


def _print_token_summary(token: Mapping[str, object], notes: Sequence[TokenNote]) -> None:
    """Print one token's immutable record and its review status."""
    decimals = _document_int(token, "decimals")
    symbol = _document_text(token, "symbol")
    typer.echo(f"{symbol} · {_document_text(token, 'display_name')}")
    typer.echo(f"network:      {_document_text(token, 'network')}")
    typer.echo(f"token id:     {_document_text(token, 'token_id')}")
    typer.echo(f"asset:        {_document_text(token, 'asset')}")
    ticket = token.get("ticket")
    typer.echo(f"ticket:       {ticket if isinstance(ticket, str) else 'legacy token'}")
    typer.echo(f"variant:      {_document_text(token, 'name')}")
    typer.echo(f"rules:        {_document_text(token, 'rules')}")
    typer.echo(f"ruleset:      {token.get('ruleset') or 'variant default'}")
    start_fen = token.get("start_fen")
    if isinstance(start_fen, str):
        typer.echo(f"start FEN:    {start_fen}")
    else:
        typer.echo("start FEN:    ruleset default")
    typer.echo(f"owner:        {_document_text(token, 'owner')}")
    registered = _document_int(token, "registered_at_height")
    where = "genesis" if registered == 0 else f"height {registered}"
    typer.echo(f"registered:   {where}")
    typer.echo(f"decimals:     {decimals}")
    typer.echo(f"subsidy:      {_token_amount(_document_int(token, 'subsidy'), decimals)}")
    typer.echo(f"initial:      {_token_amount(_document_int(token, 'initial_supply'), decimals)}")
    typer.echo(f"minted:       {_token_amount(_document_int(token, 'minted'), decimals)}")
    max_supply = _optional_int(token, "max_supply")
    halving = _optional_int(token, "halving_interval")
    max_display = (
        _token_amount(max_supply * 10**decimals, decimals) if max_supply is not None else "uncapped"
    )
    typer.echo(f"max supply:   {max_display}")
    typer.echo(f"halving:      {halving if halving is not None else 'none'}")
    typer.echo(
        f"limits:       {_document_int(token, 'min_plies')} min plies, "
        f"{_document_int(token, 'max_games_per_block')} games/block"
    )
    typer.echo(f"book:         {_document_text(token, 'opening_book')}")
    typer.echo(f"clock:        {_token_time_control(token)}")
    openings = token.get("openings")
    if isinstance(openings, list) and openings:
        typer.echo(f"openings:     {len(openings)} certified lines")
    approved = token.get("approved") is not False
    local = token_is_locally_approved(token, notes)
    status = "approved" if approved else "NOT approved by the node"
    if local:
        status += ", locally approved"
    typer.echo(f"review:       {status}")
    prose = token_prose(token, notes)
    if prose is not None:
        typer.echo("description:")
        for paragraph in prose.body.splitlines():
            typer.echo(f"  {paragraph}")
        source = prose.source
        if prose.local:
            source = f"{source} (local note)" if source else "local note"
        elif prose.builtin and source is None:
            source = "built-in editorial note"
        if source:
            typer.echo(f"  source: {source}")


def _token_transaction_detail(row: Mapping[str, object], token: Mapping[str, object]) -> str:
    """Describe one token-touching transaction the way the explorer does."""
    payload = row.get("payload")
    if not isinstance(payload, Mapping):
        return str(row.get("type") or "transaction")
    decimals = _document_int(token, "decimals")
    symbol = _document_text(token, "symbol")

    def amount(key: str) -> str:
        value = payload.get(key)
        if not isinstance(value, int) or isinstance(value, bool):
            return "?"
        return f"{_token_amount(value, decimals)} {symbol}"

    def integer(key: str) -> str:
        value = payload.get(key)
        if not isinstance(value, int) or isinstance(value, bool):
            return "?"
        return f"{value:,}"

    def text(key: str) -> str:
        value = payload.get(key)
        return str(value) if isinstance(value, str) and value else "?"

    def digest(key: str) -> str:
        value = payload.get(key)
        return _short(value, 8) if isinstance(value, str) and value else "?"

    def asset(key: str) -> str:
        value = payload.get(key)
        return _short(value, 6) if isinstance(value, str) and value else "ZQWX"

    kind = str(row.get("type") or "")
    if kind == "register_token":
        return "registered the token"
    if kind == "transfer":
        return f"{amount('amount')} -> {_short(text('to'))}"
    if kind == "create_pool":
        return f"created a pool with {asset('asset_a')} / {asset('asset_b')}"
    if kind == "add_liquidity":
        return f"added liquidity to pool {digest('pool_id')}"
    if kind == "remove_liquidity":
        return f"redeemed {integer('shares')} pool shares from {digest('pool_id')}"
    if kind == "swap":
        if payload.get("asset_in") == token.get("asset"):
            return f"sold {amount('amount_in')} through pool {digest('pool_id')}"
        return f"swapped through pool {digest('pool_id')}"
    if kind == "htlc_lock":
        return f"locked {amount('amount')} until height {integer('timelock_height')}"
    if kind == "htlc_claim":
        return f"claimed lock {digest('htlc_id')}"
    if kind == "htlc_refund":
        return f"refunded lock {digest('htlc_id')}"
    return kind.replace("_", " ") or "transaction"


def _print_token_holders(document: Mapping[str, object]) -> None:
    """Print a token overview's holder section."""
    decimals = _document_int(_document_mapping(document, "token"), "decimals")
    holders = _document_sequence(document, "holders")
    typer.echo(f"holders:      {_document_int(document, 'holder_count')} in total")
    for raw in holders:
        if not isinstance(raw, Mapping):
            continue
        typer.echo(
            f"  {raw.get('address')}  total "
            f"{_token_amount(_optional_int(raw, 'total') or 0, decimals)}  spendable "
            f"{_token_amount(_optional_int(raw, 'balance') or 0, decimals)}  immature "
            f"{_token_amount(_optional_int(raw, 'immature') or 0, decimals)}"
        )


def _print_token_transactions(document: Mapping[str, object]) -> None:
    """Print a token overview's newest-transactions section."""
    token = _document_mapping(document, "token")
    rows = _document_sequence(document, "transactions")
    typer.echo(f"transactions: {_document_int(document, 'transaction_total')} in total")
    for raw in rows:
        if not isinstance(raw, Mapping):
            continue
        sender = raw.get("sender") or raw.get("from")
        fee = _optional_int(raw, "fee")
        typer.echo(
            f"  height {_document_int(raw, 'height'):>7}  "
            f"{_document_text(raw, 'type'):<16}  "
            f"{_token_transaction_detail(raw, token)}  "
            f"from {_short(str(sender or '?'))}  "
            f"fee {_coins(fee) if fee is not None else '?'}  "
            f"{_document_text(raw, 'txid')}"
        )


def _print_token_miners(document: Mapping[str, object]) -> None:
    """Print a token overview's miner section."""
    rows = _document_sequence(document, "miners")
    typer.echo(f"miners:       {len(rows)} listed")
    for raw in rows:
        if not isinstance(raw, Mapping):
            continue
        typer.echo(f"  {raw.get('address')}  proofs {raw.get('proofs')}  wins {raw.get('wins')}")


def _check_token_network(ctx: typer.Context, token: Mapping[str, object]) -> str:
    """Refuse a token from another network, and return the local network id."""
    params = _resolve_network(ctx, None)
    network = token.get("network")
    if network != params.network_id:
        _fail(f"token is on {network!r}, but this command is on {params.network_id!r}")
    return params.network_id


def _find_local_note(notes: Sequence[TokenNote], network: str, reference: str) -> TokenNote | None:
    """The first local note on ``network`` that ``reference`` names."""
    for note in notes:
        if note.network == network and note.matches(reference):
            return note
    return None


@token_app.command("overview")
def token_overview(
    ctx: typer.Context,
    reference: Annotated[str, typer.Argument(help="Token id, ticket or variant name.")],
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    transaction_limit: Annotated[
        int, typer.Option("--transactions", help="Transactions to list.")
    ] = 25,
    web: Annotated[
        str | None,
        typer.Option("--web", help="Web explorer base URL; defaults to --node."),
    ] = None,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the explorer page in a browser.")
    ] = False,
) -> None:
    """Print a token's record, description, holders, transactions and miners."""
    if not 1 <= transaction_limit <= 200:
        _fail("--transactions must be between 1 and 200", code=2)
    encoded = quote(reference, safe="")
    document = _node_document(
        node, f"/v1/tokens/{encoded}/overview?transaction_limit={transaction_limit}"
    )
    if _options(ctx).json_output:
        _echo_json(document)
        return
    token = _document_mapping(document, "token")
    _check_token_network(ctx, token)
    notes = _local_token_notes(ctx)
    _print_token_summary(token, notes)
    _print_token_holders(document)
    _print_token_transactions(document)
    _print_token_miners(document)
    _open_in_browser(ctx, node, web, f"/tokens/{encoded}", open_browser)


@token_app.command("holders")
def token_holders(
    ctx: typer.Context,
    reference: Annotated[str, typer.Argument(help="Token id, ticket or variant name.")],
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    web: Annotated[
        str | None,
        typer.Option("--web", help="Web explorer base URL; defaults to --node."),
    ] = None,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the explorer page in a browser.")
    ] = False,
) -> None:
    """Print a token's largest holders."""
    encoded = quote(reference, safe="")
    document = _node_document(node, f"/v1/tokens/{encoded}/overview?transaction_limit=1")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    _check_token_network(ctx, _document_mapping(document, "token"))
    _print_token_holders(document)
    _open_in_browser(ctx, node, web, f"/tokens/{encoded}", open_browser)


@token_app.command("transactions")
def token_transactions(
    ctx: typer.Context,
    reference: Annotated[str, typer.Argument(help="Token id, ticket or variant name.")],
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    limit: Annotated[int, typer.Option("--limit", help="Transactions to list.")] = 25,
    web: Annotated[
        str | None,
        typer.Option("--web", help="Web explorer base URL; defaults to --node."),
    ] = None,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the explorer page in a browser.")
    ] = False,
) -> None:
    """Print the transactions that created or moved one token."""
    if not 1 <= limit <= 200:
        _fail("--limit must be between 1 and 200", code=2)
    encoded = quote(reference, safe="")
    document = _node_document(node, f"/v1/tokens/{encoded}/overview?transaction_limit={limit}")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    _check_token_network(ctx, _document_mapping(document, "token"))
    _print_token_transactions(document)
    _open_in_browser(ctx, node, web, f"/tokens/{encoded}", open_browser)


@token_app.command("miners")
def token_miners(
    ctx: typer.Context,
    reference: Annotated[str, typer.Argument(help="Token id, ticket or variant name.")],
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    web: Annotated[
        str | None,
        typer.Option("--web", help="Web explorer base URL; defaults to --node."),
    ] = None,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the explorer page in a browser.")
    ] = False,
) -> None:
    """Print the miners whose blocks carried this token's proofs."""
    encoded = quote(reference, safe="")
    document = _node_document(node, f"/v1/tokens/{encoded}/overview?transaction_limit=1")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    _check_token_network(ctx, _document_mapping(document, "token"))
    _print_token_miners(document)
    _open_in_browser(ctx, node, web, f"/tokens/{encoded}", open_browser)


@token_app.command("notes")
def token_notes(
    ctx: typer.Context,
) -> None:
    """List the token descriptions approved on this machine."""
    network = _resolve_network(ctx, None).network_id
    notes = [note for note in _local_token_notes(ctx) if note.network == network]
    if _options(ctx).json_output:
        _echo_json(
            {
                "network": network,
                "path": str(token_notes_path(_options(ctx).data_dir)),
                "notes": [note.as_document() for note in notes],
            }
        )
        return
    typer.echo(f"network:      {network}")
    typer.echo(f"path:         {token_notes_path(_options(ctx).data_dir)}")
    if not notes:
        typer.echo("notes:        none")
        return
    typer.echo(f"notes:        {len(notes)}")
    for note in notes:
        label = note.ticket or note.token_id
        typer.echo(f"  {label}  {note.name}")
        for line in note.description.splitlines():
            typer.echo(f"    {line}")
        if note.source:
            typer.echo(f"    source: {note.source}")


@token_note_app.command("show")
def token_note_show(
    ctx: typer.Context,
    reference: Annotated[str, typer.Argument(help="Token id, ticket or variant name.")],
) -> None:
    """Print the local note one token reference resolves to."""
    network = _resolve_network(ctx, None).network_id
    note = _find_local_note(_local_token_notes(ctx), network, reference)
    if note is None:
        _fail(f"no local note for {reference!r} on {network}; run `sccp node token note approve`")
    if _options(ctx).json_output:
        _echo_json(note.as_document())
        return
    typer.echo(f"network:      {note.network}")
    typer.echo(f"token id:     {note.token_id}")
    typer.echo(f"ticket:       {note.ticket if note.ticket else 'none'}")
    typer.echo(f"name:         {note.name}")
    typer.echo(f"approved:     {note.approved}")
    if note.source:
        typer.echo(f"source:       {note.source}")
    typer.echo("description:")
    for line in note.description.splitlines():
        typer.echo(f"  {line}")


@token_note_app.command("approve")
def token_note_approve(
    ctx: typer.Context,
    reference: Annotated[str, typer.Argument(help="Token id, ticket or variant name.")],
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    description: Annotated[
        str | None,
        typer.Option("--description", help="Local description to store and show."),
    ] = None,
    source: Annotated[
        str | None, typer.Option("--source", help="Where the description came from.")
    ] = None,
) -> None:
    """Approve a node token for local display and store its description."""
    encoded = quote(reference, safe="")
    token = _node_document(node, f"/v1/tokens/{encoded}")
    network = _check_token_network(ctx, token)
    if description is None:
        prose = token_prose(token, ())
        if prose is not None and prose.reviewed:
            description = prose.body
            source = source or prose.source
        else:
            description = (
                f"Locally approved {_document_text(token, 'display_name')} "
                f"({_document_text(token, 'symbol')}); no description was supplied."
            )
    try:
        note = remember_token_note(
            token_notes_path(_options(ctx).data_dir),
            network=network,
            token=token,
            description=description,
            source=source,
        )
    except TokenNoteError as exc:
        _fail(str(exc))
    if _options(ctx).json_output:
        _echo_json(note.as_document())
        return
    label = note.ticket or note.token_id
    typer.echo(f"approved:     {label} ({note.name})")
    typer.echo(f"network:      {note.network}")
    typer.echo(f"stored in:    {token_notes_path(_options(ctx).data_dir)}")
    if token.get("approved") is False:
        typer.echo(
            "warning:      the node has not approved this token, so its generic "
            "warning stays in front of your note"
        )


@token_note_app.command("forget")
def token_note_forget(
    ctx: typer.Context,
    reference: Annotated[str, typer.Argument(help="Token id, ticket or variant name.")],
) -> None:
    """Forget the local note one token reference resolves to."""
    network = _resolve_network(ctx, None).network_id
    try:
        removed = forget_token_note(
            token_notes_path(_options(ctx).data_dir),
            network=network,
            reference=reference,
        )
    except TokenNoteError as exc:
        _fail(str(exc))
    if not removed:
        _fail(f"no local note for {reference!r} on {network}")
    if _options(ctx).json_output:
        _echo_json({"removed": True, "network": network, "reference": reference})
        return
    typer.echo(f"forgot:       {reference} on {network}")
