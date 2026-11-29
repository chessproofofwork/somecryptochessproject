"""Shared helpers: global options, errors, JSON accessors and printing."""

from __future__ import annotations

import json as jsonlib
import os
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn, TypeVar

import typer

from sccp import version as version_module
from sccp.chain.tx import txid
from sccp.config import (
    NetworkParams,
    format_coins,
    get_network,
)
from sccp.crypto.address import encode_address
from sccp.crypto.wallet import (
    KdfParams,
    Wallet,
    load_wallet,
    read_header,
    read_passphrase_file,
)
from sccp.errors import SccpError
from sccp.miner.engine_miner import NodeClient
from sccp.protocol.models import Transaction
from sccp.token_notes import (
    TokenNote,
    TokenNoteError,
    load_token_notes,
    token_notes_path,
)
from sccp.wallet.pending import (
    PendingBookError,
    pending_path,
    remember_pending,
)

DEFAULT_NETWORK = "testnet"


PASSPHRASE_ENV = "SCCP_WALLET_PASSPHRASE"
"""Legacy fallback for the wallet passphrase; ``--passphrase-file`` is the supported form.

It is still read (a deploy or a devnet script exported it, and breaking that
would break them silently), but every command that uses it says so on stderr:
an environment variable is inherited by every child process and readable from
``/proc/<pid>/environ``, while a 0600 file is visible only to the user who can
already run the command.
"""


DEFAULT_NODE_URL = "http://127.0.0.1:8645"


FAUCET_NETWORKS = ("testnet", "devnet")
"Networks whose genesis funds a public faucet."


T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class GlobalOptions:
    """Values supplied by the global options, before per-command overrides."""

    network: str | None
    data_dir: Path
    passphrase_file: Path | None
    json_output: bool


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(version_module.version_string())
        raise typer.Exit()


def _options(ctx: typer.Context) -> GlobalOptions:
    options = ctx.obj
    if not isinstance(options, GlobalOptions):  # pragma: no cover - callback always sets it
        raise typer.Exit(code=2)
    return options


def _fail(message: str, code: int = 1) -> NoReturn:
    typer.secho(f"error: {message}", err=True)
    raise typer.Exit(code=code)


def _warn(message: str) -> None:
    """A non-fatal warning on stderr; the command still runs."""
    typer.secho(f"warning: {message}", err=True)


def _run(action: Callable[[], T]) -> T:
    """Run a library call, turning typed errors into a clean CLI exit."""
    try:
        return action()
    except SccpError as exc:
        _fail(str(exc))


def _requested_network(ctx: typer.Context, network: str | None) -> str | None:
    """The network named by the command, the global flag, or ``SCCP_NETWORK``."""
    return network or _options(ctx).network or os.environ.get("SCCP_NETWORK")


def _resolve_network(ctx: typer.Context, network: str | None) -> NetworkParams:
    requested = _requested_network(ctx, network) or DEFAULT_NETWORK
    return _run(lambda: get_network(requested))


def _check_network(ctx: typer.Context, network: str | None, header_network: str) -> None:
    """Refuse to operate on a keyfile belonging to a different network."""
    explicit = _requested_network(ctx, network)
    if explicit is None:
        return
    requested = _run(lambda: get_network(explicit))
    if header_network != requested.network_id:
        _fail(
            f"keyfile belongs to network {header_network!r}, "
            f"but --network {requested.network_id!r} was requested"
        )


def _passphrase(ctx: typer.Context, *, confirm: bool) -> str:
    options = _options(ctx)
    passphrase_file = options.passphrase_file
    if passphrase_file is not None:
        return _run(lambda: read_passphrase_file(passphrase_file))
    from_env = os.environ.get(PASSPHRASE_ENV)
    if from_env:
        _warn(
            f"the passphrase came from {PASSPHRASE_ENV}, which every child process "
            "inherits and which its environment exposes; --passphrase-file (mode 0600) "
            "keeps it to this command"
        )
        return from_env
    return str(typer.prompt("Passphrase", hide_input=True, confirmation_prompt=confirm))


def _witness_keys(
    params: NetworkParams, keys: Sequence[str], files: Sequence[Path] = ()
) -> list[tuple[str, str]]:
    """Turn ``--relay-witness-key`` values into ``(address, key)`` pairs.

    Values are full hybrid public keys in hex, or the path of a file holding one
    (``--relay-witness-key-file``). The file form exists because a hybrid key is
    3 970 hex characters: the stack writes one file per witness and passes the
    path.
    """
    values = list(keys)
    for path in files:
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            _fail(f"cannot read {path}: {exc}")
        values.append(text)
    pairs: list[tuple[str, str]] = []
    for key_hex in values:
        try:
            raw = bytes.fromhex(key_hex)
        except ValueError:
            _fail(f"--relay-witness-key {key_hex!r} is not valid hex", code=2)
        try:
            address = encode_address(raw, params)
        except ValueError as exc:
            _fail(f"--relay-witness-key {key_hex!r} is not a public key: {exc}", code=2)
        pairs.append((address, key_hex))
    return pairs


