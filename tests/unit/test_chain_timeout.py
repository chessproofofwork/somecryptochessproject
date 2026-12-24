"""Timeout claims, disputes, finalisation and witness slashing (plan 5.7.1)."""

from __future__ import annotations

from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any, cast

import pytest

from sccp.chain import retention, timeout
from sccp.chain.block import apply_block_body
from sccp.chain.mempool import Mempool
from sccp.chain.state import State, WitnessRecord, epoch_end_height
from sccp.chain.tx import apply_transaction, sign_transaction, txid, validate_transaction
from sccp.config import DEVNET, NetworkParams
from sccp.errors import StateError, TimeoutClaimError, TxValidationError
from sccp.protocol.clocks import (
    FIXED_TIME_CONTROL,
    build_clock_evidence,
    build_receipt_checkpoint,
    move_payload,
    sign_move,
    sign_receipt,
)
from sccp.protocol.models import (
    ClockEvidence,
    FlagReceipt,
    MoveReceipt,
    SignedMove,
    TimeControl,
    Transaction,
    TxType,
)

COINS = 100_000_000
HEIGHT = 10


@pytest.fixture()
def timeout_state(protocol_params: NetworkParams, protocol_accounts: Mapping[str, Any]) -> State:
    """A ledger with the two seats and one standing clock witness (Carol)."""
    state = State(params=protocol_params, height=HEIGHT, timestamps=[1_700_000_000])
    for account in protocol_accounts.values():
        entry = state.ensure(account.address)
        entry.public_key = account.keypair.public_key_hex
        entry.balance = 100 * COINS
    carol = protocol_accounts["carol"].address
    state.witnesses[carol] = WitnessRecord(
        public_key=protocol_accounts["carol"].keypair.public_key_hex,
        registered_at_height=0,
    )
    return state


def test_active_witnesses_are_standing_and_need_no_bond(timeout_state: State) -> None:
    """A witness is standing: active at any epoch after the one it registered in.

    Standing means no expiry, not that a seat counts for every epoch: a seat must
    already be in the ledger when the epoch opens, so a registration at height 0
    counts for epoch 0 (genesis precedes it) and for every later epoch, while the
    epoch of the registration's own block is the last one it cannot serve.
    """
    address = next(iter(timeout_state.witnesses))
    assert set(timeout_state.active_witnesses(0)) == {address}
    assert set(timeout_state.active_witnesses(1_000_000)) == {address}
    timeout_state.witnesses[address] = WitnessRecord(
        public_key=timeout_state.witnesses[address].public_key,
        registered_at_height=HEIGHT,
    )
    assert address not in timeout_state.active_witnesses(timeout_state.current_epoch())
    assert address in timeout_state.active_witnesses(timeout_state.current_epoch() + 1)


def _owner(match: Any, address: str) -> str:
    """The account name behind a seat address (the pairing decides who is white)."""
    owners: dict[str, Any] = match.accounts
    for name, account in owners.items():
        if account.address == address:
            return name
    raise AssertionError(f"{address} is not one of the fixture's accounts")


def _last_move(match: Any) -> SignedMove:
    """The claimant's (white's) final move, signed by the seat that played it."""
    certificate = match.certificate
    message = sign_move(
        SignedMove(
            network=certificate.network,
            match_id=certificate.match_id,
            seat=certificate.white,
            ply=len(certificate.opening.moves),
            san="Qh5",
            signature="00" * 64,
        ),
        match.accounts[_owner(match, certificate.white)].keypair,
    )
    return SignedMove.model_validate(move_payload(message) | {"signature": message.signature})


def _flag_evidence(
    match: Any, *, accused_ms: int = 0, ply_offset: int = 0, signer: str = "carol"
) -> ClockEvidence:
    """A flag receipt for black, the seat that is not the claimant."""
    certificate = match.certificate
    receipt = sign_receipt(
        FlagReceipt(
            match_id=certificate.match_id,
            ply=len(certificate.opening.moves) + 1 + ply_offset,
            seat=certificate.black,
            received_at_ms=1_000_000,
            white_ms=1_500_000,
            black_ms=accused_ms,
        ),
        match.accounts[signer].keypair,
        network=certificate.network,
    )
    carol = match.accounts[signer]
    return build_clock_evidence(
        network=certificate.network,
        time_control=FIXED_TIME_CONTROL,
        receipts=(),
        final=receipt,
        signers=((carol.address, carol.keypair),),
    )


def _claim_tx(
    match: Any,
    *,
    evidence: ClockEvidence,
    claimant: str | None = None,
    last_move: SignedMove | None = None,
    nonce: int = 0,
) -> Transaction:
    certificate = match.certificate
    account = match.accounts[claimant or _owner(match, certificate.white)]
    move = last_move or _last_move(match)
    tx = Transaction(
        network=certificate.network,
        type=TxType.TIMEOUT_CLAIM,
        sender=account.address,
        nonce=nonce,
        fee=DEVNET.min_fee,
        payload={
            "match_id": certificate.match_id,
            "certificate": certificate.model_dump(mode="json", by_alias=True),
            "last_move": move_payload(move) | {"signature": move.signature},
            "clock_evidence": evidence.model_dump(mode="json", by_alias=True),
            "public_key": account.keypair.public_key_hex,
        },
    )
    return sign_transaction(account.keypair, tx)


def test_a_valid_claim_opens_a_record(signed_match: Any, timeout_state: State) -> None:
    evidence = _flag_evidence(signed_match)
    tx = _claim_tx(signed_match, evidence=evidence)
    validate_transaction(tx, timeout_state.params, timeout_state, height=HEIGHT)
    apply_transaction(timeout_state, tx, height=HEIGHT)

    record = timeout_state.timeout_claims[txid(tx)]
    certificate = signed_match.certificate
    assert record.claimant == certificate.white
    assert record.accused == certificate.black
    assert record.match_id == certificate.match_id
    assert record.opened_height == HEIGHT
    assert record.deadline_height == HEIGHT + DEVNET.timeout_dispute_window
    assert record.open is True
    account = timeout_state.account(certificate.white)
    assert account.balance == 100 * COINS - DEVNET.min_fee
    assert account.nonce == 1


