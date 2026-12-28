"""Timeout claims, disputes, answers and witness slashing (plan 5.4 and 5.7.1).

A losing seat can always stall, so a flag must be settleable without the stalling
seat's cooperation. The mechanism is a claim whose *claim* is capital-free, while
an optional dispute carries a slashable bond:

1. the winner opens ``timeout_claim`` with the certificate, its last signed move
   and the witness-signed flag bundle at zero -- no bond;
2. the accused may answer with ``timeout_dispute`` before the deadline by
   producing its signed move at the very next ply, a witness-signed
   :class:`~sccp.protocol.models.MoveReceipt` for that move and a hybrid
   ``StreamCheckpoint`` over the receipt. The move is only plausible if a witness
   quorum attests that the relay accepted it. Posting the dispute locks
   ``timeout_dispute_bond``;
3. the claimant may rebut with ``timeout_answer`` carrying flag evidence at the
   same ply whose witness-signed ``received_at_ms`` is no later than the disputed
   move receipt's. A flag receipt at or before the move receipt means the game
   flagged before the move was received, so the move was never accepted: the
   dispute is baseless, its bond is burned and the claim is restored;
4. if the dispute is not answered by its deadline, the dispute stands, the bond
   is returned and the claim can never finalise. One claim attempt per match is
   allowed, so the claimant cannot re-open it.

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
from sccp.errors import (
    ClockError,
    ConfigError,
    StateError,
    TimeoutClaimError,
    TranscriptError,
)
from sccp.protocol.clocks import (
    independent_witness_keys,
    time_control_for,
    validate_time_control,
    verify_checkpoint_signatures,
    verify_move_signature,
    verify_receipt_signatures,
)
from sccp.protocol.commitments import clock_root, receipt_root
from sccp.protocol.models import (
    ClockEvidence,
    FlagReceipt,
    MatchCertificate,
    MoveReceipt,
    SignedMove,
    StreamCheckpoint,
    TimeoutClaim,
    Transaction,
    TxType,
)
from sccp.protocol.transcript import verify_certificate_signatures

CLAIM_KEYS = frozenset({"match_id", "certificate", "last_move", "clock_evidence", "public_key"})
DISPUTE_KEYS = frozenset(
    {"claim_id", "move", "move_signature", "receipt", "checkpoint", "public_key"}
)
ANSWER_KEYS = frozenset({"claim_id", "clock_evidence", "public_key"})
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


def _validate_flag_evidence(
    state: State,
    certificate: MatchCertificate,
    evidence: ClockEvidence,
    *,
    last_move: SignedMove,
) -> str:
    """Verify a flag bundle against ``certificate`` and ``last_move``.

    Returns the flagged seat's address. Both ``timeout_claim`` and the
    claimant's ``timeout_answer`` use this one verifier, so a claim and its
    answer cannot drift apart on what makes a flag receipt valid.
    """
    params = state.params
    final = evidence.final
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
    if final.seat == last_move.seat:
        _fail("a seat cannot flag itself")
    if final.ply != last_move.ply + 1:
        _fail(
            f"flag receipt is for ply {final.ply}, expected {last_move.ply + 1} "
            "right after the claimant's last move"
        )
    if evidence.time_control != certificate.time_control:
        _fail("clock evidence time control does not match the certificate")
    accused_ms = final.white_ms if flagged == "white" else final.black_ms
    claimant_ms = final.black_ms if flagged == "white" else final.white_ms
    if accused_ms != 0:
        _fail(f"the flagged seat still has {accused_ms} ms on its clock")
    if claimant_ms <= 0:
        _fail("the claimant's clock is also zero, so nobody flagged")

    witnesses = _match_witnesses(state, certificate)
    try:
        verify_receipt_signatures(
            final,
            network=state.network,
            public_keys=witnesses,
            quorum=params.clock_witness_quorum,
        )
    except ClockError as exc:
        _fail(f"flag receipt fails witness verification: {exc}")

    # The per-ply receipts are Ed25519, so the hybrid checkpoint is what makes
    # the flag quantum-resistant: it commits to the window plus the flag and is
    # signed by the same witness quorum (PROTOCOL.md section 8.5).
    checkpoint = evidence.checkpoint
    if checkpoint.kind != "clock":
        _fail(f"clock evidence checkpoint kind is {checkpoint.kind!r}, expected 'clock'")
    if checkpoint.network != state.network or checkpoint.match_id != certificate.match_id:
        _fail("clock evidence checkpoint is for another network or match")
    if checkpoint.ply != final.ply:
        _fail("clock evidence checkpoint does not commit to the flag's ply")
    if checkpoint.root != clock_root(state.network, evidence.receipts, final):
        _fail("clock evidence checkpoint does not cover the receipts and flag")
    try:
        verify_checkpoint_signatures(
            checkpoint,
            public_keys=witnesses,
            quorum=params.clock_witness_quorum,
        )
    except ClockError as exc:
        _fail(f"flag receipt fails checkpoint verification: {exc}")
    return final.seat


def _validate_certificate_clock(state: State, certificate: MatchCertificate) -> None:
    """Check the certificate's clock against the token's declared control."""
    try:
        # A timeout claim can name a chain-registered token, whose clock the
        # built-in registry does not know. State carries both.
        variant_params = state.variant(certificate.variant)
        validate_time_control(
            certificate.time_control,
            max_plies=state.params.max_plies,
            required=time_control_for(variant_params),
        )
    except (ClockError, ConfigError) as exc:
        _fail(f"timeout claim certificate has an invalid clock: {exc}")


def validate_claim(
    state: State, tx: Transaction, height: int, *, check_balance: bool = True
) -> TimeoutClaimRecord:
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
    _validate_certificate_clock(state, certificate)

    public_keys = state.public_keys()
    try:
        verify_certificate_signatures(certificate, public_keys)
        verify_move_signature(claim.last_move, certificate=certificate, public_keys=public_keys)
    except (TranscriptError, ClockError, ValueError) as exc:
        _fail(f"timeout claim evidence is invalid: {exc}")
    if claim.last_move.seat != tx.sender:
        _fail(f"the claim's last move must be signed by the claimant {tx.sender}")

    accused = _validate_flag_evidence(
        state, certificate, claim.clock_evidence, last_move=claim.last_move
    )

    # One attempt per match, forever: a resolved or disputed claim is pruned
    # after its settlement horizon, so the durable attempt marker is checked too.
    if claim.match_id in state.timeout_claim_attempts or any(
        existing.match_id == claim.match_id for existing in state.timeout_claims.values()
    ):
        _fail(f"match {claim.match_id} already has a timeout claim")

    from sccp.chain.tx import _require_balance, txid

    if check_balance:
        _require_balance(state, tx.sender, tx.fee, "the timeout claim fee")

    # The flagged seat is the one that ran out of time on its turn, and it is the
    # only seat that could answer with a later move: it is the accused.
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


def _validate_dispute(  # noqa: C901  complexity 26
    state: State, tx: Transaction, height: int, *, check_balance: bool = True
) -> tuple[TimeoutClaimRecord, SignedMove, MoveReceipt, StreamCheckpoint]:
    """Validate a ``timeout_dispute`` and return the claim plus its evidence."""
    params = state.params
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

    try:
        move = SignedMove.model_validate(_payload_object(tx.payload, "move"))
        receipt = MoveReceipt.model_validate(_payload_object(tx.payload, "receipt"))
        checkpoint = StreamCheckpoint.model_validate(_payload_object(tx.payload, "checkpoint"))
    except ValueError as exc:
        _fail(f"malformed timeout dispute evidence: {exc}")
    signature = _payload_text(tx.payload, "move_signature")
    if move.seat != tx.sender:
        _fail("the dispute move must be signed by the accused seat")
    if move.network != state.network or move.match_id != record.match_id:
        _fail("the dispute move belongs to a different match")
    if move.ply <= record.last_move.ply:
        _fail(
            f"the dispute move is ply {move.ply}, which is not after the claimed last move "
            f"{record.last_move.ply}"
        )
    if move.ply != record.last_move.ply + 1:
        _fail(
            f"the dispute move is ply {move.ply}, expected the next ply {record.last_move.ply + 1}"
        )
    if move.ply >= params.max_plies:
        _fail(f"the dispute move is ply {move.ply}, above max_plies={params.max_plies}")
    try:
        bytes.fromhex(signature)
    except ValueError:
        _fail("dispute move signature is not valid hex")
    if move.signature != signature:
        _fail("dispute move signature does not verify")
    try:
        verify_move_signature(move, certificate=record.certificate, public_keys=state.public_keys())
    except ClockError as exc:
        _fail(f"dispute move does not verify: {exc}")

    if receipt.match_id != record.match_id:
        _fail("the dispute receipt belongs to a different match")
    if receipt.ply != move.ply:
        _fail(f"the dispute receipt is for ply {receipt.ply}, expected {move.ply}")
    if receipt.seat != move.seat:
        _fail("the dispute receipt names a different seat than the move")
    if receipt.san != move.san:
        _fail("the dispute receipt SAN does not match the move")
    witnesses = _match_witnesses(state, record.certificate)
    try:
        verify_receipt_signatures(
            receipt,
            network=state.network,
            public_keys=witnesses,
            quorum=params.clock_witness_quorum,
        )
    except ClockError as exc:
        _fail(f"dispute receipt fails witness verification: {exc}")

    if checkpoint.kind != "receipt":
        _fail(f"dispute checkpoint kind is {checkpoint.kind!r}, expected 'receipt'")
    if checkpoint.network != state.network or checkpoint.match_id != record.match_id:
        _fail("dispute checkpoint is for another network or match")
    if checkpoint.ply != receipt.ply:
        _fail("dispute checkpoint does not commit to the receipt's ply")
    if checkpoint.root != receipt_root(state.network, receipt):
        _fail("dispute checkpoint does not cover the receipt")
    try:
        verify_checkpoint_signatures(
            checkpoint,
            public_keys=witnesses,
            quorum=params.clock_witness_quorum,
        )
    except ClockError as exc:
        _fail(f"dispute receipt fails checkpoint verification: {exc}")

    if check_balance:
        from sccp.chain.tx import _require_balance

        _require_balance(
            state,
            tx.sender,
            params.timeout_dispute_bond + tx.fee,
            "the timeout dispute bond and fee",
        )
    return record, move, receipt, checkpoint


def validate_dispute(state: State, tx: Transaction, height: int) -> TimeoutClaimRecord:
    """Validate a ``timeout_dispute`` and return the claim it cancels."""
    return _validate_dispute(state, tx, height)[0]


def apply_dispute(state: State, tx: Transaction, height: int) -> None:
    """Record a dispute, lock its bond and cancel the claim."""
    # ``apply_transaction`` has already debited ``tx.fee``; the bond is the
    # remaining debit, so the structural check is repeated without re-requiring
    # the fee against the post-fee balance.
    record, move, receipt, checkpoint = _validate_dispute(state, tx, height, check_balance=False)
    bond = state.params.timeout_dispute_bond
    account = state.ensure(tx.sender)
    if account.balance < bond:
        raise StateError(
            f"{tx.sender} cannot cover the {bond}-unit timeout dispute bond; "
            "the transaction should not have been applied"
        )
    account.balance -= bond
    record.disputed_height = height
    record.dispute_deadline_height = height + state.params.timeout_dispute_window
    record.dispute_bond = bond
    record.dispute_move = move
    record.dispute_receipt = receipt
    record.dispute_checkpoint = checkpoint


def validate_answer(state: State, tx: Transaction, height: int) -> TimeoutClaimRecord:
    """Validate a claimant's ``timeout_answer`` to a pending dispute."""
    params = state.params
    unknown = sorted(set(tx.payload) - ANSWER_KEYS)
    if unknown:
        _fail(f"unknown timeout_answer payload fields: {unknown}")
    claim_id = _payload_text(tx.payload, "claim_id")
    record = state.timeout_claims.get(claim_id)
    if record is None:
        _fail(f"no timeout claim {claim_id}")
    if tx.sender != record.claimant:
        _fail(f"only the claimant seat {record.claimant} may answer claim {claim_id}")
    if record.disputed_height is None:
        _fail(f"timeout claim {claim_id} has no dispute to answer")
    if record.dispute_answered_height is not None:
        _fail(f"timeout claim {claim_id} dispute was already answered")
    if record.finalised_height is not None:
        _fail(f"timeout claim {claim_id} is already resolved")
    deadline = record.dispute_deadline_height
    if deadline is None:
        deadline = record.disputed_height + params.timeout_dispute_window
    if height > deadline:
        _fail(
            f"the answer window for claim {claim_id} closed at height "
            f"{deadline}; this block is {height}"
        )
    if record.dispute_receipt is None:
        _fail(f"timeout claim {claim_id} has no dispute receipt")
    try:
        evidence = ClockEvidence.model_validate(_payload_object(tx.payload, "clock_evidence"))
    except ValueError as exc:
        _fail(f"malformed timeout answer evidence: {exc}")
    flagged = _validate_flag_evidence(
        state, record.certificate, evidence, last_move=record.last_move
    )
    if flagged != record.accused:
        _fail("the answer's flag receipt does not name the disputed seat")
    if evidence.final.ply != record.dispute_receipt.ply:
        _fail(
            f"the answer's flag receipt is for ply {evidence.final.ply}, expected "
            f"{record.dispute_receipt.ply}"
        )
    # A flag receipt at or before the move receipt means the game was already
    # flagged when the move arrived, so the move was not accepted. A flag receipt
    # after the move receipt cannot prove a negative and the dispute stands.
    if evidence.final.received_at_ms > record.dispute_receipt.received_at_ms:
        _fail(
            "the flag receipt does not prove the disputed move was not accepted: "
            "it arrived after the move receipt"
        )
    return record


