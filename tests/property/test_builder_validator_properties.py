"""The producer and the validator agree, or the block is refused (review §6).

The 2026-12-08 review's method section records what it did *not* do: "no differential
fuzzing was run between `build_block` and `connect_block`". That is the one hole in
its own coverage, because C-01, C-02 and C-03 were all one class -- the producer
priming a different view of the parent than the validator does -- and the test that
would have caught C-01 is the one where the two halves meet on generated input.

Each property mines with the real builder and hands the block to the real validator,
which is a different code path: `connect_block` re-derives the state root, recomputes
the coinbase from the body and refuses a disagreement. What is asserted is the
agreement, in numbers this file derives itself:

* the fees the block collected equal the coinbase it pays plus the reserve and burn
  slices, so no unit can be created or dropped between the two halves;
* the supply the validator mints is the coinbase the builder wrote, the miner's
  immature queue grows by it, every recipient gains its amount and the sender is
  debited `amount + fee` exactly once;
* the state root the producer committed to is the root the validator produces, and
  the windowed fields the validator primes are the rule (`parent view + this
  header`, truncated), not whatever the producer happened to compute;
* an edit of one base unit in the coinbase is refused, so a validator that stopped
  checking the reward fails this file instead of passing it.

What a black-box differential cannot see is worth stating, since it is why C-02 was
graded latent and not live: a field that no leaf commits and no body path reads is
invisible from outside. `proof_counts` during a body is exactly that (its only
reader is the next block's difficulty, which takes the parent's list), so a builder
that skipped priming it draws no complaint from any of these properties -- measured
by removing the priming call and watching all of them pass. The seam is pinned; the
invisible half is stayed by `open_block_view` being the only copy of it.
"""

from __future__ import annotations

from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st
from tests.support import GENESIS_DIR, default_params, load_test_genesis

from sccp.chain.block import (
    BlockFailure,
    block_hash,
    block_subsidy,
    connect_block,
    merkle_root_of,
)
from sccp.chain.chain import Chain
from sccp.chain.difficulty import recent_timestamp_window
from sccp.chain.genesis import faucet_keypair
from sccp.chain.mempool import Mempool
from sccp.chain.tx import onboarding_reserve_address
from sccp.chess.openings import books_from_document
from sccp.config import NetworkParams
from sccp.crypto.address import encode_address
from sccp.crypto.pq import hybrid_keypair_from_seed
from sccp.errors import BlockValidationError
from sccp.miner.block_builder import BlockBuilder
from sccp.protocol.models import Transaction
from sccp.wallet.service import WalletService

MINER = hybrid_keypair_from_seed(bytes([3]) * 32)
FAUCET = faucet_keypair("devnet")

PAYMENTS = st.lists(
    st.tuples(
        st.integers(min_value=1, max_value=10**12),
        # `build_transfer` refuses a fee below the network minimum, and the point
        # is the fee arithmetic, so generate fees that are legal by construction.
        st.integers(min_value=1000, max_value=50_000),
    ),
    min_size=0,
    max_size=4,
)


def _chain() -> Chain:
    """A devnet chain at genesis, rebuilt per example -- mining mutates it."""
    params = default_params()
    book = books_from_document(
        {
            "format": 1,
            "books": {
                params.book_version: {
                    "lines": [{"name": "Test Italian", "moves": ["e4", "e5", "Bc4", "Bc5"]}]
                }
            },
        }
    )[params.book_version]
    block, state = load_test_genesis(GENESIS_DIR / "devnet.json", params)
    return Chain(params=params, genesis_block=block, genesis_state=state, book=book)


def _recipient(params: NetworkParams, index: int) -> str:
    keypair = hybrid_keypair_from_seed(bytes([index + 11]) * 32)
    return encode_address(keypair.public_key_bytes, params)


def _pool(chain: Chain, payments: list[tuple[int, int]]) -> tuple[Mempool, list[Transaction]]:
    """Feed the pool, building each transfer against the pool's own projection.

    Every transfer comes from the faucet, so the second one only resolves its nonce
    if the first is already in the pool -- the one-sender-many-transfers shape whose
    ordering and nonce sequence the builder has to preserve.
    """
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    built: list[Transaction] = []
    for index, (amount, fee) in enumerate(payments):
        tx = WalletService(chain.params, pool.projection).build_transfer(
            FAUCET, _recipient(chain.params, index), amount, fee=fee
        )
        assert pool.add_transaction(tx), "the pool refused a transfer the wallet built"
        built.append(tx)
    return pool, built


def _mine(chain: Chain, payments: list[tuple[int, int]]) -> tuple[Any, list[Transaction]]:
    pool, built = _pool(chain, payments)
    builder = BlockBuilder(params=chain.params, chain=chain, mempool=pool, keypair=MINER)
    block = builder.build(timestamp=chain.state.timestamps[-1] + 1)
    assert block is not None, "the builder refused a body the validator accepts"
    return block, built


def _connect(chain: Chain, block: Any) -> Any:
    """The validator's own entry point, on its own copy of the parent."""
    return connect_block(
        block,
        params=chain.params,
        parent_state=chain.state,
        parent_hash=chain.tip_hash,
        book=chain.book,
    )


