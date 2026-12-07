"""Keep the stack's leased seats alive past the epoch their lease names.

Every seat on this chain is a lease. ``register`` registers a miner for
``registration_epochs``; ``register_witness`` registers a clock witness for the
same number. Nothing renews either on its own, and the two failures are
different but both fatal to the deployment:

* A miner whose lease ran out stops being matchable: its availability commits
  are refused, so it falls off the roster, and a round it cannot fill settles a
  draw instead of a game.
* A witness whose seat ran out stops counting toward ``clock_witness_quorum``.
  Below the quorum a flag can never settle, so the relay refuses to pair at
  all: the stack stops playing rather than playing badly.

This script keeps both alive from outside the node. It reads the stack's
keyfiles, asks the node what each address's lease covers, and -- when a lease is
within ``--lead-epochs`` of running out, or a miner's bond has fallen below the
floor -- signs and submits the renewal:

* a witness gets ``register_witness`` again, which the chain applies as a
  renewal and charges only the fee, because the bond the seat already holds is
  carried rather than locked twice;
* a miner gets ``update_registration`` with ``extend_epochs``, which moves the
  lease forward, and with ``bond`` when the seat has fallen below ``min_bond``,
  which tops the bond back up to the floor -- a registered but under-bonded seat
  has its availability refused exactly like a lapsed one.

The testnet's epoch is a few minutes, so a twenty-epoch lease is under an hour:
without this the stack dies on a schedule, and it did -- on 2026-11-30 the fleet
lapsed at epoch 25 and neither a witness seat nor a miner registration could be
revived until they were renewed by hand.

A seat that is unbonding is left alone. ``unregister`` and ``unregister_witness``
are how an operator retires a seat on purpose, and renewing one would undo that;
retiring a seat also means taking its keyfile out of the directory this reads, so
a later round does not re-seat it after the withdrawal.

Usage::

    python deploy/keep_testnet_seats.py --node http://node:8645 --keys-dir /stack/keys

Like the drip, this is a testnet convenience built on the node's public
``POST /v1/tx``: it never builds blocks, holds no roster slot or witness key of
its own, and the node validates every renewal exactly like any wallet's. The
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

from sccp.chain.state import epoch_of
from sccp.chain.tx import sign_transaction, txid
from sccp.config import TESTNET, NetworkParams
from sccp.crypto.wallet import Wallet, load_wallet
from sccp.protocol.models import Transaction, TxType

WITNESS_PREFIX: Final = "witness-"
MINER_PREFIX: Final = "miner-"

LEAD_EPOCHS: Final = 5
"""Renew a seat this many epochs before its lease runs out.

The lease is twenty epochs on the testnet and one epoch is a few minutes, so a
quarter of it is long enough to survive a restarted keeper and short enough that
a renewal costs one fee rather than re-arming a lease that was never near its
end.
"""

POLL_SECONDS: Final = 30.0
"""How often to re-read the leases: every round is a handful of small GETs."""

WITNESS: Final = "witness"
MINER: Final = "miner"


class KeeperError(RuntimeError):
    """The keeper could not read the node or submit a renewal."""


@dataclass(frozen=True, slots=True)
class Seat:
    """One keyfile in the stack whose lease the keeper renews."""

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
    alone: the keeper renews the fixed seats whose keys it was given and nothing
    else.
    """
    seats: list[Seat] = []
    for path in sorted(keys_dir.glob("*.key")):
        kind = seat_kind(path.stem)
        if kind is None:
            continue
        seats.append(Seat(name=path.stem, kind=kind, keyfile=path))
    return tuple(seats)


def seat_lease(kind: str, account: Mapping[str, object]) -> int | None:
    """The last epoch ``account``'s seat covers, or ``None`` with no lease.

    A miner's lease is on the account and a witness seat is a record of its own,
    so the two are read from different fields of the same answer.
    """
    field = "witness_until_epoch" if kind == WITNESS else "registered_until_epoch"
    value = account.get(field)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise KeeperError(f"the account view reported an invalid {field}: {value!r}")
    return value


def renewal_due(lease: int | None, epoch: int, lead_epochs: int) -> bool:
    """Whether a seat whose lease covers through ``lease`` needs renewing now."""
    return lease is None or lease - epoch <= lead_epochs


def _int_field(account: Mapping[str, object], field: str) -> int:
    value = account.get(field)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise KeeperError(f"the account view reported an invalid {field}: {value!r}")
    return value