def test_a_claim_costs_only_its_fee_and_must_come_from_a_seat(
    signed_match: Any, timeout_state: State
) -> None:
    """A claim is gated by its fee and witness quorum, not by a bond (NO_BOND §6)."""
    tx = _claim_tx(signed_match, evidence=_flag_evidence(signed_match))
    record = timeout.validate_claim(timeout_state, tx, HEIGHT)
    assert record.open is True

    outsider = _claim_tx(signed_match, evidence=_flag_evidence(signed_match), claimant="carol")
    with pytest.raises(TimeoutClaimError, match="not a seat"):
        timeout.validate_claim(timeout_state, outsider, HEIGHT)


def test_a_claim_needs_a_zero_clock_and_the_next_ply(
    signed_match: Any, timeout_state: State
) -> None:
    alive = _claim_tx(signed_match, evidence=_flag_evidence(signed_match, accused_ms=1_000))
    with pytest.raises(TimeoutClaimError, match="still has 1000 ms"):
        timeout.validate_claim(timeout_state, alive, HEIGHT)

    late = _claim_tx(signed_match, evidence=_flag_evidence(signed_match, ply_offset=1))
    with pytest.raises(TimeoutClaimError, match="expected"):
        timeout.validate_claim(timeout_state, late, HEIGHT)


def test_a_claim_needs_a_registered_witness_signature(
    signed_match: Any, timeout_state: State
) -> None:
    forged = _claim_tx(signed_match, evidence=_flag_evidence(signed_match, signer="alice"))
    with pytest.raises(TimeoutClaimError, match="witness verification"):
        timeout.validate_claim(timeout_state, forged, HEIGHT)


def test_one_claim_attempt_per_match(signed_match: Any, timeout_state: State) -> None:
    first = _claim_tx(signed_match, evidence=_flag_evidence(signed_match))
    validate_transaction(first, timeout_state.params, timeout_state, height=HEIGHT)
    apply_transaction(timeout_state, first, height=HEIGHT)

    second = _claim_tx(signed_match, evidence=_flag_evidence(signed_match), nonce=1)
    with pytest.raises(TimeoutClaimError, match="already has a timeout claim"):
        timeout.validate_claim(timeout_state, second, HEIGHT)

    # A dispute does not reset the attempt: the record stays, and the durable
    # marker survives even after pruning removes it.
    record = timeout_state.timeout_claims[txid(first)]
    record.disputed_height = HEIGHT + 1
    record.dispute_bond = 0
    del timeout_state.timeout_claims[record.claim_id]
    with pytest.raises(TimeoutClaimError, match="already has a timeout claim"):
        timeout.validate_claim(timeout_state, second, HEIGHT)


def test_unknown_claim_fields_are_rejected(signed_match: Any) -> None:
    tx = _claim_tx(signed_match, evidence=_flag_evidence(signed_match))
    assert tx.payload is not None
    tx = tx.model_copy(update={"payload": {**tx.payload, "note": "hi"}})
    with pytest.raises(TimeoutClaimError, match="unknown timeout_claim payload fields"):
        timeout.parse_claim(tx)


def _dispute_tx(
    match: Any,
    claim_id: str,
    *,
    signer: str | None = None,
    ply: int | None = None,
    nonce: int = 0,
    signature: str | None = None,
    san: str = "Nf6",
    received_at_ms: int = 1_000_001,
    receipt_signer: str = "carol",
) -> Transaction:
    """The accused's answer: the next move plus its witness-signed receipt."""
    certificate = match.certificate
    account = match.accounts[signer or _owner(match, certificate.black)]
    move_ply = ply if ply is not None else len(certificate.opening.moves) + 1
    message = sign_move(
        SignedMove(
            network=certificate.network,
            match_id=certificate.match_id,
            seat=certificate.black,
            ply=move_ply,
            san=san,
            signature="00" * 64,
        ),
        account.keypair,
    )
    witness = match.accounts[receipt_signer]
    receipt = sign_receipt(
        MoveReceipt(
            match_id=certificate.match_id,
            ply=move_ply,
            seat=certificate.black,
            san=san,
            received_at_ms=received_at_ms,
            white_ms=1_500_000,
            black_ms=1_400_000,
        ),
        witness.keypair,
        network=certificate.network,
    )
    checkpoint = build_receipt_checkpoint(
        receipt,
        signers=((witness.address, witness.keypair),),
        network=certificate.network,
    )
    tx = Transaction(
        network=certificate.network,
        type=TxType.TIMEOUT_DISPUTE,
        sender=account.address,
        nonce=nonce,
        fee=DEVNET.min_fee,
        payload={
            "claim_id": claim_id,
            "move": move_payload(message) | {"signature": signature or message.signature},
            "move_signature": signature or message.signature,
            "receipt": receipt.model_dump(mode="json", by_alias=True),
            "checkpoint": checkpoint.model_dump(mode="json", by_alias=True),
            "public_key": account.keypair.public_key_hex,
        },
    )
    return sign_transaction(account.keypair, tx)


def _answer_tx(
    match: Any,
    claim_id: str,
    *,
    evidence: ClockEvidence | None = None,
    signer: str | None = None,
    nonce: int = 0,
) -> Transaction:
    """The claimant's rebuttal to a pending dispute."""
    certificate = match.certificate
    account = match.accounts[signer or _owner(match, certificate.white)]
    tx = Transaction(
        network=certificate.network,
        type=TxType.TIMEOUT_ANSWER,
        sender=account.address,
        nonce=nonce,
        fee=DEVNET.min_fee,
        payload={
            "claim_id": claim_id,
            "clock_evidence": (evidence or _flag_evidence(match)).model_dump(
                mode="json", by_alias=True
            ),
            "public_key": account.keypair.public_key_hex,
        },
    )
    return sign_transaction(account.keypair, tx)


def _receipts(match: Any, *, first_san: str = "Nf6", second_san: str = "Nc6") -> list[Any]:
    """Two conflicting move receipts, same match and ply, both signed by Carol."""
    certificate = match.certificate
    carol = match.accounts["carol"].keypair
    receipts = []
    for san in (first_san, second_san):
        receipts.append(
            sign_receipt(
                MoveReceipt(
                    match_id=certificate.match_id,
                    ply=len(certificate.opening.moves),
                    seat=certificate.black,
                    san=san,
                    received_at_ms=1_000_000,
                    white_ms=1_500_000,
                    black_ms=1_400_000,
                ),
                carol,
                network=certificate.network,
            )
        )
    return receipts


