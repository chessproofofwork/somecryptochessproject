"""The availability/reveal pipeline and timeout-claim submitter (PROTOCOL.md 6-7, 8.4)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from sccp.chain.state import State
from sccp.chain.tx import apply_transaction, txid, validate_transaction
from sccp.config import TESTNET
from sccp.crypto.address import encode_address
from sccp.crypto.pq import HybridKeypair, hybrid_keypair_from_seed
from sccp.errors import EpochPipelineError, RelayError
from sccp.miner.epoch_pipeline import EpochPipeline, PipelineAction
from sccp.protocol.beacon import commitment
from sccp.protocol.clocks import FIXED_TIME_CONTROL
from sccp.protocol.models import (
    Availability,
    ClockEvidence,
    FlagReceipt,
    SignedMove,
    StreamCheckpoint,
    TimeoutClaim,
    Transaction,
    TxType,
)

SECRET = "11" * 32
"""The 32-byte hex nonce every availability commitment in this module uses."""

OPEN_EPOCH = 3
"""TESTNET's epoch 3 covers heights 15-19, the first epoch with an open window."""

OPEN_HEIGHT = 15
"""The last block of :data:`OPEN_EPOCH`, so the next block is still in it."""


@dataclass
class _StubNode:
    """The ``/v1/status``, ``/v1/accounts``, ``/v1/tx`` and tx-lookup calls."""

    height: int
    nonce: int = 0
    public_key: str | None = "pk"
    reject: str | None = None
    reveal_reject: str | None = None
    balance: int = 10**12
    network: str = TESTNET.network_id
    mined: bool = False
    submitted: list[Transaction] = field(default_factory=list)
    asked: list[str] = field(default_factory=list)
    known: set[str] = field(default_factory=set)

    def status(self) -> dict[str, object]:
        return {"height": self.height}

    def account(self, address: str) -> dict[str, object]:
        self.asked.append(address)
        return {
            "network": self.network,
            "address": address,
            "balance": self.balance,
            "nonce": self.nonce,
            "public_key": self.public_key,
        }

    def submit_transaction(self, tx: Transaction) -> dict[str, object]:
        if self.reject is not None:
            raise RelayError(self.reject)
        if self.reveal_reject is not None and tx.type is TxType.REVEAL:
            raise RelayError(self.reveal_reject)
        self.submitted.append(tx)
        self.known.add(txid(tx))
        return {"txid": txid(tx)}

    def transaction(self, digest: str) -> dict[str, object]:
        if digest not in self.known:
            raise RelayError(f"GET /v1/transactions/{digest} -> 404: unknown transaction")
        if self.mined:
            return {"network": self.network, "txid": digest, "height": self.height}
        return {"network": self.network, "txid": digest, "in_mempool": True}


@pytest.fixture
def keypair() -> HybridKeypair:
    return hybrid_keypair_from_seed(bytes(range(32)))


@pytest.fixture
def node() -> _StubNode:
    return _StubNode(height=OPEN_HEIGHT)


@pytest.fixture
def pipeline(keypair: HybridKeypair, node: _StubNode) -> EpochPipeline:
    return EpochPipeline(
        TESTNET,
        keypair,
        node,
        nonce_secret=SECRET,
        max_games=TESTNET.rounds_per_epoch,
    )


def _state(
    address: str,
    keypair: HybridKeypair,
    *,
    height: int,
    nonce: int = 0,
    committed_epoch: int | None = None,
) -> State:
    """A one-account tip state tall enough to validate the pipeline's transactions.

    ``committed_epoch`` seeds the availability a reveal in ``committed_epoch + 1``
    refers to: that commitment was published ``availability_lead`` epochs before.
    """
    state = State(params=TESTNET, height=height)
    account = state.ensure(address)
    account.public_key = keypair.public_key_hex
    account.nonce = nonce
    account.balance = 10**12
    if committed_epoch is not None:
        state.availability[committed_epoch] = {
            address: Availability(
                network=TESTNET.network_id,
                miner=address,
                epoch=committed_epoch,
                max_games=TESTNET.rounds_per_epoch,
                commitment=commitment(address, committed_epoch, SECRET),
            )
        }
    return state


