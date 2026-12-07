"""Keep the stack's seats registered on chain.

Every seat is a *standing* registration (docs/design/NO_BOND.md §3): a miner is
matchable as long as it has a registered key and is not banned, and a clock
witness counts toward ``clock_witness_quorum`` for as long as its record exists.
Nothing is leased and nothing locks a bond, so a seat cannot lapse the way it
could under the old lease-and-bond model -- the expiry this script once fought to
stay ahead of simply does not exist any more.

What can still be missing is the registration itself: a freshly reset chain, a
new stack, or a key that was never posted. This script keeps each seat present:

* a miner with no registered key gets ``register`` (fee only);
* a witness with no witness record gets ``register_witness`` (fee only, standing).

A banned seat is left alone: the chain refuses a registration from a banned
address, and the ban is the consequence of an equivocation the operator chose to
accept, so the keeper reports the refusal and moves on.

Usage::

    python deploy/keep_testnet_seats.py --node http://node:8645 --keys-dir /stack/keys

Like the drip, this is a testnet convenience built on the node's public
``POST /v1/tx``: it never builds blocks, holds no roster slot or witness key of
its own, and the node validates every registration exactly like any wallet's. The
stack passphrase is published because the stack's keyfiles are; never run this
against a network whose keys are worth anything.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import httpx

from sccp.chain.tx import sign_transaction, txid
from sccp.config import TESTNET, NetworkParams
from sccp.crypto.wallet import Wallet, load_wallet
from sccp.protocol.models import Transaction, TxType

WITNESS_PREFIX: Final = "witness-"
MINER_PREFIX: Final = "miner-"

POLL_SECONDS: Final = 30.0
"""How often to re-check the seats: every round is a handful of small GETs."""

WITNESS: Final = "witness"
MINER: Final = "miner"

DEFAULT_ENGINE: Final = "keeper"
"""Engine fingerprint recorded when the keeper registers a miner itself.