def _nonce_secret(value: str | None, path: Path | None) -> str | None:
    """Resolve ``--nonce-secret``/``--nonce-secret-file`` to one 32-byte hex secret."""
    if value is not None and path is not None:
        _fail("pass --nonce-secret or --nonce-secret-file, not both", code=2)
    if path is not None:
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            _fail(f"cannot read {path}: {exc}")
    elif value is not None:
        # An argument is world-readable in `ps` and stays in shell history; the
        # file form is the one to use on anything shared. The value is still
        # accepted, because a fresh devnet secret on a laptop is not a secret.
        _warn(
            "--nonce-secret is visible in the process list and in shell history; "
            "--nonce-secret-file (mode 0600) keeps the availability secret to this command"
        )
    if value is None:
        return None
    try:
        raw = bytes.fromhex(value)
    except ValueError:
        _fail("the availability nonce secret is not valid hex", code=2)
    if len(raw) != 32:
        _fail(f"the availability nonce secret must be 32 bytes, not {len(raw)}", code=2)
    return raw.hex()


def _echo_json(payload: object) -> None:
    typer.echo(jsonlib.dumps(payload, sort_keys=True))


def _read_json(path: Path) -> object:
    """Read a JSON document, turning I/O and syntax errors into a clean exit."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        _fail(f"cannot read {path}: {exc}")
    try:
        return jsonlib.loads(text)
    except jsonlib.JSONDecodeError as exc:
        _fail(f"{path} is not valid JSON: {exc}")


def _emit_wallet(ctx: typer.Context, wallet: Wallet) -> None:
    if _options(ctx).json_output:
        _echo_json(
            {
                "address": wallet.address,
                "network": wallet.network,
                "public_key": wallet.public_key_hex,
                "scheme": wallet.scheme,
                "keyfile": str(wallet.path) if wallet.path is not None else None,
            }
        )
        return
    typer.echo(wallet.address)


def _keyfile_kdf(kdf_n: int | None) -> KdfParams | None:
    """The scrypt parameters for a new keyfile.

    The default (:data:`~sccp.crypto.wallet.DEFAULT_KDF`, N=2**17) is the only
    production cost; ``--kdf-n`` exists so tests can stay fast.
    """
    return None if kdf_n is None else KdfParams(n=kdf_n)


def _coins(units: int) -> str:
    """Format base units as a fixed-point coin amount; never a float."""
    return format_coins(units)


def _warn_empty_chain(path: Path) -> None:
    """Explain a zero balance that was read from a chain with no blocks.

    A genesis-only database is valid and opens cleanly, so nothing else about it
    looks wrong: the wallet reports every balance as zero while the node the
    user is watching reports real coins. Say why, and how to fix it. This is only
    reachable when no node answered, because a node is asked first.
    """
    typer.secho(
        f"note: {path} holds only the genesis block, so it knows no other balances, and "
        f"no node answered with one. Start the node that holds the coins and pass its "
        f"URL as --node: the wallet reads balances and nonces from that node, and "
        f"--data-dir is only the fallback for building a transfer offline.",
        err=True,
    )


def _submit_transaction(ctx: typer.Context, node: str, tx: Transaction) -> Mapping[str, object]:
    """Submit one signed transaction, journal it, and return the receipt."""
    client = NodeClient(node)
    try:
        receipt = _run(lambda: client.submit_transaction(tx))
    finally:
        client.close()
    _remember_submission(ctx, tx)
    return receipt


def _require_test_network(params: NetworkParams) -> None:
    """Refuse faucet commands on a network that has no faucet."""
    if params.network_id not in FAUCET_NETWORKS:
        usable = ", ".join(FAUCET_NETWORKS)
        _fail(f"{params.network_id} has no faucet; use one of: {usable}", code=2)


def _document_text(document: Mapping[str, object], key: str) -> str:
    """Read a non-empty string field from a node document."""
    value = document.get(key)
    if not isinstance(value, str) or value == "":
        _fail(f"the node document has no {key!r} string")
    return value


def _document_int(document: Mapping[str, object], key: str) -> int:
    """Read an integer field from a node document."""
    value = document.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        _fail(f"the node document has no {key!r} integer")
    return value


def _document_number(document: Mapping[str, object], key: str) -> float:
    """Read a number field from a node document (an integer is a number)."""
    value = document.get(key)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        _fail(f"the node document has no {key!r} number")
    return float(value)


def _document_mapping(document: Mapping[str, object], key: str) -> Mapping[str, object]:
    """Read an object field from a node document."""
    value = document.get(key)
    if not isinstance(value, Mapping):
        _fail(f"the node document has no {key!r} object")
    return value


def _document_sequence(document: Mapping[str, object], key: str) -> list[object]:
    """Read an array field from a node document."""
    value = document.get(key)
    if not isinstance(value, list):
        _fail(f"the node document has no {key!r} array")
    return value


def _document_bool(document: Mapping[str, object], key: str) -> bool:
    """Read a boolean field from a node document."""
    value = document.get(key)
    if not isinstance(value, bool):
        _fail(f"the node document has no {key!r} boolean")
    return value


def _optional_int(document: Mapping[str, object], key: str) -> int | None:
    """Read an optional integer field."""
    value = document.get(key)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        _fail(f"the node document has a malformed {key!r}")
    return value


def _explorer_url(node: str | None, web: str | None, route: str) -> str:
    """A web-explorer URL for ``route``, rooted at ``--web`` or the node."""
    base = (web or node or DEFAULT_NODE_URL).rstrip("/")
    return f"{base}/#{route.lstrip('#')}"


def _open_in_browser(
    ctx: typer.Context,
    node: str | None,
    web: str | None,
    route: str,
    enabled: bool,
) -> None:
    """Print, and optionally open, the explorer page for a record."""
    url = _explorer_url(node, web, route)
    if enabled:
        opened = webbrowser.open(url)
        if not opened:  # pragma: no cover - depends on the desktop environment
            typer.echo(f"open {url}")
        elif not _options(ctx).json_output:
            typer.echo(f"opened {url}")
        return
    if not _options(ctx).json_output:
        typer.echo(f"web: {url}")


def _remember_submission(ctx: typer.Context, tx: Transaction) -> None:
    """Append an accepted transaction to the local pending journal.

    A journal that cannot be written is a warning, never a failed submission:
    the node has already accepted the transaction and is the source of truth.
    """
    try:
        remember_pending(pending_path(_options(ctx).data_dir), tx)
    except PendingBookError as exc:
        typer.secho(f"warning: {exc}", err=True)


def _local_token_notes(ctx: typer.Context) -> list[TokenNote]:
    """The local token notes for ``--data-dir``, or none on a broken file."""
    path = token_notes_path(_options(ctx).data_dir)
    try:
        return load_token_notes(path)
    except TokenNoteError as exc:
        _fail(str(exc))


def _short(value: str, length: int = 16) -> str:
    """A digest shortened for a human table."""
    return value if len(value) <= length else f"{value[:length]}…"


def _transaction_digest(document: Mapping[str, object]) -> str:
    """The canonical id of a transaction document, or a placeholder."""
    try:
        return txid(Transaction.model_validate(document))
    except (ValueError, SccpError):
        return "(unreadable transaction)"


def _transaction_in_block(
    block: Mapping[str, object], reference: str
) -> Mapping[str, object] | None:
    """Find one transaction body in a block document by its canonical id."""
    coinbase = block.get("coinbase")
    if isinstance(coinbase, Mapping) and _transaction_digest(coinbase) == reference:
        return coinbase
    transactions = block.get("transactions")
    if not isinstance(transactions, list):
        return None
    for raw in transactions:
        if isinstance(raw, Mapping) and _transaction_digest(raw) == reference:
            return raw
    return None


def _token_amount(units: int, decimals: int) -> str:
    """Format a token amount with the token's own number of decimals."""
    if decimals <= 0:
        return str(units)
    sign = "-" if units < 0 else ""
    whole, fraction = divmod(abs(units), 10**decimals)
    return f"{sign}{whole}.{fraction:0{decimals}d}"


def _time_control_text(initial_ms: int, increment_ms: int, delay_ms: int) -> str:
    """A clock in the lossless PGN form the explorer prints, e.g. ``5+2``."""
    bonus = max(0, (delay_ms or increment_ms) // 1000)
    suffix = "d" if delay_ms > 0 else ""
    return f"{max(0, initial_ms // 1000)}+{bonus}{suffix}"


def _wallet_for(ctx: typer.Context, key: Path, network: str | None) -> Wallet:
    """Read a keyfile's header, check its network and unlock it."""
    header = _run(lambda: read_header(key))
    _check_network(ctx, network, header.network)
    passphrase = _passphrase(ctx, confirm=False)
    return _run(lambda: load_wallet(key, passphrase))
