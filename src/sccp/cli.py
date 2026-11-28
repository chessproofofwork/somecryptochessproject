"""``sccp`` command line interface.

The CLI exposes the wallet and keyfile tools, offline ``verify pgn`` and
``verify proof`` checks, the matchmaking relay, the node (``node run``), the
unattended miner (``miner run``, ``miner register``, ``miner availability``,
``miner reveal``), the read-only chain commands, the testnet faucet, the
one-command devnet, the on-chain DEX and the ETH/ZQWX bridge. Every command is a
thin wrapper over a library call so the same behaviour is testable in-process.

Global options may be passed before or after the subcommand; an explicitly
passed ``--network`` always wins over ``SCCP_NETWORK``, and both win over the
default of ``testnet``.
"""

from __future__ import annotations

import json as jsonlib
import os
import secrets
import time
import webbrowser
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import Event, Thread
from typing import Annotated, NoReturn, TypeVar
from urllib.parse import quote

import httpx
import typer

from sccp import version as version_module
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
from sccp.chain import dex
from sccp.chain.genesis import faucet_keypair
from sccp.chain.state import HtlcRecord, reveal_deadline_tip
from sccp.chain.storage import Storage
from sccp.chain.tx import htlc_id, txid
from sccp.chess.engines import open_engine
from sccp.chess.openings import load_book
from sccp.chess.pgn import GameResult, validate_pgn_file
from sccp.chess.variants import is_chess960
from sccp.config import (
    DEFAULT_TIME_CONTROL_DELAY_MS,
    DEFAULT_TIME_CONTROL_INCREMENT_MS,
    DEFAULT_TIME_CONTROL_INITIAL_MS,
    NetworkParams,
    VariantParams,
    coins_to_units,
    derive_token_asset_id,
    format_coins,
    get_network,
    token_variant_name,
)
from sccp.crypto.address import encode_address, validate_address
from sccp.crypto.pq import hybrid_sign
from sccp.crypto.wallet import (
    KdfParams,
    Wallet,
    create_wallet,
    export_mnemonic,
    import_mnemonic,
    import_seed,
    load_wallet,
    read_header,
    read_mnemonic_file,
    read_passphrase_file,
    read_seed_file,
)
from sccp.devnet import run_devnet
from sccp.errors import SccpError, WalletServiceError
from sccp.miner.engine_miner import EngineMiner, MinerConfig, NodeClient
from sccp.miner.epoch_follower import EpochFollower, _token_variants
from sccp.miner.heartbeat import Heartbeat
from sccp.miner.matchmaker import Matchmaker
from sccp.miner.matchmaker import create_app as create_matchmaker_app
from sccp.node.abuse import forwarded_allow_ips, trust_proxy_enabled
from sccp.node.app import create_app as create_node_app
from sccp.node.app import web_dist_root
from sccp.node.miner import NodeMiner, proof_summary
from sccp.node.service import NodeService, sync_peers
from sccp.protocol.clocks import time_control_from_tag, time_control_tag
from sccp.protocol.models import TimeControl, Transaction, WinProof
from sccp.protocol.verification import (
    ProofContext,
    context_from_document,
    verify_win_proof,
)
from sccp.serialization import Domain
from sccp.token_notes import (
    TokenNote,
    TokenNoteError,
    forget_token_note,
    load_token_notes,
    remember_token_note,
    token_is_locally_approved,
    token_notes_path,
    token_prose,
)
from sccp.wallet.pending import (
    PendingBookError,
    entries_for,
    forget_pending,
    load_pending,
    pending_path,
    reconcile_pending,
    remember_pending,
    save_pending,
)
from sccp.wallet.service import WalletService
from sccp.witness import WitnessService, create_witness_app

DEFAULT_NETWORK = "testnet"
PASSPHRASE_ENV = "SCCP_WALLET_PASSPHRASE"
DEFAULT_NODE_URL = "http://127.0.0.1:8645"
FAUCET_NETWORKS = ("testnet", "devnet")
"Networks whose genesis funds a public faucet."

T = TypeVar("T")

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="A cryptocurrency whose proof of work is winning chess games.",
)
wallet_app = typer.Typer(no_args_is_help=True, help="Create, inspect and back up wallets.")
wallet_pending_app = typer.Typer(
    no_args_is_help=True, help="Inspect and forget this machine's pending transactions."
)
wallet_app.add_typer(wallet_pending_app, name="pending")
app.add_typer(wallet_app, name="wallet")
verify_app = typer.Typer(no_args_is_help=True, help="Verify games and proofs offline.")
app.add_typer(verify_app, name="verify")
matchmaker_app = typer.Typer(no_args_is_help=True, help="Run and inspect the matchmaking relay.")
app.add_typer(matchmaker_app, name="matchmaker")
node_app = typer.Typer(no_args_is_help=True, help="Run and query a full node.")
app.add_typer(node_app, name="node")
token_app = typer.Typer(no_args_is_help=True, help="Read one token and its local notes.")
token_note_app = typer.Typer(
    no_args_is_help=True, help="Inspect and edit this machine's token notes."
)
token_app.add_typer(token_note_app, name="note")
node_app.add_typer(token_app, name="token")
miner_app = typer.Typer(no_args_is_help=True, help="Run a miner and manage its on-chain keys.")
app.add_typer(miner_app, name="miner")
witness_app = typer.Typer(no_args_is_help=True, help="Run an independent clock witness.")
app.add_typer(witness_app, name="witness")
chain_app = typer.Typer(no_args_is_help=True, help="Read the chain stored in --data-dir.")
app.add_typer(chain_app, name="chain")
devnet_app = typer.Typer(no_args_is_help=True, help="Run a whole network in one process.")
app.add_typer(devnet_app, name="devnet")
faucet_app = typer.Typer(no_args_is_help=True, help="Send testnet coins from the public faucet.")
app.add_typer(faucet_app, name="faucet")

dex_app = typer.Typer(
    no_args_is_help=True,
    help="Create pools, provide liquidity and swap on the on-chain DEX.",
)
app.add_typer(dex_app, name="dex")

bridge_app = typer.Typer(
    no_args_is_help=True,
    help="Publish ETH/ZQWX orders and lock, claim or refund bridge HTLCs.",
)
app.add_typer(bridge_app, name="bridge")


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


@app.callback()
def main(
    ctx: typer.Context,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Network id: mainnet, testnet or devnet."),
    ] = None,
    data_dir: Annotated[
        Path,
        typer.Option("--data-dir", help="Directory for chain and wallet data."),
    ] = Path("./data"),
    passphrase_file: Annotated[
        Path | None,
        typer.Option(
            "--passphrase-file",
            help="File holding the wallet passphrase (mode 0600, first line used).",
        ),
    ] = None,
    log_level: Annotated[
        str,
        typer.Option("--log-level", help="Logging verbosity (info, debug, ...)."),
    ] = "info",
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print machine-readable JSON."),
    ] = False,
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-V",
            callback=_version_callback,
            is_eager=True,
            help="Show the package and protocol version, then exit.",
        ),
    ] = False,
) -> None:
    """Shared setup: verify the chess library, validate the network, store options."""
    version_module.verify_chess_version()
    if network is not None:
        try:
            get_network(network)
        except SccpError as exc:
            _fail(str(exc), code=2)
    ctx.obj = GlobalOptions(
        network=network,
        data_dir=data_dir,
        passphrase_file=passphrase_file,
        json_output=json_output,
    )


def _options(ctx: typer.Context) -> GlobalOptions:
    options = ctx.obj
    if not isinstance(options, GlobalOptions):  # pragma: no cover - callback always sets it
        raise typer.Exit(code=2)
    return options


def _fail(message: str, code: int = 1) -> NoReturn:
    typer.secho(f"error: {message}", err=True)
    raise typer.Exit(code=code)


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


@contextmanager
def _local_node(ctx: typer.Context, network: str | None) -> Iterator[NodeService]:
    """Open the chain stored under ``--data-dir`` and close it on exit.

    Commands that build signed transactions need a ledger to read nonces and
    balances from. Rather than trusting a remote node's summary (or asking the
    node to sign for us), they read the same SQLite database the node writes,
    which is what an operator running both processes on one host already has.
    """
    params = _resolve_network(ctx, network)
    path = _options(ctx).data_dir / "chain.sqlite"
    if not path.is_file():
        _fail(
            f"no chain database at {path}; run `sccp --data-dir "
            f"{_options(ctx).data_dir} node run --network {params.network_id}` first"
        )
    storage = _run(lambda: Storage(path))
    service: NodeService | None = None
    try:
        service = _run(lambda: NodeService.open(params, storage=storage))
        yield service
    finally:
        if service is None:
            storage.close()
        else:
            service.close()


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


NODE_READ_TIMEOUT = 5.0
"""Seconds a wallet command waits for one account read from a node."""


@dataclass(frozen=True, slots=True)
class _AccountSource:
    """The account a wallet command will spend from, and where it was read."""

    service: WalletService
    origin: str
    """The node URL, or the ``chain.sqlite`` path, the numbers came from."""
    chain_height: int | None = None
    """The local chain's tip height, or ``None`` when a node answered."""