@settings(max_examples=100, deadline=None)
@given(PAYMENTS)
def test_the_fee_the_builder_collects_is_the_fee_the_validator_pays_out(
    payments: list[tuple[int, int]],
) -> None:
    chain = _chain()
    parent = chain.state
    block, built = _mine(chain, payments)
    coinbase = block.coinbase
    assert coinbase is not None
    assert list(block.transactions) == built, "the builder dropped or reordered a payment"

    connected = _connect(chain, block)
    child = connected.state
    fees = sum(tx.fee for tx in block.transactions)
    paid = coinbase.payload["amount"]
    subsidy = block_subsidy(chain.params, 1, parent.minted)
    reserve = child.account(onboarding_reserve_address(chain.params)).balance - (
        parent.account(onboarding_reserve_address(chain.params)).balance
    )
    burned = child.burned - parent.burned
    # Every collected fee lands in exactly one of three places: the coinbase, the
    # onboarding reserve, or the burn counter.
    assert paid - subsidy + reserve + burned == fees, (
        f"coinbase {paid} = subsidy {subsidy} + fees {fees} - reserve {reserve} - burned {burned}"
    )

    assert child.minted - parent.minted == paid
    miner = encode_address(MINER.public_key_bytes, chain.params)
    assert child.account(miner).immature == parent.account(miner).immature + paid

    sender = encode_address(FAUCET.public_key_bytes, chain.params)
    spent = sum(amount + fee for amount, fee in payments)
    assert parent.account(sender).balance - child.account(sender).balance == spent
    for index, (amount, _fee) in enumerate(payments):
        recipient = _recipient(chain.params, index)
        assert child.account(recipient).balance == parent.account(recipient).balance + amount


@settings(max_examples=100, deadline=None)
@given(PAYMENTS)
def test_the_view_the_builder_commits_to_is_the_view_the_validator_produces(
    payments: list[tuple[int, int]],
) -> None:
    """C-02/C-03 as a property: one view of the parent, or the producer is refused.

    Half of what `open_block_view` primes is *not* in `state_root` -- the height,
    the timestamp window and the proof-count window are plain `State` fields -- so
    a root comparison alone would not see a producer that skipped them. Both halves
    are checked: the root against the validator's, and the windowed fields against
    the rule the validator applies (`parent view + this header`, truncated).
    """
    chain = _chain()
    parent = chain.state
    block, _ = _mine(chain, payments)
    connected = _connect(chain, block)
    child = connected.state

    assert block.header.state_root == child.state_root()

    window = recent_timestamp_window(chain.params)
    assert child.height == block.header.height == parent.height + 1
    assert child.timestamps == [*parent.timestamps, block.header.timestamp][-window:]
    assert child.proof_counts == [*parent.proof_counts, block.header.proofs_settled][-window:]
    assert child.tip_hash == block_hash(block.header)

    # The chain's adoption path has to reach the same state as the raw validator: a
    # producer that satisfies one and not the other is the same bug class.
    assert chain.add_block(block) is not None
    assert chain.state.state_root() == child.state_root()
    assert chain.height == 1


@settings(max_examples=25, deadline=None)
@given(PAYMENTS)
def test_a_second_block_sits_on_the_state_the_validator_produced(
    payments: list[tuple[int, int]],
) -> None:
    """The seam, both ways: the builder's parent is the validator's own output.

    The single-block properties only ever mine from genesis. Here the second block
    is built from a state the validator computed, so a builder that read the parent
    correctly and wrote the child wrongly fails at height 2 even when height 1 was
    accepted -- and the nonce chain continues across the boundary, which is what
    makes the second body's fees a second, dependent sample.
    """
    chain = _chain()
    for height in (1, 2):
        parent = chain.state
        block, built = _mine(chain, payments)
        assert block.header.height == height
        assert list(block.transactions) == built
        connected = _connect(chain, block)
        assert block.header.state_root == connected.state.state_root()
        assert connected.state.height == height
        coinbase = block.coinbase
        assert coinbase is not None
        fees = sum(tx.fee for tx in block.transactions)
        subsidy = block_subsidy(chain.params, height, parent.minted)
        reserve = connected.state.account(onboarding_reserve_address(chain.params)).balance - (
            parent.account(onboarding_reserve_address(chain.params)).balance
        )
        burned = connected.state.burned - parent.burned
        assert coinbase.payload["amount"] - subsidy + reserve + burned == fees
        assert chain.add_block(block) is not None
        assert chain.state.state_root() == connected.state.state_root()


@settings(max_examples=25, deadline=None)
@given(PAYMENTS)
def test_a_validator_that_stopped_checking_the_reward_would_fail_this_file(
    payments: list[tuple[int, int]],
) -> None:
    """One base unit of extra subsidy is refused, so the properties above bite."""
    chain = _chain()
    block, _ = _mine(chain, payments)
    coinbase = block.coinbase
    assert coinbase is not None
    richer = coinbase.model_copy(
        update={"payload": {**coinbase.payload, "amount": coinbase.payload["amount"] + 1}}
    )
    overpaid = block.model_copy(update={"coinbase": richer})
    resealed = overpaid.model_copy(
        update={
            "header": overpaid.header.model_copy(update={"merkle_root": merkle_root_of(overpaid)})
        }
    )
    try:
        _connect(chain, resealed)
    except BlockValidationError as exc:
        assert exc.reason is BlockFailure.COINBASE
    else:  # pragma: no cover - the assertion below is the test
        raise AssertionError("a coinbase paying one base unit too much was accepted")
