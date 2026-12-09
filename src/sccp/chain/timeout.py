"""Timeout claims, disputes and witness slashing (plan 5.4 and 5.7.1).

A losing seat can always stall, so a flag must be settleable without the stalling
seat's cooperation. The mechanism is a capital-free claim:

1. the winner opens ``timeout_claim`` with the certificate, its last signed move
   and the witness-signed flag bundle at zero -- no bond;
2. the accused may answer with ``timeout_dispute`` before the deadline by
   producing a *later* signed move of its own;
3. if the window closes with no dispute, a ``WinProof`` that references the claim
   finalises it.

Finalisation is deliberately not a separate transaction: it happens when the
proof is accepted, which is the only way the win can enter the chain anyway. The
cost of stalling is not a slash on a locked bond (there is none); it is the match
loss itself, plus the loss of the time-forfeit witness slice that the settling
witnesses are paid instead (docs/design/NO_BOND.md §6).

The chain cannot replay the whole game at claim time (the claim carries no PGN),
so this module checks everything the claim *does* commit to: both start
signatures, the winner's last signed move, a flag receipt at the next ply with a
witness quorum, a zero clock for the flagged seat and a positive clock for the
winner. The full bundle is re-verified when the proof is validated.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import NoReturn

from sccp.chain.slashing import forfeit_pending_rewards
from sccp.chain.state import State, TimeoutClaimRecord
from sccp.crypto.keys import verify_domain
from sccp.crypto.pq import ed25519_public_key
from sccp.errors import (
    ClockError,
    ConfigError,
    KeyEncodingError,
    TimeoutClaimError,
    TranscriptError,
)
from sccp.protocol.clocks import (
    independent_witness_keys,
    move_payload,
    time_control_for,
    validate_time_control,
    verify_checkpoint_signatures,
    verify_move_signature,
    verify_receipt_signatures,
)
from sccp.protocol.commitments import clock_root
from sccp.protocol.models import (
    ClockEvidence,
    FlagReceipt,
    MatchCertificate,
    MoveReceipt,
    SignedMove,
    TimeoutClaim,
    Transaction,
)
from sccp.protocol.transcript import verify_certificate_signatures
from sccp.serialization import Domain

CLAIM_KEYS = frozenset({"match_id", "certificate", "last_move", "clock_evidence", "public_key"})
DISPUTE_KEYS = frozenset({"claim_id", "move", "move_signature", "clock_evidence", "public_key"})
SLASH_KEYS = frozenset({"evidence", "proof_id", "public_key"})

EVIDENCE_KEYS = frozenset({"witness", "receipts"})
"""A witness-equivocation bundle: which witness, and the two receipts it signed."""


def _fail(message: str) -> NoReturn:
    raise TimeoutClaimError(message)


def _payload_object(payload: Mapping[str, object], key: str) -> Mapping[str, object]:
    value = payload.get(key)
    if not isinstance(value, Mapping):
        _fail(f"payload field {key!r} must be an object")
    return value


def _payload_text(payload: Mapping[str, object], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        _fail(f"payload field {key!r} must be non-empty text")
    return value


def parse_claim(tx: Transaction) -> TimeoutClaim:
    """Build the protocol :class:`TimeoutClaim` object from a transaction payload."""
    payload = tx.payload
    unknown = sorted(set(payload) - CLAIM_KEYS)
    if unknown:
        _fail(f"unknown timeout_claim payload fields: {unknown}")
    certificate = MatchCertificate.model_validate(_payload_object(payload, "certificate"))
    evidence = ClockEvidence.model_validate(_payload_object(payload, "clock_evidence"))
    last_move = SignedMove.model_validate(_payload_object(payload, "last_move"))
    return TimeoutClaim(
        network=tx.network,
        match_id=_payload_text(payload, "match_id"),
        certificate=certificate,
        last_move=last_move,
        clock_evidence=evidence,
    )


def _match_witnesses(state: State, certificate: MatchCertificate) -> dict[str, str]:
    """``address -> public key`` for the seats that may witness this match.

    Clock-witness duty is folded into the miner set (docs/design/NO_BOND.md §6):
    the answer is the registered witnesses unioned with the epoch's roster, minus
    the certificate's two seats. A receipt is a statement that the *opponent* ran
    out of time, so neither player can supply the quorum that proves it -- with
    the fold in place both players are always in the unfiltered set, so a claimant
    could sign its own flag receipt and settle a game it never won (audit H-03).
    The filter itself is
    :func:`sccp.protocol.clocks.independent_witness_keys`, so the chain and the
    proof verifier cannot drift apart on which seats count.
    """
    return independent_witness_keys(state.active_witnesses(certificate.epoch), certificate)


def validate_claim(state: State, tx: Transaction, height: int) -> TimeoutClaimRecord:  # noqa: C901  complexity 24
    """Validate a ``timeout_claim`` and return the record it would create."""
    params = state.params
    claim = parse_claim(tx)
    certificate = claim.certificate

    if certificate.network != state.network or claim.network != state.network:
        _fail("timeout claim and certificate must name this network")
    if certificate.match_id != claim.match_id:
        _fail("timeout claim does not match its certificate's match id")
    if tx.sender not in (certificate.white, certificate.black):
        _fail(f"{tx.sender} is not a seat of match {claim.match_id}")
    try:
        # A timeout claim can name a chain-registered token, whose clock the
        # built-in registry does not know. State carries both.
        variant_params = state.variant(certificate.variant)
        validate_time_control(
            certificate.time_control,
            max_plies=params.max_plies,
            required=time_control_for(variant_params),
        )
    except (ClockError, ConfigError) as exc:
        _fail(f"timeout claim certificate has an invalid clock: {exc}")

    public_keys = state.public_keys()
    try:
        verify_certificate_signatures(certificate, public_keys)
        verify_move_signature(claim.last_move, certificate=certificate, public_keys=public_keys)
    except (TranscriptError, ValueError) as exc:
        _fail(f"timeout claim evidence is invalid: {exc}")

    final = claim.clock_evidence.final
    if final.match_id != certificate.match_id:
        _fail("flag receipt does not belong to the claim's match")
    if final.seat == certificate.white:
        flagged = "white"
    elif final.seat == certificate.black:
        flagged = "black"
    else:
        _fail("flag receipt does not name a seat of this certificate")
    # Both are addresses: the claimant is the seat that signed ``last_move``, so a
    # receipt naming that same seat describes its own clock, not a flag against it.
    if final.seat == claim.last_move.seat:
        _fail("a seat cannot flag itself")
    if claim.last_move.seat != tx.sender:
        _fail(f"the claim's last move must be signed by the claimant {tx.sender}")
    if final.ply != claim.last_move.ply + 1:
        _fail(
            f"flag receipt is for ply {final.ply}, expected {claim.last_move.ply + 1} "
            "right after the claimant's last move"
        )
    if claim.clock_evidence.time_control != certificate.time_control:
        _fail("clock evidence time control does not match the certificate")
    accused_ms = final.white_ms if flagged == "white" else final.black_ms
    claimant_ms = final.black_ms if flagged == "white" else final.white_ms
    if accused_ms != 0:
        _fail(f"the flagged seat still has {accused_ms} ms on its clock")
    if claimant_ms <= 0:
        _fail("the claimant's clock is also zero, so nobody flagged")

    try:
        verify_receipt_signatures(
            final,
            network=state.network,
            public_keys=_match_witnesses(state, certificate),
            quorum=params.clock_witness_quorum,
        )
    except ClockError as exc:
        _fail(f"flag receipt fails witness verification: {exc}")

    # The per-ply receipts are Ed25519, so the hybrid checkpoint is what makes
    # the flag quantum-resistant: it commits to the window plus the flag and is
    # signed by the same witness quorum (PROTOCOL.md section 8.5).
    checkpoint = claim.clock_evidence.checkpoint
    if checkpoint.kind != "clock":
        _fail(f"clock evidence checkpoint kind is {checkpoint.kind!r}, expected 'clock'")
    if checkpoint.network != state.network or checkpoint.match_id != certificate.match_id:
        _fail("clock evidence checkpoint is for another network or match")
    if checkpoint.ply != final.ply:
        _fail("clock evidence checkpoint does not commit to the flag's ply")
    if checkpoint.root != clock_root(state.network, claim.clock_evidence.receipts, final):
        _fail("clock evidence checkpoint does not cover the receipts and flag")
    try:
        verify_checkpoint_signatures(
            checkpoint,
            public_keys=_match_witnesses(state, certificate),
            quorum=params.clock_witness_quorum,
        )
    except ClockError as exc:
        _fail(f"flag receipt fails checkpoint verification: {exc}")

    for existing in state.timeout_claims.values():
        if existing.open and existing.match_id == claim.match_id:
            _fail(f"match {claim.match_id} already has an open timeout claim")

    from sccp.chain.tx import _require_balance, txid

    _require_balance(state, tx.sender, tx.fee, "the timeout claim fee")

    # The flagged seat is the one that ran out of time on its turn, and it is the
    # only seat that could answer with a later move: it is the accused.
    accused = final.seat
    return TimeoutClaimRecord(
        claim_id=txid(tx),
        claimant=tx.sender,
        accused=accused,
        match_id=claim.match_id,
        opened_height=height,
        deadline_height=height + params.timeout_dispute_window,
        certificate=certificate,
        clock_evidence=claim.clock_evidence,
        last_move=claim.last_move,
    )


def validate_dispute(state: State, tx: Transaction, height: int) -> TimeoutClaimRecord:
    """Validate a ``timeout_dispute`` and return the claim it cancels."""
    unknown = sorted(set(tx.payload) - DISPUTE_KEYS)
    if unknown:
        _fail(f"unknown timeout_dispute payload fields: {unknown}")
    claim_id = _payload_text(tx.payload, "claim_id")
    record = state.timeout_claims.get(claim_id)
    if record is None:
        _fail(f"no timeout claim {claim_id}")
    if not record.open:
        _fail(f"timeout claim {claim_id} is already resolved")
    if tx.sender != record.accused:
        _fail(f"only the accused seat {record.accused} may dispute claim {claim_id}")
    if height > record.deadline_height:
        _fail(
            f"the dispute window for claim {claim_id} closed at height "
            f"{record.deadline_height}; this block is {height}"
        )
    move = SignedMove.model_validate(_payload_object(tx.payload, "move"))
    signature = _payload_text(tx.payload, "move_signature")
    if move.match_id != record.match_id:
        _fail("the dispute move belongs to a different match")
    if move.seat != tx.sender:
        _fail("the dispute move must be signed by the accused seat")
    if move.ply <= record.last_move.ply:
        _fail(
            f"the dispute move is ply {move.ply}, which is not after the claimed last move "
            f"{record.last_move.ply}"
        )
    key = state.public_keys().get(tx.sender)
    if key is None:
        _fail(f"no registered public key for {tx.sender}")
    try:
        raw_signature = bytes.fromhex(signature)
    except ValueError:
        _fail("dispute move signature is not valid hex")
    try:
        ed25519_key = ed25519_public_key(key)
    except KeyEncodingError as exc:
        _fail(f"registered key for {move.seat} is malformed: {exc}")
    if not verify_domain(ed25519_key, Domain.MOVE, move_payload(move), raw_signature):
        _fail("dispute move signature does not verify")
    return record


def apply_dispute(state: State, tx: Transaction, height: int) -> None:
    """Record a dispute, which cancels the claim."""
    record = validate_dispute(state, tx, height)
    record.disputed_height = height


def finalise_claim(state: State, claim_id: str, height: int) -> TimeoutClaimRecord:
    """Finalise a claim whose dispute window closed without an answer.

    Marks the claim finalised; a claim holds no bond, so there is nothing to
    return.
    """
    record = state.timeout_claims.get(claim_id)
    if record is None:
        _fail(f"no timeout claim {claim_id} to finalise")
    if record.disputed_height is not None:
        _fail(f"timeout claim {claim_id} was disputed and cannot finalise")
    if record.finalised_height is not None:
        return record
    if height <= record.deadline_height:
        _fail(
            f"timeout claim {claim_id} can only finalise after height "
            f"{record.deadline_height}; this block is {height}"
        )
    record.finalised_height = height
    return record


def _receipt_from_payload(value: object) -> MoveReceipt | FlagReceipt:
    if not isinstance(value, Mapping):
        _fail("each slash-evidence receipt must be an object")
    kind = value.get("kind")
    try:
        if kind == "move":
            return MoveReceipt.model_validate(value)
        if kind == "flag":
            return FlagReceipt.model_validate(value)
    except ValueError as exc:
        _fail(f"malformed slash-evidence receipt: {exc}")
    _fail(f"unknown receipt kind {kind!r}")


def _receipt_identity(receipt: MoveReceipt | FlagReceipt) -> tuple[str, str, int]:
    return (receipt.match_id, receipt.kind, receipt.ply)


def validate_slash(state: State, tx: Transaction, height: int) -> tuple[str, str]:
    """Validate clock-witness equivocation evidence and return ``(address, key)``.

    Clock-witness duty is folded into the miner set, so the equivocator may be a
    dedicated witness *or* a miner whose key is on an epoch roster. Either way the
    key that must verify the two receipts is the account's registered key, and
    there is no bond to require (docs/design/NO_BOND.md §5).
    """
    unknown = sorted(set(tx.payload) - SLASH_KEYS)
    if unknown:
        _fail(f"unknown slash_evidence payload fields: {unknown}")
    if "proof_id" in tx.payload:
        _fail("proof equivocation is not a timeout rule; slash_evidence covers clock witnesses")
    evidence = _payload_object(tx.payload, "evidence")
    extra = sorted(set(evidence) - EVIDENCE_KEYS)
    if extra:
        _fail(f"unknown slash-evidence fields: {extra}")
    witness_address = _payload_text(evidence, "witness")
    receipts_raw = evidence.get("receipts")
    if not isinstance(receipts_raw, list) or len(receipts_raw) != 2:
        _fail("slash evidence needs exactly two receipts")
    first = _receipt_from_payload(receipts_raw[0])
    second = _receipt_from_payload(receipts_raw[1])
    record = state.witnesses.get(witness_address)
    account = state.accounts.get(witness_address)
    public_key = None
    if record is not None and record.public_key:
        public_key = record.public_key
    elif account is not None and account.public_key:
        public_key = account.public_key
    if public_key is None:
        _fail(f"{witness_address} is not a registered clock witness")
    if _receipt_identity(first) != _receipt_identity(second):
        _fail("equivocation needs two receipts for the same match, kind and ply")
    if first == second:
        _fail("the two receipts are identical, which proves nothing")
    try:
        for receipt in (first, second):
            verify_receipt_signatures(
                receipt,
                network=state.network,
                public_keys={witness_address: public_key},
                quorum=1,
            )
    except ClockError as exc:
        _fail(f"slash evidence fails witness verification: {exc}")
    return witness_address, public_key


def apply_slash(state: State, tx: Transaction, height: int) -> None:
    """Punish an equivocating clock witness.

    There is no bond to burn (docs/design/NO_BOND.md §5): the seat forfeits its
    unvested coinbase earnings, its finality weight (``miner_stats.wins``) resets
    to zero, and it is banned for ``ban_blocks``. "Its unvested earnings" means
    *both* coinbase ledgers -- the native subsidy and any variant coinbase the
    seat has mined but not yet vested -- so a slashed witness cannot keep a token
    queue that vests while it sits out the ban (audit M-08).
    """
    address, _key = validate_slash(state, tx, height)
    forfeit_pending_rewards(state, address)
    account = state.ensure(address)
    stats = state.miner_stats.get(address)
    if stats is not None:
        stats.wins = 0
    account.banned_until = max(account.banned_until, height + state.params.ban_blocks)
    state.witnesses.pop(address, None)


__all__ = [
    "CLAIM_KEYS",
    "DISPUTE_KEYS",
    "EVIDENCE_KEYS",
    "SLASH_KEYS",
    "apply_dispute",
    "apply_slash",
    "finalise_claim",
    "parse_claim",
    "validate_claim",
    "validate_dispute",
    "validate_slash",
]