def _node_account(node: str, address: str) -> Mapping[str, object] | None:
    """One account as ``node`` reports it, or ``None`` when it cannot answer.

    A wallet command reads the account from a node before falling back, so a
    node that is down must not look like a node that holds nothing.
    """
    client = NodeClient(node, timeout=NODE_READ_TIMEOUT, retries=1)
    try:
        return client.account(address)
    except (SccpError, ValueError):
        return None
    finally:
        client.close()


def _node_wallet(
    params: NetworkParams,
    document: Mapping[str, object],
    url: str,
    *,
    explicit: bool,
) -> WalletService | None:
    """A wallet built from a node's account document, or ``None`` to fall back.

    A node serving another network is a mistake worth stopping for when the user
    named it with ``--node``, and a reason to use ``--data-dir`` when the URL was
    only the default.
    """
    try:
        return WalletService.from_account_view(params, document, source=f"the node at {url}")
    except WalletServiceError as exc:
        if explicit:
            _fail(str(exc))
        return None


@contextmanager
def _account_source(
    ctx: typer.Context,
    params: NetworkParams,
    address: str,
    node: str | None,
) -> Iterator[_AccountSource]:
    """Read ``address`` from the node in ``--node`` when it answers, else locally.

    Whoever builds a transfer signs against one balance and one nonce, and a node
    checks them against its own chain: reading them from that node is the only
    way the two agree. Doing so also means a wallet on testnet needs no chain
    database and no sync. ``--data-dir`` stays as the fallback, so a transfer can
    still be built offline.
    """
    url = node or DEFAULT_NODE_URL
    document = _node_account(url, address)
    if document is not None:
        wallet = _node_wallet(params, document, url, explicit=node is not None)
        if wallet is not None:
            yield _AccountSource(service=wallet, origin=url)
            return
    if node is not None:
        _fail(
            f"cannot read {address} from the node at {node}: it did not answer. Pass the "
            f"URL of the node that serves the chain you are spending on, or drop --node "
            f"and pass --data-dir with that chain's database"
        )
    with _local_node(ctx, params.network_id) as local:
        path = _options(ctx).data_dir / "chain.sqlite"
        yield _AccountSource(
            service=WalletService(
                params,
                local.chain.state,
                chain=local.chain,
                source=f"the local chain in {path}",
            ),
            origin=str(path),
            chain_height=local.height,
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


def _node_payload(
    node: str | None,
    path: str,
    document: Mapping[str, object] | None = None,
) -> object:
    """GET or POST one node response, with the node's error text on failure."""
    url = (node or DEFAULT_NODE_URL).rstrip("/")
    try:
        response = httpx.request(
            "POST" if document is not None else "GET",
            f"{url}{path}",
            json=document,
            timeout=10.0,
        )
    except httpx.HTTPError as exc:
        _fail(f"cannot reach the node at {url}: {exc}")
    if response.status_code >= 400:
        try:
            detail = response.json().get("detail")
        except (ValueError, AttributeError):
            detail = response.text
        _fail(f"{path} failed with {response.status_code}: {detail}")
    try:
        return response.json()
    except ValueError:
        _fail(f"{path} returned no JSON")


def _node_document(
    node: str | None,
    path: str,
    document: Mapping[str, object] | None = None,
) -> Mapping[str, object]:
    """GET or POST one node object document."""
    payload = _node_payload(node, path, document)
    if not isinstance(payload, Mapping):
        _fail(f"{path} did not return a JSON object")
    return payload


def _node_array(node: str | None, path: str) -> list[object]:
    """GET one node array document."""
    payload = _node_payload(node, path)
    if not isinstance(payload, list):
        _fail(f"{path} did not return a JSON array")
    return payload


def _node_variants(node: str, params: NetworkParams) -> dict[str, VariantParams]:
    """Every variant token the node serves, keyed by variant name."""
    document = _node_document(node, "/v1/tokens")
    network = document.get("network")
    if network is not None and network != params.network_id:
        _fail(f"node serves {network!r}, but this command is on {params.network_id!r}")
    return dict(_run(lambda: _token_variants(document)))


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


def _wallet_for(ctx: typer.Context, key: Path, network: str | None) -> Wallet:
    """Read a keyfile's header, check its network and unlock it."""
    header = _run(lambda: read_header(key))
    _check_network(ctx, network, header.network)
    passphrase = _passphrase(ctx, confirm=False)
    return _run(lambda: load_wallet(key, passphrase))


def _asset_symbol(
    params: NetworkParams, asset: str, symbols: Mapping[str, str] | None = None
) -> str:
    """The printable symbol for an asset id, or a shortened id when unknown."""
    if symbols is not None and asset in symbols:
        return symbols[asset]
    for variant in params.variants:
        if variant.asset == asset:
            return variant.symbol
    return f"{asset[:8]}…"


def _node_token_symbols(url: str) -> dict[str, str]:
    """``asset id -> ticker`` from a node's token registry, or empty on failure.

    The registry is what names custom tokens, C960 included. A balance command
    should still print the shortened id when an older node does not serve it.
    """
    try:
        response = httpx.get(f"{url.rstrip('/')}/v1/tokens", timeout=10.0)
        response.raise_for_status()
        document = response.json()
    except (httpx.HTTPError, ValueError):
        return {}
    rows = document.get("tokens") if isinstance(document, Mapping) else None
    if not isinstance(rows, list):
        return {}
    symbols: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        asset = row.get("asset")
        symbol = row.get("symbol")
        if isinstance(asset, str) and isinstance(symbol, str) and symbol:
            symbols[asset] = symbol
    return symbols


def _asset_id(params: NetworkParams, asset: str | None) -> str:
    """Resolve a CLI asset name to an id; native ZQWX is the empty string.

    Only native ZQWX is in ``NetworkParams``. A chain-registered token, C960
    included, is named by its derived 64-character asset id -- the id printed by
    ``dex register-token`` and listed by ``dex tokens``.
    """
    if asset is None or asset.strip() == "" or asset.upper() == "ZQWX":
        return dex.NATIVE_ASSET
    for variant in params.variants:
        if asset in (variant.asset, variant.name, variant.symbol):
            return variant.asset or dex.NATIVE_ASSET
    if len(asset) == 64 and all(character in "0123456789abcdef" for character in asset):
        return asset
    known = ", ".join(
        ["ZQWX", *(variant.symbol for variant in params.variants if not variant.native)]
    )
    _fail(
        f"unknown asset {asset!r}; this network has {known}, and a registered token "
        "is named by its 64-character asset id"
    )
    raise AssertionError("unreachable")


def _pool_document(node: str | None, pool_id: str) -> Mapping[str, object]:
    """Fetch one pool and check it names reserves this CLI can read."""
    document = _node_document(node, f"/v1/pools/{pool_id}")
    for key in ("reserve_a", "reserve_b", "total_shares", "fee_bps"):
        _document_int(document, key)
    return document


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


def _transaction_summary(tx: Transaction, receipt: Mapping[str, object]) -> dict[str, object]:
    """The JSON fields every write command reports."""
    return {
        "txid": txid(tx),
        "network": tx.network,
        "type": str(tx.type),
        "from": tx.sender,
        "nonce": tx.nonce,
        "fee": int(tx.fee),
        "accepted": receipt.get("accepted"),
    }


def _report_transaction(
    ctx: typer.Context,
    tx: Transaction,
    receipt: Mapping[str, object],
    message: str,
) -> None:
    """Print one accepted transaction in JSON or human form."""
    payload = _transaction_summary(tx, receipt)
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(message)
    typer.echo(f"txid: {payload['txid']}")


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


@verify_app.command("pgn")
def verify_pgn(
    ctx: typer.Context,
    file: Annotated[Path, typer.Argument(help="PGN file to verify.")],
    network: Annotated[
        str | None,
        typer.Option("--network", help="Network whose game domain the hash uses."),
    ] = None,
    require_win: Annotated[
        bool,
        typer.Option("--require-win", help="Apply the win-proof rules (decisive, min_plies)."),
    ] = False,
) -> None:
    """Replay a PGN, check its headers and print its canonical game hash."""
    params = _resolve_network(ctx, network)
    parsed = _run(lambda: validate_pgn_file(file, params=params, require_win=require_win))
    winner = None
    if parsed.winner is not None:
        winner = "white" if parsed.winner is GameResult.WHITE else "black"
    payload = {
        "game_hash": parsed.game_hash,
        "result": parsed.result.value,
        "termination": parsed.termination.value,
        "plies": parsed.plies,
        "winner": winner,
        "opening_id": int(parsed.tags["OpeningID"]),
        "match_id": parsed.tags["MatchID"],
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(f"game hash: {payload['game_hash']}")
    typer.echo(f"result: {payload['result']} ({payload['termination']}, {payload['plies']} plies)")
    typer.echo(f"match: {payload['match_id']} opening {payload['opening_id']}")


@verify_app.command("proof")
def verify_proof(
    ctx: typer.Context,
    file: Annotated[Path, typer.Argument(help="WinProof JSON file to verify.")],
    context: Annotated[
        Path,
        typer.Option(
            "--context",
            help="Public verification context JSON (beacon, roster, keys).",
        ),
    ],
    book_path: Annotated[
        Path | None,
        typer.Option("--book", help="Opening book JSON override for the context."),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Network to verify against."),
    ] = None,
) -> None:
    """Verify a win proof offline against a public context document."""
    params = _resolve_network(ctx, network)
    proof_document = _read_json(file)
    context_document = _read_json(context)
    book = None
    if book_path is not None:
        book = _run(lambda: load_book(params.book_version, book_path))
    try:
        proof = WinProof.model_validate(proof_document)
    except ValueError as exc:
        _fail(f"{file} is not a valid win proof: {exc}")
    if not isinstance(context_document, Mapping):
        _fail(f"{context} must contain a JSON object")
    verification_context: ProofContext = _run(
        lambda: context_from_document(context_document, params=params, book=book)
    )
    verified = _run(lambda: verify_win_proof(proof, verification_context))
    payload = {
        "proof_id": verified.proof.proof_id,
        "game_hash": verified.proof.game_hash,
        "match_id": verified.proof.match_id,
        "winner": verified.proof.winner,
        "winner_seat": verified.proof.winner_seat,
        "result": verified.proof.result,
        "termination": verified.proof.termination,
        "plies": verified.proof.plies,
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(f"proof: {payload['proof_id']}")
    typer.echo(f"game: {payload['game_hash']}")
    typer.echo(
        f"winner: {payload['winner']} ({payload['winner_seat']}, "
        f"{payload['result']} by {payload['termination']}, {payload['plies']} plies)"
    )


@matchmaker_app.command("run")
def matchmaker_run(
    ctx: typer.Context,
    config: Annotated[
        Path,
        typer.Option("--config", help="Relay config JSON: network, beacon, roster, engines."),
    ],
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
                "clock_witness_quorum (devnet only: such flags cannot be settled)."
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
    With ``--node`` the relay also follows the chain: the config's epoch is only
    the starting point, and each later epoch the chain opens replaces the
    beacon and roster, so matches always reference the epoch whose proofs the
    chain accepts. It also counts that epoch's clock witnesses and refuses to
    pair while the count is under ``clock_witness_quorum``, because a flag played
    there could never be settled on chain; ``--allow-unwitnessed-rounds`` turns
    the check off for a devnet that has no witness fleet.
    """
    if sweep_seconds <= 0:
        _fail("--sweep-seconds must be positive", code=2)
    if node_poll_seconds <= 0:
        _fail("--node-poll-seconds must be positive", code=2)
    params = _resolve_network(ctx, network)
    document = _read_json(config)
    if not isinstance(document, Mapping):
        _fail(f"{config} must contain a JSON object")
    if round_number is not None:
        document = {**document, "open_round": round_number}
    if round_seconds is not None:
        document = {**document, "round_seconds": round_seconds}
    if allow_unwitnessed_rounds:
        document = {**document, "require_witnesses": False}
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

    thread = Thread(target=service, name="relay-service", daemon=True)
    thread.start()
    follower: EpochFollower | None = None
    follower_thread: Thread | None = None
    if node is not None:
        follower = _run(
            lambda: EpochFollower(params=params, matchmaker=state, node=NodeClient(node))
        )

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


@node_app.command("run")
def node_run(
    ctx: typer.Context,
    host: Annotated[str, typer.Option("--host", help="Interface to bind.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="Port to bind.")] = 8645,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Network id: mainnet, testnet or devnet."),
    ] = None,
    genesis: Annotated[
        Path | None,
        typer.Option("--genesis", help="Genesis document override (tests)."),
    ] = None,
    peer: Annotated[
        list[str] | None,
        typer.Option("--peer", help="Peer base URL to pull-sync from at startup (repeatable)."),
    ] = None,
    peer_poll_seconds: Annotated[
        float,
        typer.Option(
            "--peer-poll-seconds",
            help=(
                "Keep pulling from --peer every N seconds (0 syncs once at startup). "
                "A read replica needs this; a startup sync alone goes stale."
            ),
        ),
    ] = 0.0,
    approved_token: Annotated[
        list[str] | None,
        typer.Option(
            "--approved-token",
            help=(
                "Ticket, token id or internal variant name to approve for wallet "
                "display (repeatable). Omit to approve every registered token."
            ),
        ),
    ] = None,
    no_faucet: Annotated[
        bool,
        typer.Option("--no-faucet", help="Do not expose the testnet faucet endpoint."),
    ] = False,
    mine: Annotated[
        bool,
        typer.Option("--mine", help="Settle eligible proofs around a miner address."),
    ] = False,
    miner_address: Annotated[
        str | None,
        typer.Option("--miner-address", help="Address that receives coinbases for --mine."),
    ] = None,
    mine_poll_seconds: Annotated[
        float,
        typer.Option("--mine-poll-seconds", help="Seconds between --mine attempts."),
    ] = 1.0,
    mine_interval_seconds: Annotated[
        int,
        typer.Option(
            "--mine-interval-seconds",
            help="Minimum seconds between --mine blocks (0 mines as fast as it can).",
        ),
    ] = 0,
    mine_bootstrap: Annotated[
        bool,
        typer.Option(
            "--mine-bootstrap/--no-mine-bootstrap",
            help="Let --mine extend the empty bootstrap window (off for pre-built chains).",
        ),
    ] = True,
    web: Annotated[
        bool,
        typer.Option(
            "--web",
            help="Serve the built explorer (src/web/dist) at / next to the JSON API.",
        ),
    ] = False,
    mempool_bytes: Annotated[
        int | None,
        typer.Option(
            "--mempool-bytes",
            help=(
                "Cap the canonical size of pending transactions (0 means unbounded, "
                "default keeps the built-in 16 MiB)."
            ),
        ),
    ] = None,
    proof_bytes: Annotated[
        int | None,
        typer.Option(
            "--max-proof-bytes",
            help=(
                "Cap the canonical size of pending proofs (0 means unbounded, default "
                "keeps the built-in 16 MiB)."
            ),
        ),
    ] = None,
    max_pending_per_sender: Annotated[
        int | None,
        typer.Option(
            "--max-pending-per-sender",
            help="How many transactions one sender may keep pending (default 128).",
        ),
    ] = None,
    fee_per_byte: Annotated[
        int | None,
        typer.Option(
            "--fee-per-byte",
            help=(
                "Refuse transactions paying less than this per canonical byte, on top "
                "of the consensus minimum (default 0)."
            ),
        ),
    ] = None,
    trust_proxy: Annotated[
        bool | None,
        typer.Option(
            "--trust-proxy/--no-trust-proxy",
            help=(
                "Believe X-Forwarded-For from the reverse proxy in front of this node, "
                "for per-client limits (default: SCCP_TRUST_PROXY, else off)."
            ),
        ),
    ] = None,
) -> None:
    """Serve the node API over HTTP, replaying the chain in ``--data-dir``."""
    params = _resolve_network(ctx, network)
    if peer_poll_seconds < 0:
        _fail("--peer-poll-seconds cannot be negative", code=2)
    if peer_poll_seconds > 0 and not peer:
        _fail("--peer-poll-seconds needs --peer", code=2)
    if mempool_bytes is not None and mempool_bytes < 0:
        _fail("--mempool-bytes cannot be negative", code=2)
    if proof_bytes is not None and proof_bytes < 0:
        _fail("--max-proof-bytes cannot be negative", code=2)
    if max_pending_per_sender is not None and max_pending_per_sender < 0:
        _fail("--max-pending-per-sender cannot be negative", code=2)
    if fee_per_byte is not None and fee_per_byte < 0:
        _fail("--fee-per-byte cannot be negative", code=2)
    if mine:
        if miner_address is None:
            _fail("--mine needs --miner-address", code=2)
        if not validate_address(miner_address, params):
            _fail(f"{miner_address!r} is not a valid {params.network_id} address", code=2)
        if mine_poll_seconds <= 0:
            _fail("--mine-poll-seconds must be positive", code=2)
        if mine_interval_seconds < 0:
            _fail("--mine-interval-seconds must not be negative", code=2)
    data_dir = _options(ctx).data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    web_root = None
    if web:
        web_root = web_dist_root()
        if web_root is None:
            _fail(
                "no built explorer found; run `npm install && npm run build` in src/web "
                "or point SCCP_WEB_DIST at a directory holding index.html",
                code=2,
            )
    service = _run(
        lambda: NodeService.open(
            params,
            genesis_path=genesis,
            storage=Storage(data_dir / "chain.sqlite"),
            approved_tokens=approved_token,
        )
    )
    stop: Event | None = None
    thread: Thread | None = None
    peer_stop: Event | None = None
    peer_thread: Thread | None = None
    try:
        if no_faucet:
            service.faucet = None
        if mempool_bytes is not None:
            service.mempool.max_bytes = mempool_bytes
        if proof_bytes is not None:
            service.mempool.max_proof_bytes = proof_bytes
        if max_pending_per_sender is not None:
            service.mempool.max_per_sender = max_pending_per_sender
        if fee_per_byte is not None:
            service.mempool.fee_per_byte = fee_per_byte
        _run(service.check_startup)
        for url in peer or ():
            # An operator-named peer is trusted: it may live at a private address,
            # it is never aged out, and it is the only kind of peer gossip is
            # relayed to. A URL learned from gossip is never dialled.
            try:
                service.add_peer(url, trusted=True)
            except SccpError as exc:
                _fail(f"--peer {url}: {exc}", code=2)
        reports = sync_peers(service, tuple(peer or ()))
        status = service.status()
        synced = {report.peer for report in reports}
        for url in peer or ():
            if url not in synced:
                typer.echo(f"warning: peer {url} did not answer; continuing without it", err=True)
        if _options(ctx).json_output:
            _echo_json(
                {
                    **status.model_dump(mode="json"),
                    "data_dir": str(data_dir),
                    "synced": [report.model_dump(mode="json") for report in reports],
                }
            )
        else:
            typer.echo(
                f"node on {host}:{port} for {params.network_id} height {status.height} "
                f"({status.mempool.transactions} txs, {status.mempool.proofs} proofs pending)"
            )
            typer.echo(f"tip: {status.tip_hash}")
            typer.echo(f"genesis: {status.genesis_hash}")
            for report in reports:
                typer.echo(
                    f"synced {report.peer}: +{report.adopted} blocks to height {report.height}"
                )
        if peer and peer_poll_seconds > 0:
            peer_stop = Event()

            def replicate() -> None:  # pragma: no cover - runs in the node process
                while not peer_stop.wait(peer_poll_seconds):
                    try:
                        pulled = sync_peers(service, tuple(peer))
                    except SccpError as exc:
                        typer.echo(f"peer sync failed: {exc}", err=True)
                        continue
                    for report in pulled:
                        if report.adopted:
                            typer.echo(
                                f"replicated {report.peer}: +{report.adopted} blocks "
                                f"to height {report.height}",
                                err=True,
                            )

            peer_thread = Thread(target=replicate, name="sccp-peer-sync", daemon=True)
            peer_thread.start()
            typer.echo(f"replicating from {', '.join(peer)} every {peer_poll_seconds:g}s")
        if mine:
            assert miner_address is not None
            node_miner = NodeMiner(
                service,
                miner_address,
                clock=service.clock,
                mine_bootstrap=mine_bootstrap,
                min_interval_seconds=mine_interval_seconds,
            )
            stop = Event()
            thread = Thread(
                target=node_miner.run,
                kwargs={
                    "stop": stop,
                    "poll_seconds": mine_poll_seconds,
                    "on_block": lambda block: typer.echo(f"mined {proof_summary(block)}", err=True),
                },
                name="sccp-node-miner",
                daemon=True,
            )
            thread.start()
            typer.echo(f"mining proof blocks for {miner_address}")

        import uvicorn

        # The proxy headers are an explicit decision, not a default: without
        # --trust-proxy the client address is the socket's peer, which is what
        # the write guard and the faucet key on. With it, uvicorn rewrites
        # request.client from X-Forwarded-For, and only for a connection from a
        # trusted proxy -- so a direct caller cannot pick its own bucket.
        believe_proxy = trust_proxy_enabled() if trust_proxy is None else trust_proxy
        uvicorn.run(
            create_node_app(service, web_root=web_root),
            host=host,
            port=port,
            proxy_headers=believe_proxy,
            forwarded_allow_ips=",".join(forwarded_allow_ips()),
        )
    finally:
        if stop is not None:
            stop.set()
        if thread is not None:
            thread.join(timeout=5)
        if peer_stop is not None:
            peer_stop.set()
        if peer_thread is not None:
            peer_thread.join(timeout=5)
        service.close()


@node_app.command("policy")
def node_policy(
    ctx: typer.Context,
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
) -> None:
    """Print this node's admission policy, which is not consensus.

    ``sccp params`` prints the network's consensus constants; these numbers are
    one node's choices about what to hold and how fast to accept it. Reading them
    first is how a wallet sizes a transaction or a proof instead of learning the
    bound from a ``413`` or a ``429``.
    """
    document = _node_document(node, "/v1/policy")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    rate = _document_number(document, "write_rate_per_second")
    typer.echo(f"network:             {_document_text(document, 'network')}")
    typer.echo(f"consensus min fee:   {_document_int(document, 'min_fee')}")
    typer.echo(f"fee per byte:        {_document_int(document, 'fee_per_byte')}")
    typer.echo(f"mempool bytes:       {_document_int(document, 'max_mempool_bytes')}")
    typer.echo(f"proof bytes:         {_document_int(document, 'max_proof_bytes')}")
    typer.echo(f"pending per sender:  {_document_int(document, 'max_pending_per_sender')}")
    typer.echo(f"largest body:        {_document_int(document, 'max_request_bytes')} bytes")
    typer.echo(f"writes per second:   {rate:g}")
    typer.echo(f"write burst:         {_document_int(document, 'write_burst')}")


@node_app.command("status")
def node_status(
    ctx: typer.Context,
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    web: Annotated[
        str | None,
        typer.Option("--web", help="Web explorer base URL; defaults to --node."),
    ] = None,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the explorer page in a browser.")
    ] = False,
) -> None:
    """Print a node's height, tip, peers, supply and mempool depth."""
    document = _node_document(node, "/v1/status")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    mempool = _document_mapping(document, "mempool")
    typer.echo(f"network:      {_document_text(document, 'network')}")
    typer.echo(f"protocol:     {_document_int(document, 'protocol_version')}")
    typer.echo(f"height:       {_document_int(document, 'height')}")
    typer.echo(f"tip:          {_document_text(document, 'tip_hash')}")
    typer.echo(f"genesis:      {_document_text(document, 'genesis_hash')}")
    typer.echo(f"peers:        {_document_int(document, 'peers')}")
    typer.echo(f"syncing:      {_document_bool(document, 'syncing')}")
    typer.echo(
        f"mempool:      {_document_int(mempool, 'transactions')} transactions, "
        f"{_document_int(mempool, 'proofs')} proofs"
    )
    typer.echo(f"witnesses:    {_document_int(document, 'witnesses')}")
    typer.echo(f"minted:       {_document_int(document, 'minted')} base units")
    typer.echo(f"minted (sub): {_document_int(document, 'minted_subsidy')} base units")
    typer.echo(f"burned:       {_document_int(document, 'burned')} base units")
    assets = document.get("minted_assets")
    if isinstance(assets, Mapping) and assets:
        typer.echo("minted assets:")
        for asset, amount in sorted(assets.items()):
            typer.echo(f"  {_short(str(asset))}  {amount}")
    _open_in_browser(ctx, node, web, "/", open_browser)


@node_app.command("mempool")
def node_mempool(
    ctx: typer.Context,
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
) -> None:
    """List the transaction and proof ids waiting for the next block."""
    document = _node_document(node, "/v1/mempool")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    transactions = _document_sequence(document, "transactions")
    proofs = _document_sequence(document, "proofs")
    typer.echo(f"network:      {_document_text(document, 'network')}")
    typer.echo(f"transactions: {len(transactions)}")
    for digest in transactions:
        typer.echo(f"  {digest}")
    typer.echo(f"proofs:       {len(proofs)}")
    for digest in proofs:
        typer.echo(f"  {digest}")


@node_app.command("difficulty")
def node_difficulty(
    ctx: typer.Context,
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
) -> None:
    """Print the current seal target and the retarget history."""
    document = _node_document(node, "/v1/difficulty")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    typer.echo(f"network:           {_document_text(document, 'network')}")
    typer.echo(f"height:            {_document_int(document, 'height')}")
    typer.echo(f"wins required:     {_document_int(document, 'wins_required')}")
    typer.echo(f"seal bits:         {_document_int(document, 'seal_bits')}")
    typer.echo(f"retarget interval: {_document_int(document, 'retarget_interval')}")
    typer.echo(f"retarget enabled:  {_document_bool(document, 'retarget_enabled')}")
    history = _document_sequence(document, "history")
    if history:
        typer.echo("history:")
        for raw in history:
            if not isinstance(raw, Mapping):
                continue
            typer.echo(
                f"  {_document_int(raw, 'height'):>10}  "
                f"wins {_document_int(raw, 'wins_required'):>3}  "
                f"bits {_document_int(raw, 'seal_bits'):>2}"
            )


@node_app.command("epoch")
def node_epoch(
    ctx: typer.Context,
    epoch: Annotated[int, typer.Option("--epoch", help="Epoch number to read.")],
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
) -> None:
    """Print one epoch's beacon, roster, availability and quotas."""
    document = _node_document(node, f"/v1/epochs/{epoch}")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    typer.echo(f"network:      {_document_text(document, 'network')}")
    typer.echo(f"epoch:        {_document_int(document, 'epoch')}")
    typer.echo(f"matchable:    {_document_bool(document, 'matchable')}")
    typer.echo(f"roster root:  {_document_text(document, 'roster_root')}")
    ended = _optional_int(document, "ended_at_height")
    typer.echo(f"ended at:     {ended if ended is not None else 'not ended'}")
    beacon = document.get("beacon")
    if isinstance(beacon, Mapping):
        typer.echo(
            f"beacon:       height {_document_int(beacon, 'height')} / "
            f"{_document_text(beacon, 'hash')}"
        )
    roster = _document_mapping(document, "roster")
    availability = _document_mapping(document, "availability")
    quotas = _document_mapping(document, "quotas")
    typer.echo(f"roster:       {len(roster)} members")
    for address in sorted(roster):
        revealed = "available" if address in availability else "no reveal"
        quota = quotas.get(address, 0)
        typer.echo(f"  {address}  {revealed}  quota {quota}")


@node_app.command("peers")
def node_peers(
    ctx: typer.Context,
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
) -> None:
    """List known gossip peers, their height and their ban state."""
    rows = _node_array(node, "/v1/peers")
    if _options(ctx).json_output:
        _echo_json(rows)
        return
    typer.echo(f"peers: {len(rows)}")
    for raw in rows:
        if not isinstance(raw, Mapping):
            continue
        address = raw.get("address")
        label = address if isinstance(address, str) and address else raw.get("url", "?")
        trust = "trusted" if raw.get("trusted") is True else "gossip"
        banned = _optional_int(raw, "banned_until") or 0
        typer.echo(
            f"  {label}  height {_optional_int(raw, 'height') or 0}  "
            f"failures {_optional_int(raw, 'failures') or 0}  {trust}"
            + (f"  banned until {banned}" if banned else "")
        )


@node_app.command("account")
def node_account(
    ctx: typer.Context,
    address: Annotated[str, typer.Argument(help="Address to read.")],
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    web: Annotated[
        str | None,
        typer.Option("--web", help="Web explorer base URL; defaults to --node."),
    ] = None,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the explorer page in a browser.")
    ] = False,
) -> None:
    """Print one account's balances, nonce, registration and HTLCs."""
    document = _node_document(node, f"/v1/accounts/{quote(address, safe='')}")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    typer.echo(f"network:      {_document_text(document, 'network')}")
    typer.echo(f"address:      {_document_text(document, 'address')}")
    typer.echo(f"spendable:    {_coins(_document_int(document, 'balance'))}")
    typer.echo(f"immature:     {_coins(_document_int(document, 'immature'))}")
    typer.echo(f"bonded:       {_coins(_document_int(document, 'bonded'))}")
    typer.echo(f"total:        {_coins(_document_int(document, 'total'))}")
    typer.echo(f"nonce:        {_document_int(document, 'nonce')}")
    registered = _optional_int(document, "registered_until_epoch")
    typer.echo(
        f"registered:   {'until epoch ' + str(registered) if registered is not None else 'no'}"
    )
    typer.echo(f"variant:      {_document_text(document, 'variant')}")
    for key in ("endpoint", "engine", "public_key"):
        value = document.get(key)
        if isinstance(value, str) and value:
            typer.echo(f"{key + ':':<14}{value}")
    banned = _optional_int(document, "banned_until") or 0
    if banned:
        typer.echo(f"banned until: {banned}")
    assets = document.get("assets")
    if isinstance(assets, Mapping) and assets:
        typer.echo("assets:")
        for asset, amount in sorted(assets.items()):
            if isinstance(amount, int):
                typer.echo(f"  {_short(str(asset))}  {_coins(amount)}")
    immature_assets = document.get("immature_assets")
    if isinstance(immature_assets, Mapping) and immature_assets:
        typer.echo("immature assets:")
        for asset, amount in sorted(immature_assets.items()):
            if isinstance(amount, int):
                typer.echo(f"  {_short(str(asset))}  {_coins(amount)}")
    htlcs = document.get("htlcs")
    if isinstance(htlcs, list) and htlcs:
        typer.echo(f"htlcs:        {len(htlcs)}")
        for raw in htlcs:
            if isinstance(raw, Mapping):
                amount = raw.get("amount")
                shown = _coins(amount) if isinstance(amount, int) else str(amount)
                asset = raw.get("asset")
                if isinstance(asset, str):
                    shown = f"{shown} {_short(asset)}"
                typer.echo(
                    f"  {raw.get('htlc_id')}  {raw.get('status')}  "
                    f"{shown}  beneficiary {raw.get('beneficiary')}  "
                    f"until height {raw.get('timelock_height')}"
                )
    _open_in_browser(ctx, node, web, f"/accounts/{quote(address, safe='')}", open_browser)


@node_app.command("block")
def node_block(
    ctx: typer.Context,
    reference: Annotated[str, typer.Argument(help="Block height or 64-hex hash.")],
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    pgn: Annotated[bool, typer.Option("--pgn", help="Print every proof's PGN.")] = False,
    web: Annotated[
        str | None,
        typer.Option("--web", help="Web explorer base URL; defaults to --node."),
    ] = None,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the explorer page in a browser.")
    ] = False,
) -> None:
    """Print one block's header, transactions and win proofs."""
    encoded = quote(reference, safe="")
    document = _node_document(node, f"/v1/blocks/{encoded}")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    block = _document_mapping(document, "block")
    header = _document_mapping(block, "header")
    typer.echo(f"network:      {_document_text(document, 'network')}")
    typer.echo(f"height:       {_document_int(document, 'height')}")
    typer.echo(f"hash:         {_document_text(document, 'hash')}")
    typer.echo(f"parent:       {_document_text(document, 'parent_hash')}")
    typer.echo(f"chain work:   {_document_int(document, 'chain_work')}")
    typer.echo(f"main chain:   {_document_bool(document, 'main_chain')}")
    typer.echo(f"timestamp:    {_document_int(header, 'timestamp')}")
    typer.echo(f"epoch:        {_document_int(header, 'epoch')}")
    typer.echo(f"miner:        {_document_text(header, 'miner')}")
    typer.echo(f"beacon:       {_document_text(header, 'beacon_hash')}")
    typer.echo(
        f"target:       wins {_document_int(header, 'wins_required')}, "
        f"{_document_int(header, 'seal_bits')} seal bits"
    )
    coinbase = block.get("coinbase")
    if isinstance(coinbase, Mapping):
        typer.echo(f"coinbase:     {_transaction_digest(coinbase)}")
    transactions = block.get("transactions")
    rows = transactions if isinstance(transactions, list) else []
    typer.echo(f"transactions: {len(rows)}")
    for raw in rows:
        if not isinstance(raw, Mapping):
            continue
        typer.echo(
            f"  {_transaction_digest(raw)}  {raw.get('type')}  "
            f"{raw.get('from')}  fee {raw.get('fee')}"
        )
    proofs = block.get("proofs")
    proof_rows = proofs if isinstance(proofs, list) else []
    typer.echo(f"proofs:       {len(proof_rows)}")
    for raw in proof_rows:
        if not isinstance(raw, Mapping):
            continue
        typer.echo(
            f"  {raw.get('proof_id')}  {raw.get('variant')}  "
            f"{raw.get('result')} ({raw.get('termination')})  "
            f"winner {raw.get('winner')}"
        )
        opening = raw.get("opening")
        if isinstance(opening, Mapping):
            moves = opening.get("moves")
            if isinstance(moves, list) and moves:
                typer.echo(f"    opening: {' '.join(str(move) for move in moves)}")
        if pgn and isinstance(raw.get("pgn"), str):
            typer.echo(str(raw["pgn"]))
    _open_in_browser(ctx, node, web, f"/blocks/{encoded}", open_browser)


@node_app.command("tx")
def node_tx(
    ctx: typer.Context,
    txid_value: Annotated[str, typer.Argument(help="32-byte hex transaction id.")],
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    web: Annotated[
        str | None,
        typer.Option("--web", help="Web explorer base URL; defaults to --node."),
    ] = None,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the explorer page in a browser.")
    ] = False,
) -> None:
    """Print where one transaction is, and its body once it is sealed."""
    encoded = quote(txid_value, safe="")
    document = _node_document(node, f"/v1/transactions/{encoded}")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    typer.echo(f"txid:         {_document_text(document, 'txid')}")
    typer.echo(f"network:      {_document_text(document, 'network')}")
    typer.echo(f"type:         {_document_text(document, 'type')}")
    in_mempool = _document_bool(document, "in_mempool")
    typer.echo(f"in mempool:   {in_mempool}")
    height = _optional_int(document, "height")
    if height is None:
        _open_in_browser(ctx, node, web, f"/transactions/{encoded}", open_browser)
        return
    typer.echo(f"height:       {height}")
    block_hash = document.get("block_hash")
    typer.echo(f"block:        {block_hash if isinstance(block_hash, str) else 'unknown'}")
    if not isinstance(block_hash, str):
        _open_in_browser(ctx, node, web, f"/transactions/{encoded}", open_browser)
        return
    block = _node_document(node, f"/v1/blocks/{quote(block_hash, safe='')}")
    body = _transaction_in_block(block, txid_value)
    if body is None:
        typer.echo("body:         not held by this node")
    else:
        typer.echo(f"from:         {_document_text(body, 'from')}")
        typer.echo(f"nonce:        {_document_int(body, 'nonce')}")
        typer.echo(f"fee:          {_document_int(body, 'fee')}")
        payload = body.get("payload")
        if isinstance(payload, Mapping) and payload:
            for key in sorted(payload):
                typer.echo(f"  {key}: {payload[key]}")
    _open_in_browser(ctx, node, web, f"/transactions/{encoded}", open_browser)


@node_app.command("match")
def node_match(
    ctx: typer.Context,
    match_id: Annotated[str, typer.Argument(help="Match id to read.")],
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    pgn: Annotated[bool, typer.Option("--pgn", help="Print the certified PGN.")] = False,
) -> None:
    """Print a match's seats, certificate and certified transcript."""
    document = _node_document(node, f"/v1/matches/{quote(match_id, safe='')}")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    typer.echo(f"match:        {_document_text(document, 'match_id')}")
    typer.echo(f"network:      {_document_text(document, 'network')}")
    typer.echo(f"epoch:        {_document_int(document, 'epoch')}")
    typer.echo(f"round:        {_document_int(document, 'round')}")
    typer.echo(f"variant:      {_document_text(document, 'variant')}")
    seats = _document_sequence(document, "seats")
    for seat, address in zip(("white", "black"), seats, strict=False):
        typer.echo(f"{seat + ':':<14}{address}")
    certificate = document.get("certificate")
    if isinstance(certificate, Mapping):
        opening = certificate.get("opening")
        if isinstance(opening, Mapping):
            typer.echo(f"start FEN:    {opening.get('start_fen')}")
            moves = opening.get("moves")
            if isinstance(moves, list) and moves:
                typer.echo(f"opening:      {' '.join(str(move) for move in moves)}")
        control = certificate.get("time_control")
        if isinstance(control, Mapping):
            typer.echo(
                f"time control: {control.get('initial_ms')} ms + "
                f"{control.get('increment_ms')} ms / {control.get('delay_ms')} ms delay"
            )
        typer.echo(f"engine white: {certificate.get('engine_white')}")
        typer.echo(f"engine black: {certificate.get('engine_black')}")
    transcript = document.get("transcript")
    if isinstance(transcript, Mapping):
        result = transcript.get("result")
        typer.echo(f"result:       {result.get('result') if isinstance(result, Mapping) else '?'}")
        if isinstance(result, Mapping):
            typer.echo(f"termination:  {result.get('termination')}")
            typer.echo(f"plies:        {result.get('plies')}")
        if pgn and isinstance(transcript.get("pgn"), str):
            typer.echo(str(transcript["pgn"]))
        else:
            typer.echo("transcript:   stored (use --pgn to print it)")
    else:
        typer.echo("transcript:   not held by this node")


@node_app.command("ratings")
def node_ratings(
    ctx: typer.Context,
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    limit: Annotated[int, typer.Option("--limit", help="Rows to return.")] = 25,
    web: Annotated[
        str | None,
        typer.Option("--web", help="Web explorer base URL; defaults to --node."),
    ] = None,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the explorer page in a browser.")
    ] = False,
) -> None:
    """Print the Glicko-2 miner leaderboard and its distribution."""
    if not 1 <= limit <= 1000:
        _fail("--limit must be between 1 and 1000", code=2)
    document = _node_document(node, f"/v1/ratings?limit={limit}")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    distribution = _document_mapping(document, "distribution")
    typer.echo(f"network:      {_document_text(document, 'network')}")
    typer.echo(f"height:       {_document_int(document, 'height')}")
    typer.echo(f"rated:        {_document_int(distribution, 'rated')}")
    typer.echo(f"mean:         {_document_number(distribution, 'mean'):.1f}")
    typer.echo(f"median:       {_document_number(distribution, 'median'):.1f}")
    buckets = distribution.get("buckets")
    if isinstance(buckets, list):
        for raw in buckets:
            if isinstance(raw, Mapping):
                typer.echo(f"  {raw.get('label')}: {raw.get('count')}")
    miners = _document_sequence(document, "miners")
    typer.echo(f"miners:       {len(miners)}")
    for raw in miners:
        if not isinstance(raw, Mapping):
            continue
        provisional = " (provisional)" if raw.get("provisional") else ""
        typer.echo(
            f"  {_document_int(raw, 'rank'):>3}  {raw.get('address')}  "
            f"{_document_number(raw, 'rating'):.0f} ± "
            f"{_document_number(raw, 'deviation'):.0f}{provisional}"
        )
    _open_in_browser(ctx, node, web, "/ratings", open_browser)