def _slash_tx(match: Any, receipts: list[Any], *, witness: str = "carol") -> Transaction:
    carol = match.accounts["carol"]
    bob = match.accounts["bob"]
    evidence = {
        "witness": carol.address if witness == "carol" else match.accounts[witness].address,
        "receipts": [receipt.model_dump(mode="json", by_alias=True) for receipt in receipts],
    }
    tx = Transaction(
        network=match.certificate.network,
        type=TxType.SLASH_EVIDENCE,
        sender=bob.address,
        nonce=0,
        fee=DEVNET.min_fee,
        payload={
            "evidence": evidence,
            "public_key": bob.keypair.public_key_hex,
        },
    )
    return sign_transaction(bob.keypair, tx)


@pytest.fixture()
def open_claim(signed_match: Any, timeout_state: State) -> tuple[State, Any, str]:
    """A state with a valid, applied timeout claim at :data:`HEIGHT`."""
    tx = _claim_tx(signed_match, evidence=_flag_evidence(signed_match))
    validate_transaction(tx, timeout_state.params, timeout_state, height=HEIGHT)
    apply_transaction(timeout_state, tx, height=HEIGHT)
    return timeout_state, signed_match, txid(tx)


def test_a_copied_claim_owns_its_lifecycle_and_shares_its_signed_payload(
    open_claim: tuple[State, Any, str],
) -> None:
    """``State.copy`` clones a claim shallowly, and that is the whole isolation it needs.

    A dispute writes ``disputed_height`` and ``dispute_bond`` on the record, which
    is why the copy cannot be the same object; the certificate, the clock evidence
    and the moves are frozen protocol models a transition replaces rather than
    edits, so sharing them is what makes the copy cheap. Deep-copying them was 118
    of the 139 ms a ``State.copy`` cost at height 1,600 on the live testnet chain,
    and every connected block pays that copy twice.
    """
    state, match, claim_id = open_claim
    record = state.timeout_claims[claim_id]
    copy = state.copy()

    cloned = copy.timeout_claims[claim_id]
    assert cloned is not record, "the copy must own the lifecycle fields"
    assert cloned.certificate is record.certificate, "the signed payload is shared"
    assert cloned.clock_evidence is record.clock_evidence

    # A dispute on the copy is the sharpest test: it writes the lifecycle fields.
    tx = _dispute_tx(match, claim_id)
    validate_transaction(tx, copy.params, copy, height=HEIGHT + 1)
    apply_transaction(copy, tx, height=HEIGHT + 1)

    assert cloned.disputed_height == HEIGHT + 1
    assert record.disputed_height is None, "the original claim was disputed by its copy"
    assert record.dispute_bond == 0
    assert record.open is True


def test_the_accused_dispute_cancels_the_claim(open_claim: tuple[State, Any, str]) -> None:
    state, match, claim_id = open_claim
    record = state.timeout_claims[claim_id]
    assert record.accused == match.certificate.black
    claimant_before = state.account(record.claimant).balance
    accused_before = state.account(record.accused).balance

    tx = _dispute_tx(match, claim_id)
    validate_transaction(tx, state.params, state, height=HEIGHT + 1)
    apply_transaction(state, tx, height=HEIGHT + 1)

    assert record.disputed_height == HEIGHT + 1
    assert record.dispute_deadline_height == HEIGHT + 1 + DEVNET.timeout_dispute_window
    assert record.dispute_bond == DEVNET.timeout_dispute_bond
    assert record.open is False
    assert state.account(record.claimant).balance == claimant_before
    assert (
        state.account(record.accused).balance
        == accused_before - DEVNET.min_fee - DEVNET.timeout_dispute_bond
    )
    with pytest.raises(TimeoutClaimError, match="was disputed"):
        timeout.finalise_claim(state, claim_id, HEIGHT + DEVNET.timeout_dispute_window + 1)


def test_an_unanswered_dispute_returns_its_bond_after_the_window(
    open_claim: tuple[State, Any, str],
) -> None:
    state, match, claim_id = open_claim
    record = state.timeout_claims[claim_id]
    tx = _dispute_tx(match, claim_id)
    apply_transaction(state, tx, height=HEIGHT + 1)
    accused_before = state.account(record.accused).balance
    deadline = record.dispute_deadline_height
    assert deadline is not None

    assert timeout.release_dispute_bonds(state, deadline) == 0
    assert record.dispute_bond == DEVNET.timeout_dispute_bond
    assert timeout.release_dispute_bonds(state, deadline + 1) == DEVNET.timeout_dispute_bond
    assert record.dispute_bond == 0
    assert state.account(record.accused).balance == accused_before + DEVNET.timeout_dispute_bond
    # An upheld dispute is still final: the claim can never settle.
    with pytest.raises(TimeoutClaimError, match="was disputed"):
        timeout.finalise_claim(state, claim_id, deadline + 2)


def test_a_block_releases_an_unanswered_dispute_bond(
    open_claim: tuple[State, Any, str],
) -> None:
    state, match, claim_id = open_claim
    record = state.timeout_claims[claim_id]
    apply_transaction(state, _dispute_tx(match, claim_id), height=HEIGHT + 1)
    deadline = record.dispute_deadline_height
    assert deadline is not None
    before = state.account(record.accused).balance

    apply_block_body(
        state,
        state.params,
        cast("Any", SimpleNamespace(height=deadline + 1)),
    )

    assert record.dispute_bond == 0
    assert state.account(record.accused).balance == before + DEVNET.timeout_dispute_bond


def test_dispute_state_and_claim_attempts_survive_a_snapshot(
    open_claim: tuple[State, Any, str],
) -> None:
    state, match, claim_id = open_claim
    apply_transaction(state, _dispute_tx(match, claim_id), height=HEIGHT + 1)
    restored = State.from_snapshot(state.params, state.snapshot())
    record = restored.timeout_claims[claim_id]

    assert restored.timeout_claim_attempts[record.match_id] == claim_id
    assert record.disputed_height == HEIGHT + 1
    assert record.dispute_deadline_height == HEIGHT + 1 + DEVNET.timeout_dispute_window
    assert record.dispute_bond == DEVNET.timeout_dispute_bond
    assert record.dispute_receipt is not None
    assert record.dispute_checkpoint is not None
    assert restored.copy().timeout_claim_attempts == restored.timeout_claim_attempts


