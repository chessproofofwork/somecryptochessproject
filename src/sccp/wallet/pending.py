"""A wallet-side journal of transactions submitted but not yet seen in a block.

A node answers ``GET /v1/transactions/{txid}`` only once a transaction is
sealed; until then the id lives in the mempool and the account's next nonce does
not move. The web wallet keeps the transactions it just submitted in
browser-local storage so the wallet can say "waiting" instead of silently
showing an unchanged balance. This module is the CLI equivalent: one small JSON
file under ``--data-dir`` that :mod:`sccp.cli` appends to after every accepted
submission and reconciles against the node's account view.

The journal is a convenience, never a source of truth. A transaction it does not
list may still be in the mempool, and an entry is dropped as soon as the account
nonce has passed it or the node reports it confirmed. Entries therefore carry no
balance or receipt fields -- everything authoritative is re-read from the node.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sccp.protocol.models import Transaction

PENDING_FILENAME = "pending-transactions.json"
"""Name of the journal inside the data directory."""

PENDING_FORMAT_VERSION = 1
"""Schema version of the journal document."""

DEFAULT_PENDING_TTL_SECONDS = 7 * 24 * 60 * 60
"""How long an unconfirmed entry stays visible before it is treated as dropped."""

_SUBMITTING_GRACE_SECONDS = 2 * 60
"""A row stuck in ``submitting`` is stale after this long."""

_LABELS: dict[str, str] = {
    "transfer": "transfer",
    "register": "registration",
    "register_witness": "witness registration",
    "unregister_witness": "witness unregistration",
    "update_registration": "registration update",
    "unregister": "unregistration",
    "withdraw_bond": "bond withdrawal",
    "availability": "availability commitment",
    "reveal": "availability reveal",
    "timeout_claim": "timeout claim",
    "timeout_dispute": "timeout dispute",
    "slash_evidence": "slash evidence",
    "create_pool": "pool creation",
    "add_liquidity": "liquidity added",
    "remove_liquidity": "liquidity removed",
    "swap": "swap",
    "htlc_lock": "HTLC lock",
    "htlc_claim": "HTLC claim",
    "htlc_refund": "HTLC refund",
    "register_token": "token registration",
}


class PendingBookError(ValueError):
    """The pending journal cannot be read or written."""


@dataclass(frozen=True, slots=True)
class PendingEntry:
    """One transaction this wallet submitted and has not seen sealed yet."""

    txid: str
    network: str
    sender: str
    type: str
    nonce: int | None
    fee: int
    submitted_at: float
    status: str = "pending"
    label: str = ""
    recipient: str | None = None
    amount: int | None = None
    asset: str | None = None

    @classmethod
    def from_transaction(
        cls,
        tx: Transaction,
        *,
        submitted_at: float | None = None,
        status: str = "pending",
    ) -> PendingEntry:
        """Build an entry from a signed transaction.

        Only display fields are copied out of the payload; the signed body stays
        with the caller and the node.
        """
        from sccp.chain.tx import txid as transaction_id

        payload = tx.payload
        return cls(
            txid=transaction_id(tx),
            network=tx.network,
            sender=tx.sender,
            type=str(tx.type),
            nonce=int(tx.nonce),
            fee=int(tx.fee),
            submitted_at=time.time() if submitted_at is None else submitted_at,
            status=status,
            label=_label_for(str(tx.type)),
            recipient=_first_text(payload, "to", "beneficiary", "recipient"),
            amount=_first_int(payload, "amount", "amount_in", "lock_amount"),
            asset=_first_text(payload, "asset", "asset_in"),
        )

    def as_document(self) -> dict[str, object]:
        """The JSON object stored in the journal."""
        return {
            "txid": self.txid,
            "network": self.network,
            "sender": self.sender,
            "type": self.type,
            "nonce": self.nonce,
            "fee": self.fee,
            "submitted_at": self.submitted_at,
            "status": self.status,
            "label": self.label,
            "recipient": self.recipient,
            "amount": self.amount,
            "asset": self.asset,
        }

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> PendingEntry:
        """Parse one stored object, refusing a malformed journal entry."""
        try:
            txid_value = document["txid"]
            network = document["network"]
            sender = document["sender"]
            type_value = document["type"]
            fee = document["fee"]
            submitted_at = document["submitted_at"]
        except KeyError as exc:
            raise PendingBookError(f"pending entry is missing {exc.args[0]!r}") from exc
        if not all(isinstance(value, str) and value for value in (txid_value, network, sender)):
            raise PendingBookError("pending entry has a malformed txid, network or sender")
        if not isinstance(type_value, str) or not type_value:
            raise PendingBookError("pending entry has a malformed type")
        nonce = document.get("nonce")
        if nonce is not None and (not isinstance(nonce, int) or isinstance(nonce, bool)):
            raise PendingBookError("pending entry has a malformed nonce")
        if not isinstance(fee, int) or isinstance(fee, bool):
            raise PendingBookError("pending entry has a malformed fee")
        if not isinstance(submitted_at, (int, float)) or isinstance(submitted_at, bool):
            raise PendingBookError("pending entry has a malformed submitted_at")
        optional_text: dict[str, str | None] = {}
        for key in ("status", "label", "recipient", "asset"):
            value = document.get(key)
            if value is not None and not isinstance(value, str):
                raise PendingBookError(f"pending entry has a malformed {key}")
            optional_text[key] = value
        amount = document.get("amount")
        if amount is not None and (not isinstance(amount, int) or isinstance(amount, bool)):
            raise PendingBookError("pending entry has a malformed amount")
        return cls(
            txid=txid_value,
            network=network,
            sender=sender,
            type=type_value,
            nonce=nonce,
            fee=fee,
            submitted_at=float(submitted_at),
            status=optional_text["status"] or "pending",
            label=optional_text["label"] or _label_for(type_value),
            recipient=optional_text["recipient"],
            amount=amount,
            asset=optional_text["asset"],
        )


def pending_path(data_dir: Path) -> Path:
    """The journal path for ``--data-dir``."""
    return data_dir / PENDING_FILENAME


def load_pending(path: Path) -> list[PendingEntry]:
    """Read the journal, treating a missing file as an empty one."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise PendingBookError(f"cannot read {path}: {exc}") from exc
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PendingBookError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(document, Mapping):
        raise PendingBookError(f"{path} does not hold a pending-transaction document")
    version = document.get("version")
    if version != PENDING_FORMAT_VERSION:
        raise PendingBookError(
            f"{path} uses pending-journal version {version!r}, not {PENDING_FORMAT_VERSION}"
        )
    raw_entries = document.get("entries", [])
    if not isinstance(raw_entries, list):
        raise PendingBookError(f"{path} has a non-list 'entries' field")
    entries: list[PendingEntry] = []
    for raw in raw_entries:
        if not isinstance(raw, Mapping):
            raise PendingBookError(f"{path} contains a non-object entry")
        entries.append(PendingEntry.from_document(raw))
    return entries