def test_the_first_step_submits_availability_and_a_reveal(
    pipeline: EpochPipeline, node: _StubNode
) -> None:
    """One tick covers both open windows from the same nonce sequence.

    The reveal is signed first, so it takes the lower nonce: a seat that is not
    the epoch's focus reaches the roster on its reveal alone, and a reveal stuck
    behind its own availability costs two of the epoch's five slots instead of
    one (``sccp.chain.mempool._epoch_focus``).
    """
    actions = pipeline.step()

    assert [action.kind for action in actions] == [
        TxType.REVEAL.value,
        TxType.AVAILABILITY.value,
    ]
    reveal, availability = node.submitted
    assert availability.payload["epoch"] == OPEN_EPOCH + TESTNET.availability_lead
    assert reveal.payload["epoch"] == OPEN_EPOCH + 1
    assert (reveal.nonce, availability.nonce) == (0, 1)
    assert availability.payload["max_games"] == TESTNET.rounds_per_epoch
    assert availability.payload["commitment"] == commitment(
        pipeline.address, availability.payload["epoch"], SECRET
    )
    assert [action.nonce for action in actions] == [0, 1]
    assert [action.txid for action in actions] == [txid(reveal), txid(availability)]
    assert pipeline.pending == {
        (TxType.REVEAL.value, OPEN_EPOCH + 1): 0,
        (TxType.AVAILABILITY.value, OPEN_EPOCH + TESTNET.availability_lead): 1,
    }
    assert node.asked == [pipeline.address]


def test_the_node_accepts_what_the_pipeline_builds(
    pipeline: EpochPipeline, keypair: HybridKeypair, node: _StubNode
) -> None:
    """The transactions satisfy the consensus validator at the tip they target."""
    pipeline.step()
    reveal, availability = node.submitted
    state = _state(
        pipeline.address,
        keypair,
        height=OPEN_HEIGHT,
        committed_epoch=OPEN_EPOCH + 1,
    )

    validate_transaction(reveal, TESTNET, state, height=OPEN_HEIGHT)
    apply_transaction(state, reveal, height=OPEN_HEIGHT)
    validate_transaction(availability, TESTNET, state, height=OPEN_HEIGHT)
    apply_transaction(state, availability, height=OPEN_HEIGHT)

    assert state.reveals[OPEN_EPOCH + 1] == {pipeline.address: SECRET}
    assert set(pipeline.pending) == {
        (TxType.AVAILABILITY.value, OPEN_EPOCH + TESTNET.availability_lead),
        (TxType.REVEAL.value, OPEN_EPOCH + 1),
    }


def test_a_second_tick_in_the_same_epoch_submits_nothing(
    pipeline: EpochPipeline, node: _StubNode
) -> None:
    pipeline.step()

    assert pipeline.step() == ()
    assert len(node.submitted) == 2


def test_the_next_epoch_moves_both_windows_forward(
    pipeline: EpochPipeline, node: _StubNode
) -> None:
    pipeline.step()
    node.height = OPEN_HEIGHT + TESTNET.epoch_length
    node.nonce = 2

    actions = pipeline.step()

    assert [(action.kind, action.epoch, action.nonce) for action in actions] == [
        (TxType.REVEAL.value, OPEN_EPOCH + 2, 2),
        (TxType.AVAILABILITY.value, OPEN_EPOCH + TESTNET.availability_lead + 1, 3),
    ]
    assert set(pipeline.pending) == {
        (TxType.AVAILABILITY.value, OPEN_EPOCH + TESTNET.availability_lead + 1),
        (TxType.REVEAL.value, OPEN_EPOCH + 2),
    }


def test_unconfirmed_transactions_do_not_hold_a_nonce(
    pipeline: EpochPipeline, node: _StubNode
) -> None:
    """A transaction that never landed is replaced once its window closes."""
    pipeline.step()
    node.height = OPEN_HEIGHT + TESTNET.epoch_length

    actions = pipeline.step()

    # The chain nonce never moved, so the closed epoch's nonces are handed out again.
    assert [action.nonce for action in actions] == [0, 1]


def test_a_restarted_pipeline_resubmits_the_open_window(
    pipeline: EpochPipeline, node: _StubNode
) -> None:
    """Resubmitting an identical commitment is harmless, and covers a lost mempool."""
    pipeline.step()
    restarted = EpochPipeline(
        TESTNET,
        pipeline.keypair,
        node,
        nonce_secret=SECRET,
        max_games=TESTNET.rounds_per_epoch,
    )

    actions = restarted.step()

    assert [action.kind for action in actions] == [
        TxType.REVEAL.value,
        TxType.AVAILABILITY.value,
    ]
    assert [action.epoch for action in actions] == [OPEN_EPOCH + 1, OPEN_EPOCH + 2]


def test_an_unregistered_miner_is_refused(pipeline: EpochPipeline, node: _StubNode) -> None:
    node.public_key = None

    with pytest.raises(EpochPipelineError) as caught:
        pipeline.step()

    assert "is not registered on testnet" in str(caught.value)
    assert node.submitted == []


def test_a_registered_seat_needs_no_bond(pipeline: EpochPipeline, node: _StubNode) -> None:
    """Bond-free (docs/design/NO_BOND.md §3): a registered seat plays without a bond."""
    pipeline.step()  # does not raise