A seat's own process knows its engine and registers with it. The keeper only posts
a registration when the key is missing from the chain entirely (a reset stack, a
brand-new key), and this label says the keeper, not the miner, put it there.
"""


class KeeperError(RuntimeError):
    """The keeper could not read the node or submit a registration."""


@dataclass(frozen=True, slots=True)
class Seat:
    """One keyfile in the stack whose registration the keeper ensures."""

    name: str
    kind: str
    keyfile: Path


def seat_kind(name: str) -> str | None:
    """Whether ``name`` is a witness seat, a miner seat, or neither."""
    if name.startswith(WITNESS_PREFIX):
        return WITNESS
    if name.startswith(MINER_PREFIX):
        return MINER
    return None


def discover_seats(keys_dir: Path) -> tuple[Seat, ...]:
    """Every ``witness-N.key`` and ``miner-N.key`` under ``keys_dir``, sorted.

    Other keyfiles a stack may hold -- the faucet's, a role seat's -- are left
    alone: the keeper registers the fixed seats whose keys it was given and
    nothing else.
    """
    seats: list[Seat] = []
    for path in sorted(keys_dir.glob("*.key")):
        kind = seat_kind(path.stem)
        if kind is None:
            continue
        seats.append(Seat(name=path.stem, kind=kind, keyfile=path))
    return tuple(seats)


def is_registered(kind: str, account: Mapping[str, object]) -> bool:
    """Whether ``account`` already carries the registration a ``kind`` seat needs.

    A miner is registered when the account has a public key; a clock witness is
    registered when it holds a witness record, which the account view reports as
    ``clock_witness``. Both registrations are standing and bond-free, so presence
    is the whole question.
    """
    if kind == MINER:
        key = account.get("public_key")
        return isinstance(key, str) and bool(key)
    flag = account.get("clock_witness")
    return flag is True


def _int_field(account: Mapping[str, object], field: str) -> int:
    value = account.get(field)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise KeeperError(f"the account view reported an invalid {field}: {value!r}")
    return value


def registration_payload(kind: str, public_key: str) -> dict[str, object]:
    """The payload a fresh registration of ``kind`` carries: fee only, no bond."""
    if kind == MINER:
        return {"public_key": public_key, "engine": DEFAULT_ENGINE}
    return {"public_key": public_key}


def registration_transaction(
    seat: Seat,
    wallet: Wallet,
    params: NetworkParams,
    *,
    nonce: int,
) -> Transaction:
    """Sign the registration ``seat`` needs as one transaction from its key."""
    tx = Transaction(
        network=params.network_id,
        type=TxType.REGISTER if seat.kind == MINER else TxType.REGISTER_WITNESS,
        sender=wallet.address,
        nonce=nonce,
        fee=params.min_fee,
        payload=registration_payload(seat.kind, wallet.signer.public_key_hex),
    )
    return sign_transaction(wallet.signer, tx)


def _get_object(client: httpx.Client, path: str) -> Mapping[str, object]:
    """GET ``path`` and return a JSON object, or raise :class:`KeeperError`."""
    response = client.get(path)
    if response.status_code >= 300:
        raise KeeperError(f"GET {path}: HTTP {response.status_code} {response.text}")
    document = response.json()
    if not isinstance(document, Mapping):
        raise KeeperError(f"GET {path} did not return an object")
    return document


def ensure_seat(
    client: httpx.Client,
    seat: Seat,
    *,
    params: NetworkParams,
    passphrase: str,
) -> str | None:
    """Register ``seat`` if the chain has no record of it; return the txid.

    Returns ``None`` when the seat is already registered. The nonce is read
    immediately before signing, so the window in which the seat's own process
    could invalidate it is one request wide; a miner that loses that race has its
    own transaction refused and resubmits on its next poll.
    """
    wallet = load_wallet(seat.keyfile, passphrase)
    if wallet.network != params.network_id:
        raise KeeperError(f"{seat.keyfile} belongs to {wallet.network}, not {params.network_id}")
    account = _get_object(client, f"/v1/accounts/{wallet.address}")
    if is_registered(seat.kind, account):
        return None
    tx = registration_transaction(
        seat,
        wallet,
        params,
        nonce=_int_field(account, "nonce"),
    )
    response = client.post("/v1/tx", json=tx.model_dump(mode="json"))
    if response.status_code >= 300:
        raise KeeperError(
            f"the node refused the {seat.name} registration: "
            f"HTTP {response.status_code} {response.text}"
        )
    accepted = response.json()
    digest = accepted.get("txid") if isinstance(accepted, Mapping) else None
    return digest if isinstance(digest, str) else txid(tx)


def ensure_round(
    client: httpx.Client,
    seats: Iterable[Seat],
    *,
    params: NetworkParams = TESTNET,
    passphrase: str,
) -> int:
    """Register every missing seat once and return how many registrations were sent.

    One seat's failure must not stop the others: a stack with a broken key still
    needs its healthy seats on chain while someone fixes the broken one.
    """
    registered = 0
    for seat in seats:
        try:
            digest = ensure_seat(client, seat, params=params, passphrase=passphrase)
        except (httpx.HTTPError, KeeperError, ValueError, OSError) as exc:
            print(f"keeper: {seat.name}: {exc}", file=sys.stderr)
            continue
        if digest is not None:
            registered += 1
            print(f"registered the {seat.kind} seat {seat.name} (txid {digest})")
    return registered


def run(
    client: httpx.Client,
    seats: Iterable[Seat],
    *,
    params: NetworkParams = TESTNET,
    passphrase: str,
    poll_seconds: float = POLL_SECONDS,
    rounds: int | None = None,
) -> int:
    """Register missing seats until stopped (``rounds`` caps the loop); return the total.

    A node that is restarting, syncing or behind answers 503 or times out; that
    is a reason to wait, not to exit, because the keeper giving up is the missing
    registration it exists to prevent.
    """
    kept = list(seats)
    registered = 0
    completed = 0
    while rounds is None or completed < rounds:
        completed += 1
        try:
            registered += ensure_round(
                client,
                kept,
                params=params,
                passphrase=passphrase,
            )
        except (httpx.HTTPError, KeeperError, ValueError, OSError) as exc:
            print(f"keeper: {exc}", file=sys.stderr)
        if rounds is None or completed < rounds:
            time.sleep(poll_seconds)
    return registered


def _parser() -> argparse.ArgumentParser:
    """The command line ``main`` reads, exposed so a deploy can be checked against it."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--node",
        default="http://node:8645",
        help="Base URL of the node that receives the registrations.",
    )
    parser.add_argument(
        "--keys-dir",
        type=Path,
        default=Path("/stack/keys"),
        help="Directory holding the stack's miner-N.key and witness-N.key files.",
    )
    parser.add_argument(
        "--passphrase-file",
        type=Path,
        default=Path("/stack/passphrase"),
        help="File holding the stack passphrase the keyfiles were written with.",
    )
    parser.add_argument(
        "--poll-seconds",
        type=float,
        default=POLL_SECONDS,
        help="Seconds between rounds of registration checks.",
    )
    parser.add_argument("--once", action="store_true", help="Check and register once, then exit.")
    return parser


def main() -> None:
    """Parse arguments and keep the seats registered until the process is stopped."""
    parser = _parser()
    arguments = parser.parse_args()
    if arguments.poll_seconds <= 0:
        parser.error("--poll-seconds must be positive")
    try:
        passphrase = arguments.passphrase_file.read_text(encoding="utf-8").strip()
    except OSError as exc:
        parser.error(f"--passphrase-file {arguments.passphrase_file}: {exc}")
    if not passphrase:  # pragma: no cover - argparse error path exits the process
        parser.error(f"--passphrase-file {arguments.passphrase_file} is empty")
    seats = discover_seats(arguments.keys_dir)
    if not seats:  # pragma: no cover - argparse error path exits the process
        parser.error(f"no miner-N.key or witness-N.key files under {arguments.keys_dir}")
    print(f"keeping {len(seats)} seat(s) registered: {', '.join(seat.name for seat in seats)}")
    with httpx.Client(base_url=arguments.node, timeout=30) as client:
        run(
            client,
            seats,
            passphrase=passphrase,
            poll_seconds=arguments.poll_seconds,
            rounds=1 if arguments.once else None,
        )


if __name__ == "__main__":
    main()