def apply_answer(state: State, tx: Transaction, height: int) -> None:
    """Accept the claimant's rebuttal, burn the baseless dispute bond and restore the claim."""
    record = validate_answer(state, tx, height)
    record.dispute_answered_height = height
    bond = record.dispute_bond
    if bond > 0:
        record.dispute_bond = 0
        state.burned += bond


def validate_timeout_transaction(state: State, tx: Transaction, height: int) -> None:
    """Dispatch validation for the three timeout transaction types."""
    if tx.type is TxType.TIMEOUT_CLAIM:
        validate_claim(state, tx, height)
    elif tx.type is TxType.TIMEOUT_DISPUTE:
        validate_dispute(state, tx, height)
    elif tx.type is TxType.TIMEOUT_ANSWER:
        validate_answer(state, tx, height)
    else:  # pragma: no cover - the ledger only routes timeout types here
        _fail(f"unsupported timeout transaction type {tx.type!r}")


def apply_timeout_transaction(state: State, tx: Transaction, height: int) -> None:
    """Apply a claim, dispute or answer and record the durable claim attempt."""
    if tx.type is TxType.TIMEOUT_CLAIM:
        # The fee is already debited by ``apply_transaction``; re-run the
        # structural checks without asking for a second fee balance.
        record = validate_claim(state, tx, height, check_balance=False)
        state.timeout_claims[record.claim_id] = record
        state.timeout_claim_attempts[record.match_id] = record.claim_id
    elif tx.type is TxType.TIMEOUT_DISPUTE:
        apply_dispute(state, tx, height)
    elif tx.type is TxType.TIMEOUT_ANSWER:
        apply_answer(state, tx, height)
    else:  # pragma: no cover - the ledger only routes timeout types here
        _fail(f"unsupported timeout transaction type {tx.type!r}")