@node_app.command("miner-rating")
def node_miner_rating(
    ctx: typer.Context,
    address: Annotated[str, typer.Argument(help="Miner address to read.")],
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
    web: Annotated[
        str | None,
        typer.Option("--web", help="Web explorer base URL; defaults to --node."),
    ] = None,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the explorer page in a browser.")
    ] = False,
) -> None:
    """Print one miner's rating, record and rating history."""
    encoded = quote(address, safe="")
    document = _node_document(node, f"/v1/ratings/{encoded}")
    if _options(ctx).json_output:
        _echo_json(document)
        return
    typer.echo(f"network:      {_document_text(document, 'network')}")
    typer.echo(f"address:      {_document_text(document, 'address')}")
    rank = _optional_int(document, "rank")
    typer.echo(f"rank:         {rank if rank is not None else 'unranked'}")
    typer.echo(
        f"rating:       {_document_number(document, 'rating'):.1f} ± "
        f"{_document_number(document, 'deviation'):.1f}"
    )
    typer.echo(f"volatility:   {_document_number(document, 'volatility'):.6f}")
    typer.echo(f"variant:      {_document_text(document, 'variant')}")
    typer.echo(f"provisional:  {_document_bool(document, 'provisional')}")
    typer.echo(
        f"record:       {_document_int(document, 'wins')}W "
        f"{_document_int(document, 'draws')}D {_document_int(document, 'losses')}L "
        f"in {_document_int(document, 'games')} games"
    )
    history = _document_sequence(document, "history")
    typer.echo(f"history:      {len(history)} periods")
    for raw in history:
        if not isinstance(raw, Mapping):
            continue
        typer.echo(
            f"  epoch {_document_int(raw, 'epoch'):>5} (height "
            f"{_document_int(raw, 'height'):>7})  "
            f"{_document_number(raw, 'rating'):.0f} ± "
            f"{_document_number(raw, 'deviation'):.0f}  "
            f"{raw.get('games')} games"
        )
    _open_in_browser(ctx, node, web, f"/miners/{encoded}", open_browser)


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


