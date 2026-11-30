"""Talking to a node over HTTP: local nodes, accounts and document reads."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass

import httpx
import typer

from sccp.chain import dex
from sccp.chain.storage import Storage
from sccp.chain.tx import txid
from sccp.config import (
    NetworkParams,
    VariantParams,
)
from sccp.errors import SccpError, WalletServiceError
from sccp.miner.engine_miner import NodeClient
from sccp.miner.epoch_follower import _token_variants
from sccp.node.service import NodeService
from sccp.protocol.models import Transaction
from sccp.wallet.service import WalletService

from ._support import DEFAULT_NODE_URL, _echo_json, _fail, _options, _resolve_network, _run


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
    *,
    extra: Mapping[str, object] | None = None,
) -> None:
    """Print one accepted transaction in JSON or human form.

    ``extra`` adds fields to the JSON object for a command whose work spans more
    than one transaction -- ``dex swap --private`` reports the reveal it executed
    and names the commitment that authorised it.
    """
    payload = {**_transaction_summary(tx, receipt), **(extra or {})}
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(message)
    typer.echo(f"txid: {payload['txid']}")