def miner_bond_shortfall(account: Mapping[str, object], params: NetworkParams) -> int:
    """How far a miner's bond sits below ``params.min_bond`` (zero when it holds enough).

    A miner can be registered and still under-bonded: ``update_registration``
    moves the lease without touching the bond, so a slash -- or a renewal capped
    at a partial top-up -- leaves ``bonded`` short of the floor. The chain refuses
    such a seat's availability, so it never reaches a roster and the epoch cannot
    be matched: registered but unplayable. Reading the shortfall here lets the
    keeper top the bond back up with the same renewal transaction.
    """
    return max(0, params.min_bond - _int_field(account, "bonded"))


def renewal_payload(
    seat: Seat, account: Mapping[str, object], params: NetworkParams
) -> dict[str, object]:
    """The payload that renews ``seat``, read off the node's account view.

    A witness renewal re-registers the seat at the bond it already holds, which
    the chain carries instead of locking it twice; ``clock_witness_bond`` is the
    floor, so a seat a slash took below it is topped back up to a bond the
    network will count. A miner renewal is ``update_registration``: the lease
    moves forward, and a bond below ``min_bond`` is topped back up to the floor,
    because a registered seat the chain will not let commit availability is no
    more matchable than a lapsed one.
    """
    if seat.kind == WITNESS:
        carried = account.get("witness_bond")
        if carried is not None and (not isinstance(carried, int) or isinstance(carried, bool)):
            raise KeeperError(f"the account view reported an invalid witness_bond: {carried!r}")
        return {"bond": max(params.clock_witness_bond, carried or 0)}
    payload: dict[str, object] = {"extend_epochs": params.registration_epochs}
    shortfall = miner_bond_shortfall(account, params)
    if shortfall > 0:
        payload["bond"] = shortfall
    return payload