def release_dispute_bonds(state: State, height: int) -> int:
    """Refund bonds of disputes that stood unanswered past their answer window.

    Runs deterministically at the start of every block, like the other retention
    sweeps, so every node returns the same bond at the same height.
    """
    refunded = 0
    for record in state.timeout_claims.values():
        if record.dispute_bond <= 0 or not record.dispute_pending:
            continue
        if record.disputed_height is None:
            continue
        deadline = record.dispute_deadline_height
        if deadline is None:
            deadline = record.disputed_height + state.params.timeout_dispute_window
        if height <= deadline:
            continue
        state.ensure(record.accused).balance += record.dispute_bond
        refunded += record.dispute_bond
        record.dispute_bond = 0
    return refunded


def finalise_claim(state: State, claim_id: str, height: int) -> TimeoutClaimRecord:
    """Finalise a claim whose dispute window closed without an answer.

    Marks the claim finalised; a claim holds no bond, so there is nothing to
    return. A disputed claim can finalise only after a successful
    ``timeout_answer`` proved the dispute baseless.
    """
    record = state.timeout_claims.get(claim_id)
    if record is None:
        _fail(f"no timeout claim {claim_id} to finalise")
    if record.disputed_without_answer:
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
    unvested coinbase earnings, its finality weight (``miner_stats.wins`` less the
    token wins that never carried weight) resets to zero, and it is banned for
    ``ban_blocks``. "Its unvested earnings" means *both* coinbase ledgers -- the
    native subsidy and any variant coinbase the seat has mined but not yet vested
    -- so a slashed witness cannot keep a token queue that vests while it sits
    out the ban (audit M-08).
    """
    address, _key = validate_slash(state, tx, height)
    forfeit_pending_rewards(state, address)
    account = state.ensure(address)
    stats = state.miner_stats.get(address)
    if stats is not None:
        stats.wins = 0
        stats.token_wins = 0
    account.banned_until = max(account.banned_until, height + state.params.ban_blocks)
    state.witnesses.pop(address, None)


__all__ = [
    "ANSWER_KEYS",
    "CLAIM_KEYS",
    "DISPUTE_KEYS",
    "EVIDENCE_KEYS",
    "SLASH_KEYS",
    "apply_answer",
    "apply_dispute",
    "apply_slash",
    "apply_timeout_transaction",
    "finalise_claim",
    "parse_claim",
    "release_dispute_bonds",
    "validate_answer",
    "validate_claim",
    "validate_dispute",
    "validate_slash",
    "validate_timeout_transaction",
]
