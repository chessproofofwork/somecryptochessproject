"""``sccp wallet`` commands: keys, addresses, balances and submissions."""

from __future__ import annotations

import time
from hashlib import sha256
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

import typer

from sccp.chain.tx import txid
from sccp.config import (
    coins_to_units,
)
from sccp.crypto.pq import hybrid_sign
from sccp.crypto.wallet import (
    create_wallet,
    export_mnemonic,
    import_mnemonic,
    import_seed,
    load_wallet,
    read_header,
    read_mnemonic_file,
    read_seed_file,
)
from sccp.errors import WalletServiceError
from sccp.serialization import Domain
from sccp.wallet.pending import (
    PendingBookError,
    entries_for,
    forget_pending,
    load_pending,
    pending_path,
    reconcile_pending,
    save_pending,
)
from sccp.wallet.service import WalletService

from ._apps import wallet_app, wallet_pending_app
from ._node_client import (
    _account_source,
    _asset_symbol,
    _local_node,
    _node_document,
    _node_token_symbols,
)
from ._support import (
    DEFAULT_NODE_URL,
    _check_network,
    _coins,
    _document_int,
    _echo_json,
    _emit_wallet,
    _fail,
    _keyfile_kdf,
    _options,
    _passphrase,
    _resolve_network,
    _run,
    _submit_transaction,
    _warn_empty_chain,
)