def renewal_transaction(
    seat: Seat,
    wallet: Wallet,
    params: NetworkParams,
    *,
    nonce: int,
    payload: Mapping[str, object],
) -> Transaction:
    """Sign the renewal ``payload`` as one transaction from ``seat``'s key."""
    tx = Transaction(
        network=params.network_id,
        type=TxType.REGISTER_WITNESS if seat.kind == WITNESS else TxType.UPDATE_REGISTRATION,
        sender=wallet.address,
        nonce=nonce,
        fee=params.min_fee,
        payload={"public_key": wallet.signer.public_key_hex, **payload},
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


def current_epoch(client: httpx.Client, params: NetworkParams) -> int:
    """The epoch the node's tip is in."""
    status = _get_object(client, "/v1/status")
    height = status.get("height")
    if not isinstance(height, int) or isinstance(height, bool) or height < 0:
        raise KeeperError(f"/v1/status reported an invalid height: {height!r}")
    return epoch_of(height, params)


def renew_seat(
    client: httpx.Client,
    seat: Seat,
    *,
    params: NetworkParams,
    passphrase: str,
    epoch: int,
    lead_epochs: int,
) -> str | None:
    """Renew ``seat`` when its lease is due or its miner bond is short; return the txid.

    Returns ``None`` when the seat has nothing to renew.

    The nonce is read immediately before signing, so the window in which the
    seat's own process could invalidate it is one request wide. A miner that
    loses that race has its own availability transaction refused and resubmits
    on its next poll, a second later; a witness key submits nothing else, so it
    cannot lose it at all.
    """
    wallet = load_wallet(seat.keyfile, passphrase)
    if wallet.network != params.network_id:
        raise KeeperError(f"{seat.keyfile} belongs to {wallet.network}, not {params.network_id}")
    account = _get_object(client, f"/v1/accounts/{wallet.address}")
    if account.get("unbonding_height") is not None:
        # The operator started the exit on purpose; renewing the seat would undo
        # it. Withdrawing is the rest of that exit and needs no help from here.
        return None
    lease_due = renewal_due(seat_lease(seat.kind, account), epoch, lead_epochs)
    # A miner below ``min_bond`` is registered but unplayable: the chain refuses
    # its availability, so it needs the renewal even when its lease still has
    # epochs left on it.
    under_bonded = seat.kind == MINER and miner_bond_shortfall(account, params) > 0
    if not lease_due and not under_bonded:
        return None
    payload = renewal_payload(seat, account, params)
    if seat.kind == MINER and not lease_due:
        # The lease is healthy and only the bond needs topping up; sending
        # ``extend_epochs`` too would re-arm it every round until the bond caught
        # up and spend a fee each time.
        payload.pop("extend_epochs", None)
    tx = renewal_transaction(
        seat,
        wallet,
        params,
        nonce=_int_field(account, "nonce"),
        payload=payload,
    )
    response = client.post("/v1/tx", json=tx.model_dump(mode="json"))
    if response.status_code >= 300:
        raise KeeperError(
            f"the node refused the {seat.name} renewal: HTTP {response.status_code} {response.text}"
        )
    accepted = response.json()
    digest = accepted.get("txid") if isinstance(accepted, Mapping) else None
    return digest if isinstance(digest, str) else txid(tx)


def renew_round(
    client: httpx.Client,
    seats: Iterable[Seat],
    *,
    params: NetworkParams = TESTNET,
    passphrase: str,
    lead_epochs: int = LEAD_EPOCHS,
) -> int:
    """Renew every due seat once and return how many renewals were sent.

    One seat's failure must not stop the others: a fleet that lapsed below
    quorum is exactly the state this runs in, and the seats that still work have
    to be kept alive while someone funds or re-registers the broken one.
    """
    epoch = current_epoch(client, params)
    renewed = 0
    for seat in seats:
        try:
            digest = renew_seat(
                client,
                seat,
                params=params,
                passphrase=passphrase,
                epoch=epoch,
                lead_epochs=lead_epochs,
            )
        except (httpx.HTTPError, KeeperError, ValueError, OSError) as exc:
            print(f"keeper: {seat.name}: {exc}", file=sys.stderr)
            continue
        if digest is not None:
            renewed += 1
            print(f"renewed the {seat.kind} seat {seat.name} in epoch {epoch} (txid {digest})")
    return renewed


def run(
    client: httpx.Client,
    seats: Iterable[Seat],
    *,
    params: NetworkParams = TESTNET,
    passphrase: str,
    lead_epochs: int = LEAD_EPOCHS,
    poll_seconds: float = POLL_SECONDS,
    rounds: int | None = None,
) -> int:
    """Renew until stopped (``rounds`` caps the loop) and return the total sent.

    A node that is restarting, syncing or behind answers 503 or times out; that
    is a reason to wait, not to exit, because the keeper giving up is the lapse
    it exists to prevent.
    """
    kept = list(seats)
    renewed = 0
    completed = 0
    while rounds is None or completed < rounds:
        completed += 1
        try:
            renewed += renew_round(
                client,
                kept,
                params=params,
                passphrase=passphrase,
                lead_epochs=lead_epochs,
            )
        except (httpx.HTTPError, KeeperError, ValueError, OSError) as exc:
            print(f"keeper: {exc}", file=sys.stderr)
        if rounds is None or completed < rounds:
            time.sleep(poll_seconds)
    return renewed


def _parser() -> argparse.ArgumentParser:
    """The command line ``main`` reads, exposed so a deploy can be checked against it."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--node",
        default="http://node:8645",
        help="Base URL of the node that receives the renewals.",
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
        "--lead-epochs",
        type=int,
        default=LEAD_EPOCHS,
        help="Renew a seat this many epochs before its lease runs out.",
    )
    parser.add_argument(
        "--poll-seconds",
        type=float,
        default=POLL_SECONDS,
        help="Seconds between rounds of lease checks.",
    )
    parser.add_argument("--once", action="store_true", help="Check and renew once, then exit.")
    return parser


def main() -> None:
    """Parse arguments and keep the seats alive until the process is stopped."""
    parser = _parser()
    arguments = parser.parse_args()
    if arguments.poll_seconds <= 0:
        parser.error("--poll-seconds must be positive")
    if arguments.lead_epochs < 0:
        parser.error("--lead-epochs cannot be negative")
    try:
        passphrase = arguments.passphrase_file.read_text(encoding="utf-8").strip()
    except OSError as exc:
        parser.error(f"--passphrase-file {arguments.passphrase_file}: {exc}")
    if not passphrase:  # pragma: no cover - argparse error path exits the process
        parser.error(f"--passphrase-file {arguments.passphrase_file} is empty")
    seats = discover_seats(arguments.keys_dir)
    if not seats:  # pragma: no cover - argparse error path exits the process
        parser.error(f"no miner-N.key or witness-N.key files under {arguments.keys_dir}")
    print(
        f"keeping {len(seats)} seat(s) alive within {arguments.lead_epochs} epoch(s) of their "
        f"lease end: {', '.join(seat.name for seat in seats)}"
    )
    with httpx.Client(base_url=arguments.node, timeout=30) as client:
        run(
            client,
            seats,
            passphrase=passphrase,
            lead_epochs=arguments.lead_epochs,
            poll_seconds=arguments.poll_seconds,
            rounds=1 if arguments.once else None,
        )


if __name__ == "__main__":
    main()