@node_app.command("tokens")
def node_tokens(
    ctx: typer.Context,
    node: Annotated[str | None, typer.Option("--node", help="Node to ask.")] = None,
) -> None:
    """List every token the node serves and this machine's review status."""
    document = _node_document(node, "/v1/tokens")
    network = _resolve_network(ctx, None).network_id
    tokens = _document_sequence(document, "tokens")
    notes = _local_token_notes(ctx)
    if _options(ctx).json_output:
        _echo_json(document)
        return
    served = _document_text(document, "network")
    if served != network:
        _fail(f"node serves {served!r}, but this command is on {network!r}")
    typer.echo(f"network:      {network}")
    typer.echo(f"tokens:       {len(tokens)}")
    for raw in tokens:
        if not isinstance(raw, Mapping):
            continue
        approved = "approved" if raw.get("approved") is not False else "NOT APPROVED"
        local = ", local note" if token_is_locally_approved(raw, notes) else ""
        typer.echo(
            f"  {raw.get('symbol')}: {raw.get('display_name')}  "
            f"ticket {raw.get('ticket') or '-'}  {approved}{local}"
        )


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


@devnet_app.command("up")
def devnet_up(
    ctx: typer.Context,
    miners: Annotated[
        int,
        typer.Option("--miners", help="How many miners to run (at least two)."),
    ] = 4,
    blocks: Annotated[
        int,
        typer.Option("--blocks", help="Chain height the devnet must reach."),
    ] = 10,
    genesis: Annotated[
        Path | None,
        typer.Option("--genesis", help="Genesis document override (tests)."),
    ] = None,
    engines: Annotated[
        str,
        typer.Option("--engines", help="Engine set to play with (only mock is supported)."),
    ] = "mock",
) -> None:
    """Run a full network in-process and report what it produced."""
    requested = _options(ctx).network
    if requested is not None and requested != "devnet":
        _fail(f"devnet up only runs the devnet network, not {requested!r}", code=2)
    if engines != "mock":
        _fail(f"devnet up only supports --engines mock, not {engines!r}", code=2)
    summary = _run(
        lambda: run_devnet(
            miners=miners,
            blocks=blocks,
            genesis_path=str(genesis) if genesis is not None else None,
        )
    )
    if _options(ctx).json_output:
        _echo_json(summary.as_dict())
        return
    typer.echo(f"devnet up: height {summary.height} after {summary.seconds:.3f}s")
    typer.echo(f"tip: {summary.tip_hash}")
    typer.echo(f"genesis: {summary.genesis_hash}")
    typer.echo(
        f"epochs: {', '.join(str(epoch) for epoch in summary.epochs) or 'none'}; "
        f"{len(summary.matches)} matches; {len(summary.proofs)} proofs mined"
    )
    for address, balance in summary.balances.items():
        typer.echo(f"  {address} {balance / 100_000_000:.8f}")