def test_the_claimant_can_answer_a_baseless_dispute_and_slash_its_bond(
    open_claim: tuple[State, Any, str],
) -> None:
    state, match, claim_id = open_claim
    record = state.timeout_claims[claim_id]
    dispute = _dispute_tx(match, claim_id, received_at_ms=1_000_001)
    apply_transaction(state, dispute, height=HEIGHT + 1)
    accused_after_dispute = state.account(record.accused).balance
    burned_before = state.burned

    answer = _answer_tx(match, claim_id, nonce=1)
    validate_transaction(answer, state.params, state, height=HEIGHT + 2)
    apply_transaction(state, answer, height=HEIGHT + 2)

    assert record.dispute_answered_height == HEIGHT + 2
    assert record.dispute_bond == 0
    assert state.burned == burned_before + DEVNET.timeout_dispute_bond
    assert state.account(record.accused).balance == accused_after_dispute
    # The baseless dispute no longer blocks finalisation once the claim deadline
    # has passed.
    closed = timeout.finalise_claim(state, claim_id, max(record.deadline_height, HEIGHT + 2) + 1)
    assert closed.finalised_height == max(record.deadline_height, HEIGHT + 2) + 1


def test_an_answer_cannot_rebut_a_move_accepted_before_the_flag(
    open_claim: tuple[State, Any, str],
) -> None:
    state, match, claim_id = open_claim
    dispute = _dispute_tx(match, claim_id, received_at_ms=999_999)
    apply_transaction(state, dispute, height=HEIGHT + 1)

    with pytest.raises(TimeoutClaimError, match="does not prove"):
        timeout.validate_answer(state, _answer_tx(match, claim_id), HEIGHT + 2)


def test_only_the_accused_may_dispute(open_claim: tuple[State, Any, str]) -> None:
    state, match, claim_id = open_claim
    tx = _dispute_tx(match, claim_id, signer="carol")
    with pytest.raises(TimeoutClaimError, match="only the accused seat"):
        timeout.validate_dispute(state, tx, HEIGHT + 1)


def test_a_dispute_must_be_timely_and_later(open_claim: tuple[State, Any, str]) -> None:
    state, match, claim_id = open_claim
    late = HEIGHT + DEVNET.timeout_dispute_window + 1
    with pytest.raises(TimeoutClaimError, match="closed at height"):
        timeout.validate_dispute(state, _dispute_tx(match, claim_id), late)

    stale = len(match.certificate.opening.moves)
    with pytest.raises(TimeoutClaimError, match="not after the claimed last move"):
        timeout.validate_dispute(state, _dispute_tx(match, claim_id, ply=stale), HEIGHT + 1)

    future = len(match.certificate.opening.moves) + 2
    with pytest.raises(TimeoutClaimError, match="expected the next ply"):
        timeout.validate_dispute(state, _dispute_tx(match, claim_id, ply=future), HEIGHT + 1)

    forged = _dispute_tx(match, claim_id, signature="00" * 64)
    with pytest.raises(TimeoutClaimError, match="does not verify"):
        timeout.validate_dispute(state, forged, HEIGHT + 1)


def test_finalising_a_claim_marks_it_closed_after_the_window(
    open_claim: tuple[State, Any, str],
) -> None:
    state, _match, claim_id = open_claim
    record = state.timeout_claims[claim_id]
    with pytest.raises(TimeoutClaimError, match="can only finalise after height"):
        timeout.finalise_claim(state, claim_id, record.deadline_height)
    assert record.open is True

    before = state.account(record.claimant).balance
    closed = timeout.finalise_claim(state, claim_id, record.deadline_height + 1)
    assert closed.finalised_height == record.deadline_height + 1
    assert closed.open is False
    # No bond to return: finalising moves no money.
    assert state.account(record.claimant).balance == before

    again = timeout.finalise_claim(state, claim_id, record.deadline_height + 2)
    assert again.finalised_height == record.deadline_height + 1
    assert state.account(record.claimant).balance == before


def test_finalising_a_claim_takes_nothing_from_the_flagged_seat(
    open_claim: tuple[State, Any, str],
) -> None:
    """A time forfeit is a loss, not a slash (docs/design/NO_BOND.md §6).

    ``forfeit_pending_rewards`` and the ``miner_stats.wins`` reset are reachable
    only from ``slash_evidence`` and ``slash_equivocation`` -- two contradictory
    signatures at one height -- so a seat that loses on time keeps every unvested
    coinbase and every win it has banked. It loses the game and nothing else:
    ``_apply_proof`` books the loser as ``wins += 0``, and its finality weight
    ``max(finality_min_weight, wins)`` is unchanged. Repeat timeouts are therefore
    already handled by the quota the loss consumes, not by a purse penalty.
    """
    state, _match, claim_id = open_claim
    record = state.timeout_claims[claim_id]
    staller = state.account(record.accused)
    stats = state.stats(record.accused)
    stats.games = 4
    stats.wins = 3
    staller.immature = 5 * COINS
    staller.coinbase_queue.append((HEIGHT, 5 * COINS))
    staller.immature_assets["c960"] = 2 * COINS
    staller.asset_coinbase_queue.append((HEIGHT, 2 * COINS, "c960"))
    burned_before = state.burned
    claimant_before = state.account(record.claimant).balance

    closed = timeout.finalise_claim(state, claim_id, record.deadline_height + 1)

    assert closed.finalised_height == record.deadline_height + 1
    # Neither coinbase ledger is touched, so nothing is burned and nothing vests
    # early: the earnings are still there, unvested, for the seat to keep mining.
    assert staller.immature == 5 * COINS
    assert staller.coinbase_queue == [(HEIGHT, 5 * COINS)]
    assert staller.immature_assets == {"c960": 2 * COINS}
    assert staller.asset_coinbase_queue == [(HEIGHT, 2 * COINS, "c960")]
    assert state.burned == burned_before
    # Its finality weight survives: the wins it banked are still its own.
    assert (stats.wins, stats.games) == (3, 4)
    assert staller.banned_until == 0
    # And no money moves between the seats: the winner is paid by the block that
    # carries the proof, not by the staller (PROTOCOL.md 8.4, point 4).
    assert state.account(record.claimant).balance == claimant_before