@wallet_app.command("new")
def wallet_new(
    ctx: typer.Context,
    out: Annotated[Path, typer.Option("--out", help="Path of the keyfile to write.")],
    network: Annotated[
        str | None,
        typer.Option("--network", help="Network the address is derived for."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite an existing keyfile."),
    ] = False,
    created_at: Annotated[
        int | None,
        typer.Option("--created-at", hidden=True, help="Fix created_at (tests)."),
    ] = None,
    kdf_n: Annotated[
        int | None,
        typer.Option("--kdf-n", hidden=True, help="scrypt N (tests only; default 2**17)."),
    ] = None,
) -> None:
    """Create an encrypted hybrid keyfile and print its address."""
    params = _resolve_network(ctx, network)
    passphrase = _passphrase(ctx, confirm=True)
    wallet = _run(
        lambda: create_wallet(
            out,
            params,
            passphrase,
            kdf=_keyfile_kdf(kdf_n),
            created_at=created_at,
            force=force,
        )
    )
    _emit_wallet(ctx, wallet)


@wallet_app.command("address")
def wallet_address(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile to read.")],
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
) -> None:
    """Print the address stored in a keyfile; no passphrase is needed."""
    header = _run(lambda: read_header(key))
    _check_network(ctx, network, header.network)
    if _options(ctx).json_output:
        _echo_json(
            {
                "address": header.address,
                "network": header.network,
                "public_key": header.public_key,
                "scheme": header.scheme,
                "keyfile": str(key),
            }
        )
        return
    typer.echo(header.address)


@wallet_app.command("export-mnemonic")
def wallet_export_mnemonic(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile to decrypt.")],
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
) -> None:
    """Print the 24-word BIP-39 backup phrase for a keyfile."""
    header = _run(lambda: read_header(key))
    _check_network(ctx, network, header.network)
    passphrase = _passphrase(ctx, confirm=False)
    phrase = _run(lambda: export_mnemonic(key, passphrase))
    if _options(ctx).json_output:
        _echo_json(
            {
                "mnemonic": phrase,
                "address": header.address,
                "network": header.network,
                # A phrase is scheme-neutral; the keyfile says how to re-expand it.
                "scheme": header.scheme,
            }
        )
        return
    typer.echo(phrase)


@wallet_app.command("import-mnemonic")
def wallet_import_mnemonic(
    ctx: typer.Context,
    out: Annotated[Path, typer.Option("--out", help="Path of the keyfile to write.")],
    network: Annotated[
        str | None,
        typer.Option("--network", help="Network the address is derived for."),
    ] = None,
    mnemonic_file: Annotated[
        Path | None,
        typer.Option(
            "--mnemonic-file",
            help=(
                "File holding the 24-word phrase (mode 0600, whitespace-insensitive); "
                "skips the hidden prompt so the command works without a terminal."
            ),
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite an existing keyfile."),
    ] = False,
    created_at: Annotated[
        int | None,
        typer.Option("--created-at", hidden=True, help="Fix created_at (tests)."),
    ] = None,
    kdf_n: Annotated[
        int | None,
        typer.Option("--kdf-n", hidden=True, help="scrypt N (tests only; default 2**17)."),
    ] = None,
) -> None:
    """Recreate a keyfile from a 24-word backup phrase."""
    params = _resolve_network(ctx, network)
    if mnemonic_file is not None:
        phrase = _run(lambda: read_mnemonic_file(mnemonic_file))
    else:
        phrase = typer.prompt("Mnemonic (24 words)", hide_input=True)
    passphrase = _passphrase(ctx, confirm=True)
    wallet = _run(
        lambda: import_mnemonic(
            out,
            phrase,
            params,
            passphrase,
            kdf=_keyfile_kdf(kdf_n),
            created_at=created_at,
            force=force,
        )
    )
    _emit_wallet(ctx, wallet)


@wallet_app.command("import-seed")
def wallet_import_seed(
    ctx: typer.Context,
    out: Annotated[Path, typer.Option("--out", help="Path of the keyfile to write.")],
    network: Annotated[
        str | None,
        typer.Option("--network", help="Network the address is derived for."),
    ] = None,
    seed_file: Annotated[
        Path | None,
        typer.Option(
            "--seed-file",
            help=(
                "File holding the 64-character hex master seed (mode 0600); "
                "skips the hidden prompt so the command works without a terminal."
            ),
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite an existing keyfile."),
    ] = False,
    created_at: Annotated[
        int | None,
        typer.Option("--created-at", hidden=True, help="Fix created_at (tests)."),
    ] = None,
    kdf_n: Annotated[
        int | None,
        typer.Option("--kdf-n", hidden=True, help="scrypt N (tests only; default 2**17)."),
    ] = None,
) -> None:
    """Recreate a keyfile from its 32-byte master seed in hexadecimal.

    The seed is the same secret a 24-word phrase encodes, so this restores both
    the Ed25519 and the ML-DSA-65 halves. It is read from a mode-checked file or
    a hidden prompt, never from a shell argument: an argument would land in the
    shell history and the process table.
    """
    params = _resolve_network(ctx, network)
    if seed_file is not None:
        seed_hex = _run(lambda: read_seed_file(seed_file))
    else:
        seed_hex = str(typer.prompt("Seed (64 hex characters)", hide_input=True))
    passphrase = _passphrase(ctx, confirm=True)
    wallet = _run(
        lambda: import_seed(
            out,
            seed_hex,
            params,
            passphrase,
            kdf=_keyfile_kdf(kdf_n),
            created_at=created_at,
            force=force,
        )
    )
    _emit_wallet(ctx, wallet)


@wallet_app.command("sign-result")
def wallet_sign_result(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile with the seat's hybrid key.")],
    payload: Annotated[
        str,
        typer.Option(
            "--payload",
            help="Hex of the canonical result payload to sign.",
        ),
    ],
) -> None:
    """Hybrid-sign a canonical result payload.

    A match client that keeps the seat key outside its own process can print the
    canonical payload and let this command sign it with the same keyfile. The
    output is the 6748-hex signature ``POST /v1/matches/{id}/result`` expects.
    """
    passphrase = _passphrase(ctx, confirm=False)
    wallet = _run(lambda: load_wallet(key, passphrase))

    def sign() -> str:
        try:
            raw = bytes.fromhex(payload.strip())
        except ValueError:
            _fail("--payload must be lowercase hex of the canonical JSON payload", code=2)
        digest = sha256(Domain.RESULT.encode("utf-8") + b"\x00" + raw).digest()
        return hybrid_sign(wallet.signer, digest).hex()

    signature = _run(sign)
    if _options(ctx).json_output:
        _echo_json({"address": wallet.address, "payload": payload.strip(), "signature": signature})
        return
    typer.echo(signature)


@wallet_app.command("balance")
def wallet_balance(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile whose address to inspect.")],
    node: Annotated[
        str | None,
        typer.Option("--node", help="Node to read the balance from, when it answers."),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
) -> None:
    """Print spendable, immature and bonded balances for the keyfile's address."""
    header = _run(lambda: read_header(key))
    _check_network(ctx, network, header.network)
    params = _resolve_network(ctx, network)
    with _account_source(ctx, params, header.address, node) as accounts:
        balance = _run(lambda: accounts.service.balance(header.address))
        account = _run(lambda: accounts.service.account(header.address))
        assets = {asset: units for asset, units in account.assets.items() if units > 0}
        immature_assets = {
            asset: units for asset, units in account.immature_assets.items() if units > 0
        }
        symbols = (
            _node_token_symbols(accounts.origin)
            if accounts.origin.startswith("http")
            else {
                variant.asset: variant.symbol
                for variant in accounts.service.state.variant_params().values()
                if variant.asset is not None
            }
        )
        empty_chain = accounts.chain_height == 0 and balance.total == 0 and not assets
    if empty_chain:
        _warn_empty_chain(_options(ctx).data_dir / "chain.sqlite")
    payload = {
        "address": balance.address,
        "network": params.network_id,
        "spendable": balance.spendable,
        "immature": balance.immature,
        "bonded": balance.bonded,
        "total": balance.total,
        "assets": dict(sorted(assets.items())),
        "immature_assets": dict(sorted(immature_assets.items())),
        "source": accounts.origin,
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(
        f"{balance.address} {_coins(balance.total)} "
        f"(spendable {_coins(balance.spendable)}, bonded {_coins(balance.bonded)}, "
        f"immature {_coins(balance.immature)})"
    )
    for asset in sorted(set(assets) | set(immature_assets)):
        typer.echo(
            f"  {_asset_symbol(params, asset, symbols)} spendable "
            f"{_coins(assets.get(asset, 0))}, "
            f"immature {_coins(immature_assets.get(asset, 0))}"
        )


@wallet_app.command("send")
def wallet_send(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile to sign with.")],
    to: Annotated[str, typer.Option("--to", help="Recipient address.")],
    amount: Annotated[int, typer.Option("--amount", help="Amount to send, in whole coins.")],
    asset: Annotated[
        str | None,
        typer.Option(
            "--asset",
            help="Asset id, variant name or symbol (default: native ZQWX).",
        ),
    ] = None,
    node: Annotated[
        str | None,
        typer.Option(
            "--node",
            help="Node that reports your balance and nonce and receives the transfer.",
        ),
    ] = None,
    fee: Annotated[
        int | None,
        typer.Option("--fee", help="Fee in base units (default: the network minimum)."),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
) -> None:
    """Sign a transfer against the node's account view and submit it to that node."""
    header = _run(lambda: read_header(key))
    _check_network(ctx, network, header.network)
    params = _resolve_network(ctx, network)
    passphrase = _passphrase(ctx, confirm=False)
    wallet = _run(lambda: load_wallet(key, passphrase))
    with _account_source(ctx, params, header.address, node) as accounts:
        try:
            tx = accounts.service.build_transfer(
                wallet.signer, to, coins_to_units(amount), fee=fee, asset=asset
            )
        except WalletServiceError as exc:
            if accounts.chain_height == 0:
                _warn_empty_chain(_options(ctx).data_dir / "chain.sqlite")
            _fail(str(exc))
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    payload = {
        "txid": txid(tx),
        "network": params.network_id,
        "type": str(tx.type),
        "from": tx.sender,
        "to": to,
        "amount": coins_to_units(amount),
        "asset": tx.payload.get("asset", "ZQWX"),
        "fee": int(tx.fee),
        "nonce": tx.nonce,
        "accepted": receipt.get("accepted"),
        "source": accounts.origin,
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    asset_label = f" {asset}" if asset is not None else ""
    typer.echo(
        f"sent {_coins(coins_to_units(amount))}{asset_label} to {to} (fee {_coins(int(tx.fee))})"
    )
    typer.echo(f"txid: {payload['txid']}")


@wallet_app.command("history")
def wallet_history(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile whose address to inspect.")],
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
) -> None:
    """List every adopted-chain transaction that touched the keyfile's address."""
    header = _run(lambda: read_header(key))
    _check_network(ctx, network, header.network)
    params = _resolve_network(ctx, network)
    with _local_node(ctx, params.network_id) as service:
        entries = _run(
            lambda: WalletService(params, service.chain.state, chain=service.chain).history(
                header.address
            )
        )
    if _options(ctx).json_output:
        _echo_json(
            {
                "address": header.address,
                "network": params.network_id,
                "history": [
                    {
                        "txid": entry.txid,
                        "height": entry.height,
                        "type": str(entry.type),
                        "delta": entry.delta,
                        "fee": entry.fee,
                        "counterparty": entry.counterparty,
                    }
                    for entry in entries
                ],
            }
        )
        return
    if not entries:
        typer.echo(f"{header.address}: no transactions")
        return
    for entry in entries:
        counterparty = entry.counterparty or "-"
        typer.echo(
            f"{entry.height:>6} {entry.type!s:<12} {_coins(entry.delta):>16} "
            f"{counterparty} {entry.txid}"
        )


@wallet_pending_app.command("list")
def wallet_pending_list(
    ctx: typer.Context,
    node: Annotated[
        str | None,
        typer.Option("--node", help="Node whose account nonces reconcile the journal."),
    ] = None,
    address: Annotated[
        str | None, typer.Option("--address", help="Only this sender's transactions.")
    ] = None,
    offline: Annotated[
        bool,
        typer.Option("--offline", help="Do not ask a node for committed nonces."),
    ] = False,
) -> None:
    """List transactions this machine submitted and has not seen sealed."""
    network = _resolve_network(ctx, None).network_id
    path = pending_path(_options(ctx).data_dir)
    try:
        entries = entries_for(load_pending(path), network=network, sender=address)
    except PendingBookError as exc:
        _fail(str(exc))
    committed: dict[str, int] = {}
    if not offline:
        for sender in sorted({entry.sender for entry in entries}):
            account = _node_document(node, f"/v1/accounts/{quote(sender, safe='')}")
            committed[f"{network}:{sender}"] = _document_int(account, "nonce")
    kept = reconcile_pending(entries, committed_nonces=committed)
    if len(kept) != len(entries):
        try:
            save_pending(path, kept)
        except PendingBookError as exc:
            typer.secho(f"warning: {exc}", err=True)
    if _options(ctx).json_output:
        _echo_json(
            {
                "network": network,
                "path": str(path),
                "reconciled": not offline,
                "entries": [entry.as_document() for entry in kept],
            }
        )
        return
    typer.echo(f"network:      {network}")
    typer.echo(f"path:         {path}")
    if not kept:
        typer.echo("pending:      none")
        return
    typer.echo(f"pending:      {len(kept)}")
    now = time.time()
    for entry in kept:
        nonce = "-" if entry.nonce is None else str(entry.nonce)
        recipient = f" -> {entry.recipient}" if entry.recipient else ""
        typer.echo(
            f"  {entry.status:<10} nonce {nonce:>5}  {entry.label:<20} "
            f"{entry.sender}{recipient}  {int(now - entry.submitted_at)}s ago  "
            f"{entry.txid}"
        )


@wallet_pending_app.command("forget")
def wallet_pending_forget(
    ctx: typer.Context,
    txid_value: Annotated[str | None, typer.Argument(help="Transaction id to forget.")] = None,
    all_entries: Annotated[
        bool, typer.Option("--all", help="Forget every journal row on this network.")
    ] = False,
) -> None:
    """Drop one transaction, or every transaction, from this machine's journal."""
    if txid_value is None and not all_entries:
        _fail("give a txid or --all", code=2)
    if txid_value is not None and all_entries:
        _fail("give a txid or --all, not both", code=2)
    network = _resolve_network(ctx, None).network_id
    path = pending_path(_options(ctx).data_dir)
    try:
        removed = forget_pending(path, txid=txid_value, network=network, all_entries=all_entries)
    except PendingBookError as exc:
        _fail(str(exc))
    if not removed:
        target = "any pending transaction" if all_entries else repr(txid_value)
        _fail(f"no pending entry for {target} on {network}")
    if _options(ctx).json_output:
        _echo_json(
            {
                "network": network,
                "removed": removed,
                "all": all_entries,
                "txid": txid_value,
            }
        )
        return
    typer.echo(f"forgot:       {removed} pending transaction(s) on {network}")