def test_a_node_rejection_is_reported_as_a_pipeline_error(
    pipeline: EpochPipeline, node: _StubNode
) -> None:
    node.reject = "fee is below the minimum"

    with pytest.raises(EpochPipelineError) as caught:
        pipeline.step()

    assert "the node rejected the reveal" in str(caught.value)
    assert pipeline.pending == {}


def test_a_reveal_the_chain_holds_no_availability_for_is_not_repeated(
    pipeline: EpochPipeline, node: _StubNode
) -> None:
    """The window cannot gain the commitment the chain says is missing.

    Availability for epoch ``E`` is mined in a block of epoch ``E -
    availability_lead`` or earlier, so once the chain is in ``E - 1`` nothing can
    add one. Re-POSTing the reveal every chain tick (five seconds) is what
    miner-1 did after the 2026-12-27 reset, for the rest of an epoch it had
    never committed availability for.
    """

    def refusal(epoch: int) -> str:
        return (
            'POST /v1/tx -> 400: {"detail": "transaction rejected (registration): '
            f'{pipeline.address} committed no availability for epoch {epoch}"}}'
        )

    node.reveal_reject = refusal(OPEN_EPOCH + 1)

    with pytest.raises(EpochPipelineError) as caught:
        pipeline.step()
    assert "committed no availability" in str(caught.value)
    assert [tx.type for tx in node.submitted] == [TxType.AVAILABILITY]

    # Asked once, not once per chain tick: the answer cannot change this epoch.
    assert pipeline.step() == ()
    assert [tx.type for tx in node.submitted] == [TxType.AVAILABILITY]

    # The next epoch is a fresh window, and is attempted again.
    node.height = OPEN_HEIGHT + TESTNET.epoch_length
    node.reveal_reject = refusal(OPEN_EPOCH + 2)
    with pytest.raises(EpochPipelineError):
        pipeline.step()
    assert [tx.type for tx in node.submitted] == [TxType.AVAILABILITY, TxType.AVAILABILITY]


def test_a_refusal_the_chain_can_still_change_is_attempted_again(
    pipeline: EpochPipeline, node: _StubNode
) -> None:
    """A nonce the node is still carrying can clear inside the same window.

    Only the refusals in ``WINDOW_REFUSALS`` are final. Everything else -- here
    a pending transaction holding the nonce this tick picked -- is a live
    condition that the next tick must be free to retry.
    """
    node.reject = (
        "POST /v1/tx -> 400: transaction rejected (nonce): "
        "sccpt1... already has a pending transaction with nonce 0"
    )

    with pytest.raises(EpochPipelineError):
        pipeline.step()
    assert node.submitted == []

    node.reject = None
    actions = pipeline.step()

    assert [(action.kind, action.epoch) for action in actions] == [
        (TxType.REVEAL.value, OPEN_EPOCH + 1),
        (TxType.AVAILABILITY.value, OPEN_EPOCH + TESTNET.availability_lead),
    ]


@pytest.mark.parametrize("secret", ["zz" * 32, "11" * 31, ""])
def test_the_nonce_secret_must_be_32_hex_bytes(
    keypair: HybridKeypair, node: _StubNode, secret: str
) -> None:
    with pytest.raises(EpochPipelineError):
        EpochPipeline(TESTNET, keypair, node, nonce_secret=secret)


def test_max_games_must_be_positive(keypair: HybridKeypair, node: _StubNode) -> None:
    with pytest.raises(EpochPipelineError) as caught:
        EpochPipeline(TESTNET, keypair, node, nonce_secret=SECRET, max_games=0)

    assert "max_games must be at least 1" in str(caught.value)


def test_the_address_is_derived_from_the_mining_key(
    pipeline: EpochPipeline, keypair: HybridKeypair
) -> None:
    assert pipeline.address == encode_address(keypair.public_key_bytes, TESTNET)


def test_a_pipeline_action_describes_itself() -> None:
    action = PipelineAction(kind="availability", epoch=5, nonce=7, txid="ab" * 32)

    assert action.describe() == "availability for epoch 5 (nonce 7, abababababababab)"


def _timeout_claim(signed_match: Any) -> TimeoutClaim:
    """A claim-shaped payload; the pipeline builds the transaction, not evidence."""
    certificate = signed_match.certificate
    return TimeoutClaim(
        network=certificate.network,
        match_id=certificate.match_id,
        certificate=certificate,
        last_move=SignedMove(
            network=certificate.network,
            match_id=certificate.match_id,
            seat=certificate.white,
            ply=0,
            san="e4",
            signature="00" * 64,
        ),
        clock_evidence=ClockEvidence(
            time_control=FIXED_TIME_CONTROL,
            final=FlagReceipt(
                match_id=certificate.match_id,
                ply=1,
                seat=certificate.black,
                received_at_ms=1_000,
                white_ms=1_000,
                black_ms=0,
            ),
            receipts=(),
            checkpoint=StreamCheckpoint(
                network=certificate.network,
                kind="clock",
                match_id=certificate.match_id,
                ply=1,
                root="00" * 32,
            ),
        ),
    )