def save_pending(path: Path, entries: Iterable[PendingEntry]) -> None:
    """Write the journal atomically with owner-only permissions."""
    document = {
        "version": PENDING_FORMAT_VERSION,
        "entries": [entry.as_document() for entry in entries],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(document, indent=2, sort_keys=True) + "\n"
    temporary: str | None = None
    try:
        descriptor, temporary = tempfile.mkstemp(
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        temporary = None
    except OSError as exc:
        raise PendingBookError(f"cannot write {path}: {exc}") from exc
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                os.unlink(temporary)


def remember_pending(
    path: Path,
    tx: Transaction,
    *,
    submitted_at: float | None = None,
    status: str = "pending",
) -> PendingEntry:
    """Append one submitted transaction, replacing any earlier copy of it."""
    entry = PendingEntry.from_transaction(tx, submitted_at=submitted_at, status=status)
    entries = [
        existing
        for existing in load_pending(path)
        if not (existing.txid == entry.txid and existing.network == entry.network)
    ]
    entries.append(entry)
    save_pending(path, entries)
    return entry


def forget_pending(
    path: Path,
    *,
    txid: str | None = None,
    network: str | None = None,
    all_entries: bool = False,
) -> int:
    """Drop one transaction, or every transaction, from the journal.

    ``network`` narrows both forms to one chain, so a journal shared by several
    networks cannot drop another chain's rows. A txid and ``all_entries`` are
    mutually exclusive, and no write happens when nothing matched.
    """
    if all_entries and txid is not None:
        raise PendingBookError("forget_pending takes a txid or all_entries=True, not both")
    entries = load_pending(path)
    if all_entries:
        kept = [entry for entry in entries if network is not None and entry.network != network]
    elif txid is None:
        raise PendingBookError("forget_pending needs a txid or all_entries=True")
    else:
        kept = [
            entry
            for entry in entries
            if entry.txid != txid or (network is not None and entry.network != network)
        ]
    removed = len(entries) - len(kept)
    if removed:
        save_pending(path, kept)
    return removed


def entries_for(
    entries: Iterable[PendingEntry], *, network: str, sender: str | None = None
) -> list[PendingEntry]:
    """The entries for one network and, optionally, one sender."""
    selected = [entry for entry in entries if entry.network == network]
    if sender is not None:
        selected = [entry for entry in selected if entry.sender == sender]
    return sorted(
        selected,
        key=lambda entry: (entry.nonce is None, entry.nonce or 0, entry.submitted_at),
    )


def reconcile_pending(
    entries: Iterable[PendingEntry],
    *,
    committed_nonces: Mapping[str, int] | None = None,
    now: float | None = None,
    ttl: float = DEFAULT_PENDING_TTL_SECONDS,
) -> list[PendingEntry]:
    """Drop rows the chain has passed, or that are too old to still be pending.

    ``committed_nonces`` maps ``"network:address"`` to the account's committed
    nonce as the node reported it. An entry with a lower nonce is either sealed
    or permanently invalid, so it is no longer pending either way.
    """
    clock = time.time() if now is None else now
    nonces = committed_nonces or {}
    kept: list[PendingEntry] = []
    for entry in entries:
        age = clock - entry.submitted_at
        if age > ttl:
            continue
        if entry.status == "submitting" and age > _SUBMITTING_GRACE_SECONDS:
            continue
        committed = nonces.get(f"{entry.network}:{entry.sender}")
        if committed is not None and entry.nonce is not None and entry.nonce < committed:
            continue
        kept.append(entry)
    return kept


def _label_for(tx_type: str) -> str:
    return _LABELS.get(tx_type, tx_type.replace("_", " "))


def _first_text(payload: Mapping[str, object], *keys: str) -> str | None:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _first_int(payload: Mapping[str, object], *keys: str) -> int | None:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None