@miner_app.command("run")
def miner_run(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile the miner signs with.")],
    relay: Annotated[str, typer.Option("--relay", help="Matchmaking relay base URL.")] = (
        "http://127.0.0.1:8646"
    ),
    node: Annotated[
        str | None,
        typer.Option("--node", help="Node base URL that receives win proofs and timeout claims."),
    ] = None,
    submit_timeout_claims: Annotated[
        bool,
        typer.Option(
            "--submit-timeout-claims/--no-submit-timeout-claims",
            help=(
                "Sign and submit a bonded timeout_claim when this miner wins on "
                "time (default: on; needs --node and trusted witness keys)."
            ),
        ),
    ] = True,
    engine_path: Annotated[
        Path | None,
        typer.Option("--engine-path", help="UCI binary; overrides the profile's pinned build."),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
    variant: Annotated[
        str,
        typer.Option(
            "--variant",
            help=(
                "Variant this miner plays: standard or a registered token's "
                "internal name (token-<ticket>)."
            ),
        ),
    ] = "standard",
    engine_profile: Annotated[
        str,
        typer.Option(
            "--engine-profile",
            help="Engine profile: stockfish-19, stockfish-18 or mock.",
        ),
    ] = "stockfish-19",
    nodes_per_move: Annotated[
        int | None,
        typer.Option("--nodes-per-move", help="Search limit per move (default: network policy)."),
    ] = None,
    depth: Annotated[
        int | None,
        typer.Option("--depth", help="Fixed search depth instead of a node limit."),
    ] = None,
    max_games_per_epoch: Annotated[
        int | None,
        typer.Option(
            "--max-games-per-epoch",
            help="Availability quota (default: the round count).",
        ),
    ] = None,
    nonce_secret: Annotated[
        str | None,
        typer.Option(
            "--nonce-secret",
            help=(
                "32-byte hex availability secret; makes the miner submit its own "
                "availability and reveal transactions every epoch."
            ),
        ),
    ] = None,
    nonce_secret_file: Annotated[
        Path | None,
        typer.Option(
            "--nonce-secret-file",
            help="File holding the availability secret (instead of --nonce-secret).",
        ),
    ] = None,
    relay_witness_key: Annotated[
        list[str] | None,
        typer.Option(
            "--relay-witness-key",
            help="Public key (hex) of the relay's clock witness, to verify its receipts.",
        ),
    ] = None,
    relay_witness_key_file: Annotated[
        list[Path] | None,
        typer.Option(
            "--relay-witness-key-file",
            help="File holding a clock witness's hybrid public key (repeatable).",
        ),
    ] = None,
    witness_url: Annotated[
        list[str] | None,
        typer.Option(
            "--witness-url",
            help=(
                "Independent witness base URL to fall back on for a timeout claim's "
                "evidence (repeatable)."
            ),
        ),
    ] = None,
    move_delay_seconds: Annotated[
        float,
        typer.Option(
            "--move-delay-seconds",
            help=(
                "Wait this long before searching on our turn, so the seat can be "
                "flagged (default: 0, an honest pace)."
            ),
        ),
    ] = 0.0,
    resign_after_plies: Annotated[
        int | None,
        typer.Option(
            "--resign-after-plies",
            help=(
                "Resign on our turn once a game reaches this many plies, so games "
                "end decisively instead of drawing (default: never resign)."
            ),
        ),
    ] = None,
    poll_seconds: Annotated[
        float,
        typer.Option("--poll-seconds", help="Seconds to wait between relay polls."),
    ] = 1.0,
    heartbeat_file: Annotated[
        Path | None,
        typer.Option(
            "--heartbeat-file",
            help=(
                "Touch this file after every poll, so a healthcheck can tell a wedged "
                "miner from a quiet one. The deployment's miners all use it."
            ),
        ),
    ] = None,
    iterations: Annotated[
        int,
        typer.Option(
            "--iterations",
            help="Stop after N polls (0 keeps polling until interrupted).",
        ),
    ] = 0,
) -> None:
    """Play every match the relay assigns until interrupted."""
    if poll_seconds <= 0:
        _fail("--poll-seconds must be positive", code=2)
    if iterations < 0:
        _fail("--iterations cannot be negative", code=2)
    if resign_after_plies is not None and resign_after_plies < 1:
        _fail("--resign-after-plies must be at least 1 ply", code=2)
    if move_delay_seconds < 0:
        _fail("--move-delay-seconds cannot be negative", code=2)
    heartbeat = Heartbeat(heartbeat_file) if heartbeat_file is not None else None
    if heartbeat is not None:
        # Fail before the engine handshake and the relay poll, so a mistyped path
        # or an unwritable directory is one line at start-up instead of a
        # container that runs for hours and then gets restarted for a stale file.
        try:
            heartbeat.beat()
        except OSError as error:
            _fail(f"--heartbeat-file {heartbeat_file}: {error}", code=2)
    secret = _nonce_secret(nonce_secret, nonce_secret_file)
    params = _resolve_network(ctx, network)
    variants = _node_variants(node, params) if node is not None else None
    if variants is None or variant not in variants:
        _run(lambda: params.variant(variant))
    passphrase = _passphrase(ctx, confirm=False)
    wallet = _run(lambda: load_wallet(key, passphrase))
    _check_network(ctx, network, wallet.network)
    selected = variants.get(variant) if variants is not None else None
    ruleset = selected.ruleset if selected is not None and selected.ruleset is not None else variant
    engine = _run(
        lambda: open_engine(
            engine_profile,
            binary=engine_path,
            chess960=is_chess960(ruleset),
        )
    )
    witness_keys = _witness_keys(params, relay_witness_key or [], relay_witness_key_file or [])
    config = MinerConfig.for_network(
        params,
        wallet.signer,
        relay_url=relay,
        node_url=node,
        nodes_per_move=nodes_per_move or params.nodes_per_move,
        depth=depth,
        max_games_per_epoch=max_games_per_epoch or params.rounds_per_epoch,
        nonce_secret=secret,
        witness_keys=witness_keys,
        witness_urls=tuple(witness_url or ()),
        resign_after_plies=resign_after_plies,
        variant=variant,
        variants=variants,
        move_delay_seconds=move_delay_seconds,
        submit_timeout_claims=submit_timeout_claims,
    )
    miner = EngineMiner(config, engine=engine)
    if not _options(ctx).json_output:
        typer.echo(
            f"miner {wallet.address} on {params.network_id} variant {variant} "
            f"polling {relay} with {engine.fingerprint}"
        )
        if secret is not None and node is None:
            typer.echo("--nonce-secret needs --node; the availability pipeline is off", err=True)
        if submit_timeout_claims and node is None:
            typer.echo(
                "--submit-timeout-claims needs --node; timeout claims stay local",
                err=True,
            )
    polls = 0
    joined: list[str] = []
    moves: list[str] = []
    results: list[str] = []
    proofs: list[str] = []
    claims: list[str] = []
    claim_transactions: dict[str, dict[str, object]] = {}
    resignations: list[str] = []
    refusals: list[str] = []
    started = time.monotonic()
    try:
        while True:
            tick = miner.run_once()
            if heartbeat is not None:
                heartbeat.beat_or_warn()
            polls += 1
            joined.extend(tick.joined)
            moves.extend(tick.moves)
            results.extend(tick.results)
            proofs.extend(tick.proofs)
            claims.extend(tick.claims)
            for action in tick.claim_submissions:
                claim_transactions[action.txid] = action.as_dict()
            resignations.extend(tick.resignations)
            refusals.extend(tick.refusals)
            if iterations and polls >= iterations:
                break
            time.sleep(poll_seconds)
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        typer.echo("interrupted; shutting down", err=True)
    finally:
        miner.close()
    payload = {
        "address": wallet.address,
        "network": params.network_id,
        "variant": variant,
        "relay": relay,
        "engine": engine.fingerprint,
        "polls": polls,
        "seconds": round(time.monotonic() - started, 3),
        "joined": joined,
        "moves": moves,
        "results": results,
        "proofs": proofs,
        "claims": claims,
        "claim_transactions": list(claim_transactions.values()),
        "resignations": resignations,
        "refusals": refusals,
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(
        f"stopped after {polls} polls ({payload['seconds']}s): "
        f"{len(joined)} joins, {len(moves)} moves, {len(results)} results, "
        f"{len(proofs)} proofs, {len(claims)} timeout claims "
        f"({len(claim_transactions)} submitted), "
        f"{len(resignations)} resignations"
    )
    for claim in claim_transactions.values():
        typer.echo(
            f"  timeout claim {claim['match_id']}: txid {claim['txid']}"
            + (" (in a block)" if claim["included"] else "")
        )
    for reason in dict.fromkeys(refusals):
        typer.echo(f"  refused: {reason}")


@miner_app.command("register")
def miner_register(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile to register.")],
    endpoint: Annotated[str, typer.Option("--endpoint", help="Public endpoint the relay dials.")],
    bond: Annotated[int, typer.Option("--bond", help="Bond to lock, in whole coins.")] = 10,
    engine: Annotated[
        str,
        typer.Option("--engine", help="Engine fingerprint recorded on chain."),
    ] = "stockfish-19",
    variant: Annotated[
        str,
        typer.Option(
            "--variant",
            help=(
                "Variant this registration plays: standard or a registered token's "
                "internal name (token-<ticket>)."
            ),
        ),
    ] = "standard",
    node: Annotated[
        str | None,
        typer.Option("--node", help="Node base URL that receives the transaction."),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
) -> None:
    """Sign a registration transaction against the local chain and submit it."""
    passphrase = _passphrase(ctx, confirm=False)
    wallet = _run(lambda: load_wallet(key, passphrase))
    _check_network(ctx, network, wallet.network)
    params = wallet.network_params
    with _local_node(ctx, params.network_id) as service:
        tx = _run(
            lambda: WalletService(params, service.chain.state, chain=service.chain).build_register(
                wallet.signer,
                endpoint=endpoint,
                engine=engine,
                bond=coins_to_units(bond),
                variant=variant,
            )
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    payload = {
        "txid": txid(tx),
        "network": params.network_id,
        "miner": wallet.address,
        "endpoint": endpoint,
        "engine": engine,
        "variant": variant,
        "bond": coins_to_units(bond),
        "accepted": receipt.get("accepted"),
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(
        f"registered {wallet.address} for {variant} with a {_coins(coins_to_units(bond))} bond"
    )
    typer.echo(f"txid: {payload['txid']}")


@miner_app.command("availability")
def miner_availability(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile committing availability.")],
    max_games: Annotated[
        int, typer.Option("--max-games", help="Games the miner offers in the target epoch.")
    ] = 1,
    nonce_secret: Annotated[
        str | None,
        typer.Option("--nonce-secret", help="32-byte hex secret (default: freshly generated)."),
    ] = None,
    node: Annotated[
        str | None,
        typer.Option("--node", help="Node base URL that receives the transaction."),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
) -> None:
    """Commit availability for the epoch two ahead; print the secret and the reveal deadline."""
    passphrase = _passphrase(ctx, confirm=False)
    wallet = _run(lambda: load_wallet(key, passphrase))
    _check_network(ctx, network, wallet.network)
    params = wallet.network_params
    secret = nonce_secret or secrets.token_hex(32)
    with _local_node(ctx, params.network_id) as service:
        wallet_service = WalletService(params, service.chain.state, chain=service.chain)
        tx = _run(
            lambda: wallet_service.build_availability(
                wallet.signer,
                nonce_secret=secret,
                max_games=max_games,
            )
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    target = tx.payload.get("epoch")
    if not isinstance(target, int):
        _fail("the availability transaction carries no target epoch")
    deadline = reveal_deadline_tip(target, params)
    payload = {
        "txid": txid(tx),
        "network": params.network_id,
        "miner": wallet.address,
        "epoch": target,
        "max_games": max_games,
        "commitment": tx.payload.get("commitment"),
        "nonce_secret": secret,
        "reveal_by_tip": deadline,
        "accepted": receipt.get("accepted"),
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(f"committed availability for epoch {target} ({max_games} games)")
    typer.echo(f"txid: {payload['txid']}")
    typer.echo(f"nonce secret (needed for the reveal): {secret}")
    typer.echo(
        f"reveal by tip {deadline} (block {deadline + 1} is the last of "
        f"epoch {target - 1}), or the commitment is void"
    )


@miner_app.command("reveal")
def miner_reveal(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile revealing availability.")],
    nonce_secret: Annotated[
        str,
        typer.Option("--nonce-secret", help="The 32-byte hex secret used in the commitment."),
    ],
    node: Annotated[
        str | None,
        typer.Option("--node", help="Node base URL that receives the transaction."),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
) -> None:
    """Reveal the availability nonce so the epoch's beacon can be derived."""
    passphrase = _passphrase(ctx, confirm=False)
    wallet = _run(lambda: load_wallet(key, passphrase))
    _check_network(ctx, network, wallet.network)
    params = wallet.network_params
    with _local_node(ctx, params.network_id) as service:
        tx = _run(
            lambda: WalletService(params, service.chain.state, chain=service.chain).build_reveal(
                wallet.signer,
                nonce_secret,
            )
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    payload = {
        "txid": txid(tx),
        "network": params.network_id,
        "miner": wallet.address,
        "epoch": tx.payload.get("epoch"),
        "accepted": receipt.get("accepted"),
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(f"revealed for epoch {payload['epoch']}")
    typer.echo(f"txid: {payload['txid']}")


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
    max_games_per_block: Annotated[
        int,
        typer.Option("--max-games-per-block", help="Games this token rewards in one block."),
    ] = 1,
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
    variant = _run(lambda: token_variant_name(ticket))
    raw_clock = (time_control_initial_ms, time_control_increment_ms, time_control_delay_ms)
    if time_control is not None:
        if any(value is not None for value in raw_clock):
            _fail(
                "--time-control cannot be combined with --time-control-initial-ms, "
                "--time-control-increment-ms or --time-control-delay-ms",
                code=2,
            )
        control = _run(lambda: time_control_from_tag(time_control))
    else:
        control = _run(
            lambda: TimeControl(
                initial_ms=(
                    DEFAULT_TIME_CONTROL_INITIAL_MS
                    if time_control_initial_ms is None
                    else time_control_initial_ms
                ),
                increment_ms=(
                    DEFAULT_TIME_CONTROL_INCREMENT_MS
                    if time_control_increment_ms is None
                    else time_control_increment_ms
                ),
                delay_ms=(
                    DEFAULT_TIME_CONTROL_DELAY_MS
                    if time_control_delay_ms is None
                    else time_control_delay_ms
                ),
            )
        )
    params = _resolve_network(ctx, network)
    wallet = _wallet_for(ctx, key, network)
    with _account_source(ctx, params, wallet.address, node) as accounts:
        tx = _run(
            lambda: accounts.service.build_register_token(
                wallet.signer,
                ticket=ticket,
                ruleset=ruleset,
                symbol=ticker,
                display_name=name,
                subsidy=coins_to_units(subsidy, decimals=decimals),
                initial_supply=coins_to_units(initial_supply, decimals=decimals),
                decimals=decimals,
                halving_interval=halving_interval,
                max_supply=max_supply,
                min_plies=min_plies,
                max_games_per_block=max_games_per_block,
                start_fen=start_fen,
                opening_book=opening_book,
                openings=tuple(openings or ()),
                time_control_initial_ms=control.initial_ms,
                time_control_increment_ms=control.increment_ms,
                time_control_delay_ms=control.delay_ms,
                time_control_first_moves=control.first_period_moves,
                time_control_periods=tuple(control.periods),
                fee=fee,
            )
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    control_payload = {
        "initial_ms": control.initial_ms,
        "increment_ms": control.increment_ms,
    }
    if control.delay_ms:
        control_payload["delay_ms"] = control.delay_ms
    payload = {
        **_transaction_summary(tx, receipt),
        "ticket": ticket,
        "variant": variant,
        "asset": derive_token_asset_id(ticket, decimals, ruleset),
        "name": name,
        "symbol": ticker,
        "ruleset": ruleset,
        "initial_supply": coins_to_units(initial_supply, decimals=decimals),
        "subsidy": coins_to_units(subsidy, decimals=decimals),
        "time_control": control_payload,
    }
    if "start_fen" in tx.payload:
        payload["start_fen"] = tx.payload["start_fen"]
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(
        f"registered token {ticket} as {name} ({ticker}), variant {variant}, "
        f"asset {payload['asset']}"
    )
    typer.echo(f"time control: {time_control_tag(control)}")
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
    node: Annotated[
        str | None, typer.Option("--node", help="Node that receives the transaction.")
    ] = None,
    network: Annotated[str | None, typer.Option("--network", help="Require this network.")] = None,
) -> None:
    """Swap one pool side for the other, with a minimum output in the signature."""
    if min_out is not None and min_out < 0:
        _fail("--min-out cannot be negative", code=2)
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
    with _account_source(ctx, params, wallet.address, node) as accounts:
        tx = _run(
            lambda: accounts.service.build_swap(
                wallet.signer,
                pool_id=pool_id,
                asset_in=asset_in,
                amount_in=coins_to_units(amount_in),
                min_amount_out=minimum,
                fee=fee,
            )
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    _report_transaction(
        ctx,
        tx,
        receipt,
        f"swapped {_coins(coins_to_units(amount_in))} for at least {_coins(minimum)}",
    )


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


if __name__ == "__main__":  # pragma: no cover - console-script parity
    app()
