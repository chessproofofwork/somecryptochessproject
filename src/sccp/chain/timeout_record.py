"""The state record for one timeout claim and its dispute lifecycle.

Kept out of :mod:`sccp.chain.state` as a seam: the record owns its snapshot
shape, while ``State`` owns the registries. The module imports only protocol
models and has no dependency on the ledger state, so there is no import cycle.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from sccp.errors import StateError
from sccp.protocol.models import (
    ClockEvidence,
    MatchCertificate,
    MoveReceipt,
    SignedMove,
    StreamCheckpoint,
)


def _as_int(value: object, name: str) -> int:
    """Coerce a snapshot field to ``int`` or raise :class:`StateError`."""
    if isinstance(value, bool):
        raise StateError(f"{name} must be an integer in a state snapshot")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            pass
    raise StateError(f"{name} must be an integer in a state snapshot")


def _optional_int(document: Mapping[str, object], key: str) -> int | None:
    value = document.get(key)
    return None if value is None else _as_int(value, key)


def _optional_model(document: Mapping[str, object], key: str, model: type[Any]) -> Any:
    value = document.get(key)
    return None if value is None else model.model_validate(value)


@dataclass(slots=True)
class TimeoutClaimRecord:
    """A timeout claim and its dispute/finalisation lifecycle."""

    claim_id: str
    claimant: str
    accused: str
    match_id: str
    opened_height: int
    deadline_height: int
    certificate: MatchCertificate
    clock_evidence: ClockEvidence
    last_move: SignedMove
    disputed_height: int | None = None
    finalised_height: int | None = None
    dispute_deadline_height: int | None = None
    dispute_answered_height: int | None = None
    dispute_bond: int = 0
    dispute_move: SignedMove | None = None
    dispute_receipt: MoveReceipt | None = None
    dispute_checkpoint: StreamCheckpoint | None = None

    @property
    def open(self) -> bool:
        """Whether the claim is neither disputed nor finalised."""
        return self.disputed_height is None and self.finalised_height is None

    @property
    def dispute_pending(self) -> bool:
        """Whether a dispute is waiting for its answer window or bond release."""
        return (
            self.disputed_height is not None
            and self.dispute_answered_height is None
            and self.finalised_height is None
        )

    @property
    def disputed_without_answer(self) -> bool:
        """Whether the claim was disputed and no successful answer restored it."""
        return self.disputed_height is not None and self.dispute_answered_height is None

    def as_dict(self) -> dict[str, object]:
        """Canonical mapping for snapshots."""
        return {
            "claim_id": self.claim_id,
            "claimant": self.claimant,
            "accused": self.accused,
            "match_id": self.match_id,
            "opened_height": self.opened_height,
            "deadline_height": self.deadline_height,
            "certificate": self.certificate.model_dump(mode="json"),
            "clock_evidence": self.clock_evidence.model_dump(mode="json"),
            "last_move": self.last_move.model_dump(mode="json"),
            "disputed_height": self.disputed_height,
            "finalised_height": self.finalised_height,
            "dispute_deadline_height": self.dispute_deadline_height,
            "dispute_answered_height": self.dispute_answered_height,
            "dispute_bond": self.dispute_bond,
            "dispute_move": (
                self.dispute_move.model_dump(mode="json") if self.dispute_move is not None else None
            ),
            "dispute_receipt": (
                self.dispute_receipt.model_dump(mode="json")
                if self.dispute_receipt is not None
                else None
            ),
            "dispute_checkpoint": (
                self.dispute_checkpoint.model_dump(mode="json")
                if self.dispute_checkpoint is not None
                else None
            ),
        }

    def clone(self) -> TimeoutClaimRecord:
        """A copy that owns the lifecycle fields and shares the signed payload.

        Every edit ``chain/timeout.py`` makes to a claim is an assignment to one
        of the scalar lifecycle fields (``disputed_height``, ``dispute_bond``,
        ``finalised_height``), so a shallow copy is exactly what a second state
        needs: the certificate, clock evidence, moves and receipts are frozen
        protocol models that a transition replaces rather than edits, and
        ``State.copy`` already shares those for matches and proofs. Deep-copying
        them was the single largest cost of connecting a block on the live
        testnet chain -- 118 ms of a 139 ms state copy at height 1,600, because
        each one carries two seats' signatures.
        """
        return replace(self)

    @classmethod
    def from_dict(cls, document: Mapping[str, object]) -> TimeoutClaimRecord:
        """Rebuild a claim record from :meth:`as_dict` output."""
        return cls(
            claim_id=str(document["claim_id"]),
            claimant=str(document["claimant"]),
            accused=str(document["accused"]),
            match_id=str(document["match_id"]),
            opened_height=_as_int(document.get("opened_height"), "opened_height"),
            deadline_height=_as_int(document.get("deadline_height"), "deadline_height"),
            certificate=MatchCertificate.model_validate(document["certificate"]),
            clock_evidence=ClockEvidence.model_validate(document["clock_evidence"]),
            last_move=SignedMove.model_validate(document["last_move"]),
            disputed_height=_optional_int(document, "disputed_height"),
            finalised_height=_optional_int(document, "finalised_height"),
            dispute_deadline_height=_optional_int(document, "dispute_deadline_height"),
            dispute_answered_height=_optional_int(document, "dispute_answered_height"),
            dispute_bond=_as_int(document.get("dispute_bond", 0), "dispute_bond"),
            dispute_move=_optional_model(document, "dispute_move", SignedMove),
            dispute_receipt=_optional_model(document, "dispute_receipt", MoveReceipt),
            dispute_checkpoint=_optional_model(document, "dispute_checkpoint", StreamCheckpoint),
        )


__all__ = ["TimeoutClaimRecord"]