def test_a_time_forfeit_proof_waits_for_its_claims_dispute_window(
    open_claim: tuple[State, Any, str],
) -> None:
    """The pool offers a proof only when a block could also finalise its claim.

    A ``time_forfeit`` proof that names a claim *is* that claim's finalisation:
    the block applies the proof, runs :func:`sccp.chain.timeout.finalise_claim`
    and refuses the whole body while the claim is still inside its dispute
    window. That window opens when the claim is made and has nothing to do with
    the proof's own epoch, so a pool that checks only the epoch keeps offering a
    proof no block can carry -- and a proof has no fee and no txid, so a builder
    cannot drop it the way it drops a refused transaction (audit H-02). Every
    miner then failed on every poll and the chain stopped: the 2026-12-06
    testnet halt at height 174.
    """
    state, match, claim_id = open_claim
    record = state.timeout_claims[claim_id]
    proof = match.proof.model_copy(
        update={
            "termination": "time_forfeit",
            "timeout_claim_id": claim_id,
            "clock_evidence": record.clock_evidence,
        }
    )
    assert proof.winner == record.claimant
    # The proof is inside its epoch window either side of the claim's deadline,
    # so only the claim's own window can hold it back.
    ended = epoch_end_height(proof.epoch, state.params)
    assert ended < record.deadline_height
    assert record.deadline_height + 1 <= ended + state.params.claim_window
    pool = Mempool(params=state.params, tip_state=state, proofs={proof.proof_id: proof})

    with pytest.raises(TimeoutClaimError, match="can only finalise after height"):
        timeout.finalise_claim(state.copy(), claim_id, record.deadline_height)
    assert pool.select_proofs(proof.winner, 1, height=record.deadline_height) == []
    assert pool.select_proofs(proof.winner, 1, height=record.deadline_height + 1) == [proof]


def test_a_proof_waiting_for_its_claim_stays_in_the_pool(
    open_claim: tuple[State, Any, str],
) -> None:
    """Waiting is not dropping: the proof the pool declined to offer is kept."""
    state, match, claim_id = open_claim
    record = state.timeout_claims[claim_id]
    proof = match.proof.model_copy(
        update={
            "termination": "time_forfeit",
            "timeout_claim_id": claim_id,
            "clock_evidence": record.clock_evidence,
        }
    )
    pool = Mempool(params=state.params, tip_state=state, proofs={proof.proof_id: proof})

    pool.reset(state)
    assert pool.has_proof(proof.proof_id)
    assert pool.select_proofs(proof.winner, 1, height=record.deadline_height + 1) == [proof]


def test_a_forfeit_proof_with_no_claim_to_finalise_is_not_offered(
    open_claim: tuple[State, Any, str],
) -> None:
    """No block can finalise a claim the state does not hold, so none is offered."""
    state, match, _claim_id = open_claim
    proof = match.proof.model_copy(
        update={"termination": "time_forfeit", "timeout_claim_id": "00" * 32}
    )
    pool = Mempool(params=state.params, tip_state=state, proofs={proof.proof_id: proof})
    ended = epoch_end_height(proof.epoch, state.params)
    assert pool.select_proofs(proof.winner, 1, height=ended + 1) == []


def test_finalising_an_unknown_claim_fails(signed_match: Any, timeout_state: State) -> None:
    with pytest.raises(TimeoutClaimError, match="no timeout claim"):
        timeout.finalise_claim(timeout_state, "00" * 32, HEIGHT + 10_000)


def test_an_equivocating_witness_forfeits_its_unvested_earnings(
    signed_match: Any, timeout_state: State
) -> None:
    address = signed_match.accounts["carol"].address
    # A slash without a bond burns what the seat has not yet vested.
    timeout_state.account(address).immature = 5 * COINS
    timeout_state.account(address).coinbase_queue.append((HEIGHT, 5 * COINS))
    # A variant coinbase is unvested earnings too, so the slash takes the token
    # ledger as well: leaving it behind let ``release_matured`` hand the seat
    # spendable tokens while it served its ban (audit M-08).
    timeout_state.account(address).immature_assets["c960"] = 5 * COINS
    timeout_state.account(address).asset_coinbase_queue.append((HEIGHT, 5 * COINS, "c960"))
    burned_before = timeout_state.burned
    tx = _slash_tx(signed_match, _receipts(signed_match))
    validate_transaction(tx, timeout_state.params, timeout_state, height=HEIGHT)
    apply_transaction(timeout_state, tx, height=HEIGHT)

    assert address not in timeout_state.witnesses
    assert timeout_state.account(address).immature == 0
    assert timeout_state.account(address).coinbase_queue == []
    assert timeout_state.account(address).immature_assets == {}
    assert timeout_state.account(address).asset_coinbase_queue == []
    assert timeout_state.account(address).banned_until == HEIGHT + DEVNET.ban_blocks
    assert timeout_state.burned == burned_before + 5 * COINS
    assert timeout_state.burned_assets == {"c960": 5 * COINS}

    # Nothing vests while the ban runs: the token queue is gone, not deferred.
    mature = HEIGHT + DEVNET.coinbase_maturity
    assert timeout_state.release_matured(mature) == 0
    assert timeout_state.account(address).assets.get("c960", 0) == 0


def test_slash_needs_two_different_receipts_from_a_registered_witness(
    signed_match: Any, timeout_state: State
) -> None:
    identical = _receipts(signed_match, first_san="Nf6", second_san="Nf6")
    with pytest.raises(TimeoutClaimError, match="identical"):
        timeout.validate_slash(timeout_state, _slash_tx(signed_match, identical), HEIGHT)

    stranger = _slash_tx(signed_match, _receipts(signed_match), witness="alice")
    # Under the bond-free fold any keyed account may witness, so a "stranger" with
    # a registered key is rejected because the receipts do not verify against it,
    # not because it is unregistered.
    with pytest.raises(TimeoutClaimError, match="witness verification"):
        timeout.validate_slash(timeout_state, stranger, HEIGHT)