def test_a_timeout_claim_shares_the_availability_nonce_sequence(
    signed_match: Any,
) -> None:
    """A claim cannot collide with the availability or reveal already pending."""
    certificate = signed_match.certificate
    account = next(
        item for item in signed_match.accounts.values() if item.address == certificate.white
    )
    node = _StubNode(
        height=OPEN_HEIGHT,
        network=signed_match.params.network_id,
        balance=100 * 100_000_000,
    )
    pipeline = EpochPipeline(
        signed_match.params,
        account.keypair,
        node,
        nonce_secret=SECRET,
        max_games=signed_match.params.rounds_per_epoch,
    )
    assert [action.nonce for action in pipeline.step()] == [0, 1]

    claim = _timeout_claim(signed_match)
    action = pipeline.submit_timeout_claim(claim)

    assert action.nonce == 2
    assert action.included is False
    assert node.submitted[-1].type is TxType.TIMEOUT_CLAIM
    assert node.submitted[-1].nonce == 2
    assert pipeline.claims == {claim.match_id: action}
    # A second tick re-checks the same pending transaction instead of resubmitting.
    assert pipeline.submit_timeout_claim(claim) == action
    assert len(node.submitted) == 3

    # The node forgot the transaction: the claim is rebuilt with the next free
    # nonce (the availability pair still owns 0 and 1).
    node.known.clear()
    rebuilt = pipeline.submit_timeout_claim(claim)
    assert rebuilt.nonce == 2
    assert rebuilt.txid == action.txid
    assert len(node.submitted) == 4

    # Once it is in a block, the action says so and the engine can queue the
    # proof that references this txid.
    node.mined = True
    included = pipeline.submit_timeout_claim(claim)
    assert included.included is True
    assert included.txid == action.txid


def test_a_dropped_timeout_claim_does_not_wedge_the_nonce_sequence(
    signed_match: Any,
) -> None:
    """A claim the mempool dropped without mining stops reserving its nonce."""
    certificate = signed_match.certificate
    account = next(
        item for item in signed_match.accounts.values() if item.address == certificate.white
    )
    node = _StubNode(
        height=OPEN_HEIGHT,
        network=signed_match.params.network_id,
        balance=100 * 100_000_000,
    )
    pipeline = EpochPipeline(
        signed_match.params,
        account.keypair,
        node,
        nonce_secret=SECRET,
        max_games=signed_match.params.rounds_per_epoch,
    )
    assert [action.nonce for action in pipeline.step()] == [0, 1]
    claim = _timeout_claim(signed_match)
    action = pipeline.submit_timeout_claim(claim)
    assert action.nonce == 2

    # The availability and reveal landed; the claim was dropped from the mempool
    # at a block reset, leaving a nonce gap above the chain's account nonce.
    node.height = OPEN_HEIGHT + TESTNET.epoch_length
    node.nonce = 2
    node.known.discard(action.txid)

    actions = pipeline.step()

    assert [(item.kind, item.nonce) for item in actions] == [
        (TxType.REVEAL.value, 2),
        (TxType.AVAILABILITY.value, 3),
    ]
    assert pipeline.claims == {}


def test_a_pending_timeout_claim_still_reserves_its_nonce(signed_match: Any) -> None:
    """Reconciliation keeps a claim the node still reports in its mempool."""
    certificate = signed_match.certificate
    account = next(
        item for item in signed_match.accounts.values() if item.address == certificate.white
    )
    node = _StubNode(
        height=OPEN_HEIGHT,
        network=signed_match.params.network_id,
        balance=100 * 100_000_000,
    )
    pipeline = EpochPipeline(
        signed_match.params,
        account.keypair,
        node,
        nonce_secret=SECRET,
        max_games=signed_match.params.rounds_per_epoch,
    )
    assert [action.nonce for action in pipeline.step()] == [0, 1]
    claim = _timeout_claim(signed_match)
    action = pipeline.submit_timeout_claim(claim)
    assert action.nonce == 2

    node.height = OPEN_HEIGHT + TESTNET.epoch_length
    node.nonce = 2

    actions = pipeline.step()

    assert [item.nonce for item in actions] == [3, 4]
    assert pipeline.claims == {claim.match_id: action}