def test_slash_rejects_receipts_for_different_plies(
    signed_match: Any, timeout_state: State
) -> None:
    receipts = _receipts(signed_match)
    later = receipts[1].model_copy(update={"ply": receipts[1].ply + 1})
    with pytest.raises(TimeoutClaimError, match="same match, kind and ply"):
        timeout.validate_slash(timeout_state, _slash_tx(signed_match, [receipts[0], later]), HEIGHT)


def test_slash_is_only_about_clock_witnesses_for_now(
    signed_match: Any, timeout_state: State
) -> None:
    tx = _slash_tx(signed_match, _receipts(signed_match))
    assert tx.payload is not None
    unsupported = tx.model_copy(update={"payload": {**tx.payload, "proof_id": "11" * 32}})
    with pytest.raises(TimeoutClaimError, match="not a timeout rule"):
        timeout.validate_slash(timeout_state, unsupported, HEIGHT)

    unknown = tx.model_copy(update={"payload": {**tx.payload, "note": "hi"}})
    with pytest.raises(TimeoutClaimError, match="unknown slash_evidence payload fields"):
        timeout.validate_slash(timeout_state, unknown, HEIGHT)


def _open_claim(signed_match: Any, state: State) -> Any:
    """A live claim record, built by consensus rather than by hand."""
    record = timeout.validate_claim(
        state, _claim_tx(signed_match, evidence=_flag_evidence(signed_match)), HEIGHT
    )
    state.timeout_claims[record.claim_id] = record
    return record


def test_a_resolved_claim_is_pruned_but_an_open_one_never_is(
    signed_match: Any, timeout_state: State
) -> None:
    """L-07: claims nothing can name again leave the snapshot; open ones stay.

    An open claim is the record that stops a second claim for the same match, so
    burying it changes nothing. A resolved one can only still be read by a
    ``time_forfeit`` proof inside the claim window, which is why the sweep waits
    for a retention that outlives it.
    """
    record = _open_claim(signed_match, timeout_state)
    assert record.open
    prune = retention.prune_settled_timeout_claims
    assert prune(timeout_state, HEIGHT + 10_000, retention=100) == 0
    assert record.claim_id in timeout_state.timeout_claims

    # Finalised at 13: still readable through 13 + retention - 1, gone at 13 + retention.
    record.finalised_height = HEIGHT + 3
    assert prune(timeout_state, HEIGHT + 3 + 99, retention=100) == 0
    assert prune(timeout_state, HEIGHT + 3 + 100, retention=100) == 1
    assert record.claim_id not in timeout_state.timeout_claims

    # The same for a disputed claim, and a non-positive window is a caller bug.
    disputed = _open_claim(signed_match, timeout_state)
    disputed.disputed_height = HEIGHT + 1
    assert prune(timeout_state, HEIGHT + 1 + 10, retention=10) == 1
    with pytest.raises(StateError):
        retention.prune_settled_timeout_claims(timeout_state, HEIGHT, retention=0)


def _payload_of(tx: Transaction) -> dict[str, object]:
    """A transaction's payload as a mutable copy, with the ``None`` case excluded."""
    assert tx.payload is not None
    return dict(tx.payload)


def _repayload(tx: Transaction, **updates: object) -> Transaction:
    """The same signed transaction with payload fields replaced.

    The signature no longer covers the payload, which is the point: these cases
    are about the *claim's* checks, and a rewritten payload is exactly what a
    relayer would hand a node.
    """
    return tx.model_copy(update={"payload": {**_payload_of(tx), **updates}})


def _doctor(evidence: ClockEvidence, **final_fields: object) -> ClockEvidence:
    """The evidence with one field of its flag receipt rewritten."""
    return evidence.model_copy(update={"final": evidence.final.model_copy(update=final_fields)})


def _certificate_payload(match: Any, **updates: object) -> dict[str, object]:
    """The certificate document a claim carries, with fields replaced."""
    document: dict[str, object] = match.certificate.model_dump(mode="json", by_alias=True)
    return document | updates


def test_claim_payload_fields_must_be_well_shaped(signed_match: Any, timeout_state: State) -> None:
    tx = _claim_tx(signed_match, evidence=_flag_evidence(signed_match))
    with pytest.raises(TimeoutClaimError, match="must be an object"):
        timeout.validate_claim(timeout_state, _repayload(tx, certificate=7), HEIGHT)
    with pytest.raises(TimeoutClaimError, match="must be non-empty text"):
        timeout.validate_claim(timeout_state, _repayload(tx, match_id=None), HEIGHT)
    with pytest.raises(TimeoutClaimError, match="must be non-empty text"):
        timeout.validate_claim(timeout_state, _repayload(tx, match_id=""), HEIGHT)


def test_a_claim_must_name_this_network_and_its_own_certificate(
    signed_match: Any, timeout_state: State
) -> None:
    """The certificate is the identity of the game; a claim cannot carry a cousin of it."""
    tx = _claim_tx(signed_match, evidence=_flag_evidence(signed_match))
    foreign = _repayload(tx, certificate=_certificate_payload(signed_match, network="testnet"))
    with pytest.raises(TimeoutClaimError, match="must name this network"):
        timeout.validate_claim(timeout_state, foreign, HEIGHT)

    other_match = _repayload(tx, match_id="ab" * 32)
    with pytest.raises(TimeoutClaimError, match="does not match its certificate"):
        timeout.validate_claim(timeout_state, other_match, HEIGHT)


def test_a_claim_certificate_must_pass_its_own_checks(
    signed_match: Any, timeout_state: State
) -> None:
    """A clock rule and a signature set are both checked here, not deferred to the proof.

    The claim settles a game, so a certificate the ledger would not have accepted
    when the match started cannot be the basis for settling one now.
    """
    tx = _claim_tx(signed_match, evidence=_flag_evidence(signed_match))
    wrong_clock = _repayload(
        tx,
        certificate=_certificate_payload(
            signed_match, time_control={"initial_ms": 5_000, "increment_ms": 0}
        ),
    )
    with pytest.raises(TimeoutClaimError, match="invalid clock"):
        timeout.validate_claim(timeout_state, wrong_clock, HEIGHT)

    forged = _repayload(
        tx, certificate=_certificate_payload(signed_match, engine_white="mock-v1:forged")
    )
    with pytest.raises(TimeoutClaimError, match="evidence is invalid"):
        timeout.validate_claim(timeout_state, forged, HEIGHT)


def test_a_flag_receipt_must_belong_to_the_claim(signed_match: Any, timeout_state: State) -> None:
    evidence = _flag_evidence(signed_match)
    tx = _claim_tx(signed_match, evidence=_doctor(evidence, match_id="ab" * 32))
    with pytest.raises(TimeoutClaimError, match="does not belong to the claim"):
        timeout.validate_claim(timeout_state, tx, HEIGHT)


def test_a_seat_cannot_flag_itself(signed_match: Any, timeout_state: State) -> None:
    """The claimant signed the last move, so it cannot also be the flagged seat.

    The evidence is otherwise well formed -- a real receipt from the standing
    witness at the ply right after the claimant's move -- so the refusal that fires
    is the self-flag rule and not a later signature or clock-amount check. Until
    this comparison used ``final.seat`` (an address) rather than ``flagged`` (a
    colour) it could never be true, and such a claim was accepted: ``claimant_ms``
    is read from the seat *other* than the flagged one, so both clock checks
    passed.
    """
    certificate = signed_match.certificate
    carol = signed_match.accounts["carol"]
    receipt = sign_receipt(
        FlagReceipt(
            match_id=certificate.match_id,
            ply=len(certificate.opening.moves) + 1,
            seat=certificate.white,
            received_at_ms=1_000_000,
            white_ms=0,
            black_ms=1_500_000,
        ),
        carol.keypair,
        network=certificate.network,
    )
    evidence = build_clock_evidence(
        network=certificate.network,
        time_control=FIXED_TIME_CONTROL,
        receipts=(),
        final=receipt,
        signers=((carol.address, carol.keypair),),
    )
    tx = _claim_tx(signed_match, evidence=evidence)
    with pytest.raises(TimeoutClaimError, match="cannot flag itself"):
        timeout.validate_claim(timeout_state, tx, HEIGHT)


def test_a_flag_receipt_must_name_a_seat_of_the_certificate(
    signed_match: Any, timeout_state: State
) -> None:
    outsider = signed_match.accounts["carol"].address
    evidence = _doctor(_flag_evidence(signed_match), seat=outsider)
    tx = _claim_tx(signed_match, evidence=evidence)
    with pytest.raises(TimeoutClaimError, match="does not name a seat"):
        timeout.validate_claim(timeout_state, tx, HEIGHT)


def test_a_claim_must_carry_the_claimants_own_last_move(
    signed_match: Any, timeout_state: State
) -> None:
    accused = _owner(signed_match, signed_match.certificate.black)
    tx = _claim_tx(signed_match, evidence=_flag_evidence(signed_match), claimant=accused)
    with pytest.raises(TimeoutClaimError, match="signed by the claimant"):
        timeout.validate_claim(timeout_state, tx, HEIGHT)


def test_the_claim_clock_evidence_must_match_the_certificate(
    signed_match: Any, timeout_state: State
) -> None:
    evidence = _flag_evidence(signed_match).model_copy(
        update={"time_control": TimeControl(initial_ms=999_000, increment_ms=0)}
    )
    tx = _claim_tx(signed_match, evidence=evidence)
    with pytest.raises(TimeoutClaimError, match="time control does not match"):
        timeout.validate_claim(timeout_state, tx, HEIGHT)


def test_a_claim_with_two_empty_clocks_proves_nothing(
    signed_match: Any, timeout_state: State
) -> None:
    """Both clocks at zero means the game was already over, not that a seat flagged."""
    evidence = _doctor(_flag_evidence(signed_match), white_ms=0, black_ms=0)
    tx = _claim_tx(signed_match, evidence=evidence)
    with pytest.raises(TimeoutClaimError, match="also zero"):
        timeout.validate_claim(timeout_state, tx, HEIGHT)


def test_a_dispute_payload_must_be_well_shaped(open_claim: tuple[State, Any, str]) -> None:
    state, match, claim_id = open_claim
    tx = _dispute_tx(match, claim_id)
    unknown = _repayload(tx, note="hi")
    with pytest.raises(TimeoutClaimError, match="unknown timeout_dispute payload fields"):
        timeout.validate_dispute(state, unknown, HEIGHT + 1)
    with pytest.raises(TimeoutClaimError, match="no timeout claim"):
        timeout.validate_dispute(state, _repayload(tx, claim_id="ab" * 32), HEIGHT + 1)
    with pytest.raises(TimeoutClaimError, match="must be an object"):
        timeout.validate_dispute(state, _repayload(tx, move=7), HEIGHT + 1)
    with pytest.raises(TimeoutClaimError, match="must be an object"):
        timeout.validate_dispute(state, _repayload(tx, receipt=7), HEIGHT + 1)
    with pytest.raises(TimeoutClaimError, match="must be an object"):
        timeout.validate_dispute(state, _repayload(tx, checkpoint=7), HEIGHT + 1)


def test_a_dispute_requires_a_witness_signed_receipt_and_checkpoint(
    open_claim: tuple[State, Any, str],
) -> None:
    state, match, claim_id = open_claim
    tx = _dispute_tx(match, claim_id)

    unsigned = cast("dict[str, object]", _payload_of(tx)["receipt"])
    witnesses = cast("list[dict[str, object]]", unsigned["witnesses"])
    stripped = {
        **unsigned,
        "witnesses": [dict(item, witness=match.certificate.white) for item in witnesses],
    }
    with pytest.raises(TimeoutClaimError, match="witness verification"):
        timeout.validate_dispute(state, _repayload(tx, receipt=stripped), HEIGHT + 1)

    receipt = cast("dict[str, object]", _payload_of(tx)["receipt"])
    wrong_san = _repayload(tx, receipt={**receipt, "san": "Nc6"})
    with pytest.raises(TimeoutClaimError, match="SAN does not match"):
        timeout.validate_dispute(state, wrong_san, HEIGHT + 1)

    checkpoint = cast("dict[str, object]", _payload_of(tx)["checkpoint"])
    wrong_kind = _repayload(tx, checkpoint={**checkpoint, "kind": "clock"})
    with pytest.raises(TimeoutClaimError, match="checkpoint kind"):
        timeout.validate_dispute(state, wrong_kind, HEIGHT + 1)

    wrong_root = _repayload(tx, checkpoint={**checkpoint, "root": "ab" * 32})
    with pytest.raises(TimeoutClaimError, match="does not cover the receipt"):
        timeout.validate_dispute(state, wrong_root, HEIGHT + 1)


def test_a_dispute_requires_the_configured_bond(open_claim: tuple[State, Any, str]) -> None:
    state, match, claim_id = open_claim
    accused = match.certificate.black
    original = state.account(accused).balance
    state.account(accused).balance = DEVNET.min_fee + DEVNET.timeout_dispute_bond - 1
    tx = _dispute_tx(match, claim_id)
    with pytest.raises(TxValidationError, match="timeout dispute bond"):
        validate_transaction(tx, state.params, state, height=HEIGHT + 1)

    # Exactly fee + bond is enough: validation and application must agree at the
    # edge, including the applier running after the fee was debited.
    state.account(accused).balance = DEVNET.min_fee + DEVNET.timeout_dispute_bond
    validate_transaction(tx, state.params, state, height=HEIGHT + 1)
    apply_transaction(state, tx, height=HEIGHT + 1)
    assert state.account(accused).balance == 0
    assert state.timeout_claims[claim_id].dispute_bond == DEVNET.timeout_dispute_bond
    state.account(accused).balance = original


def test_a_resolved_claim_cannot_be_disputed_twice(open_claim: tuple[State, Any, str]) -> None:
    """Disputing is one answer per claim; a second one is a replay of a settled rule."""
    state, match, claim_id = open_claim
    first = _dispute_tx(match, claim_id)
    apply_transaction(state, first, height=HEIGHT + 1)
    second = _dispute_tx(match, claim_id, nonce=1)
    with pytest.raises(TimeoutClaimError, match="already resolved"):
        timeout.validate_dispute(state, second, HEIGHT + 1)


def test_a_dispute_move_must_be_a_later_move_of_this_match(
    open_claim: tuple[State, Any, str],
) -> None:
    """The answer is a move, so it has to be *this* game's next move by the accused."""
    state, match, claim_id = open_claim
    tx = _dispute_tx(match, claim_id)
    move = cast("dict[str, object]", _payload_of(tx)["move"])

    wrong_match = _repayload(tx, move={**move, "match_id": "ab" * 32})
    with pytest.raises(TimeoutClaimError, match="different match"):
        timeout.validate_dispute(state, wrong_match, HEIGHT + 1)

    wrong_seat = _repayload(tx, move={**move, "seat": match.certificate.white})
    with pytest.raises(TimeoutClaimError, match="signed by the accused seat"):
        timeout.validate_dispute(state, wrong_seat, HEIGHT + 1)

    earlier = _dispute_tx(match, claim_id, ply=1)
    with pytest.raises(TimeoutClaimError, match="not after the claimed last move"):
        timeout.validate_dispute(state, earlier, HEIGHT + 1)


def test_a_dispute_needs_a_usable_registered_key(open_claim: tuple[State, Any, str]) -> None:
    """Three ways the accused's key can be unusable: absent, malformed, or a bad signature."""
    state, match, claim_id = open_claim
    accused = match.certificate.black
    tx = _dispute_tx(match, claim_id)
    key = state.account(accused).public_key

    state.account(accused).public_key = None
    with pytest.raises(TimeoutClaimError, match="no registered public key"):
        timeout.validate_dispute(state, tx, HEIGHT + 1)

    state.account(accused).public_key = "00"
    with pytest.raises(TimeoutClaimError, match="malformed"):
        timeout.validate_dispute(state, tx, HEIGHT + 1)

    state.account(accused).public_key = key
    not_hex = _repayload(_dispute_tx(match, claim_id), move_signature="zz")
    with pytest.raises(TimeoutClaimError, match="not valid hex"):
        timeout.validate_dispute(state, not_hex, HEIGHT + 1)

    forged = _dispute_tx(match, claim_id, signature="00" * 64)
    with pytest.raises(TimeoutClaimError, match="does not verify"):
        timeout.validate_dispute(state, forged, HEIGHT + 1)


def test_an_answered_dispute_lets_the_forfeit_proof_settle(
    open_claim: tuple[State, Any, str],
) -> None:
    state, match, claim_id = open_claim
    record = state.timeout_claims[claim_id]
    proof = match.proof.model_copy(
        update={
            "termination": "time_forfeit",
            "timeout_claim_id": claim_id,
            "clock_evidence": record.clock_evidence,
        }
    )
    apply_transaction(
        state, _dispute_tx(match, claim_id, received_at_ms=1_000_001), height=HEIGHT + 1
    )
    pool = Mempool(params=state.params, tip_state=state, proofs={proof.proof_id: proof})
    settle_height = record.deadline_height + 1
    assert pool.select_proofs(proof.winner, 1, height=settle_height) == []

    apply_transaction(state, _answer_tx(match, claim_id, nonce=1), height=HEIGHT + 2)
    pool.reset(state)
    assert pool.select_proofs(proof.winner, 1, height=settle_height) == [proof]


def test_only_the_claimant_may_answer(open_claim: tuple[State, Any, str]) -> None:
    state, match, claim_id = open_claim
    dispute = _dispute_tx(match, claim_id, received_at_ms=1_000_001)
    apply_transaction(state, dispute, height=HEIGHT + 1)
    with pytest.raises(TimeoutClaimError, match="only the claimant seat"):
        timeout.validate_answer(state, _answer_tx(match, claim_id, signer="carol"), HEIGHT + 2)


def test_an_answer_must_be_timely(open_claim: tuple[State, Any, str]) -> None:
    state, match, claim_id = open_claim
    dispute = _dispute_tx(match, claim_id, received_at_ms=1_000_001)
    apply_transaction(state, dispute, height=HEIGHT + 1)
    deadline = state.timeout_claims[claim_id].dispute_deadline_height
    assert deadline is not None
    with pytest.raises(TimeoutClaimError, match="answer window"):
        timeout.validate_answer(state, _answer_tx(match, claim_id), deadline + 1)
