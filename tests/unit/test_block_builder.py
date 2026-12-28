"""The block builder: subsidy, fees, proofs and the seal (plan 5.10/5.11)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from sccp.chain.block import (
    apply_block_body,
    block_hash,
    block_size,
    block_subsidy,
)
from sccp.chain.chain import Chain
from sccp.chain.dex import NATIVE_ASSET
from sccp.chain.dex import pool_id as derive_pool_id
from sccp.chain.difficulty import Difficulty, seal_valid
from sccp.chain.genesis import (
    GenesisAllocation,
    GenesisPool,
    build_genesis,
    faucet_keypair,
)
from sccp.chain.mempool import Mempool
from sccp.chain.state import TokenRecord
from sccp.chain.tx import sign_transaction, txid
from sccp.config import C960, C960_ASSET_ID, C960_VARIANT, DEVNET, TESTNET
from sccp.crypto.address import encode_address
from sccp.errors import BlockValidationError
from sccp.miner.block_builder import BlockBuilder, ordered_proofs
from sccp.protocol.models import Transaction, TxType
from sccp.wallet.service import WalletService

COINS = 100_000_000


def _builder(chain: Any, keypair: Any, pool: Mempool | None = None) -> BlockBuilder:
    return BlockBuilder(
        params=chain.params,
        chain=chain,
        mempool=pool or Mempool(params=chain.params, tip_state=chain.state, book=chain.book),
        keypair=keypair,
    )


def test_the_builder_reports_its_miner_and_difficulty(
    devnet_chain: Any, protocol_accounts: Any
) -> None:
    builder = _builder(devnet_chain, protocol_accounts["carol"].keypair)
    assert builder.miner == encode_address(
        protocol_accounts["carol"].keypair.public_key_bytes, DEVNET
    )
    assert builder.next_difficulty(1) == Difficulty(
        wins_required=DEVNET.wins_required, seal_bits=DEVNET.seal_bits
    )


def test_a_bootstrap_block_pays_the_subsidy_plus_the_fees(
    devnet_chain: Any, protocol_accounts: Any
) -> None:
    chain = devnet_chain
    miner = protocol_accounts["carol"].keypair
    faucet = WalletService(chain.params, chain.state)
    from sccp.chain.genesis import faucet_keypair

    tx = faucet.build_transfer(
        faucet_keypair("devnet"), protocol_accounts["alice"].address, 5 * COINS
    )
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    pool.add_transaction(tx)
    block = _builder(chain, miner, pool).build(timestamp=chain.state.timestamps[-1] + 1)
    assert block is not None
    coinbase = block.coinbase
    assert coinbase is not None
    assert block.transactions == (tx,)
    assert coinbase.payload["amount"] == block_subsidy(chain.params, 1, chain.state.minted) + tx.fee
    assert coinbase.sender == block.header.miner
    assert chain.add_block(block) is not None
    assert chain.height == 1
    assert chain.state.minted == chain.genesis_state.minted + coinbase.payload["amount"]


def test_a_proof_block_pays_the_subsidy_and_every_fee(
    live_chain: Any, chain_match: Any, miner_keys: dict[str, Any], protocol_accounts: Any
) -> None:
    chain = live_chain.chain
    match = chain_match(chain, epoch=3)
    winner = match.proof.winner
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    first = WalletService(chain.params, chain.state).build_transfer(
        alice.keypair, bob.address, COINS
    )
    second = WalletService(chain.params, chain.state).build_transfer(
        bob.keypair, alice.address, COINS
    )
    for tx in (first, second):
        pool.add_transaction(tx)
    pool.add_proof(match.proof)
    before = chain.state.account(winner).immature
    minted_before = chain.state.minted

    block = _builder(chain, miner_keys[winner], pool).build(
        timestamp=chain.state.timestamps[-1] + 1
    )
    assert block is not None
    coinbase = block.coinbase
    assert coinbase is not None
    assert len(block.transactions) == 2
    expected = block_subsidy(chain.params, block.header.height, chain.state.minted) + sum(
        tx.fee for tx in block.transactions
    )
    assert coinbase.payload["to"] == winner
    assert coinbase.payload["amount"] == expected

    assert chain.add_block(block) is not None
    assert chain.state.account(winner).immature == before + expected
    assert chain.state.minted == minted_before + expected


def test_the_builder_refuses_to_invent_a_win(live_chain: Any, protocol_accounts: Any) -> None:
    chain = live_chain.chain
    assert (
        _builder(chain, protocol_accounts["carol"].keypair).build(
            timestamp=chain.state.timestamps[-1] + 1
        )
        is None
    )


def test_a_heartbeat_block_carries_fees_but_no_subsidy(
    live_chain: Any, protocol_accounts: Any
) -> None:
    chain = live_chain.chain
    minted_before = chain.state.minted
    tx = WalletService(chain.params, chain.state).build_transfer(
        live_chain.faucet, protocol_accounts["alice"].address, COINS
    )
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    pool.add_transaction(tx)
    block = _builder(chain, protocol_accounts["carol"].keypair, pool).build(
        timestamp=chain.state.timestamps[-1] + 1
    )
    assert block is not None
    assert block.proofs == ()
    coinbase = block.coinbase
    assert coinbase is not None
    assert tx.fee > 0
    assert coinbase.payload["amount"] == tx.fee
    assert chain.add_block(block) is not None
    assert chain.state.minted == minted_before + tx.fee


def test_heartbeat_blocks_take_one_transaction_each(
    live_chain: Any, protocol_accounts: Any
) -> None:
    """A heartbeat body is one transaction; the pool keeps the rest for the next."""
    chain = live_chain.chain
    alice = protocol_accounts["alice"].address
    bob = protocol_accounts["bob"].address
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    first = WalletService(chain.params, chain.state).build_transfer(
        live_chain.faucet, alice, COINS, fee=1_000
    )
    pool.add_transaction(first)
    second = WalletService(chain.params, pool.projection).build_transfer(
        live_chain.faucet, bob, COINS, fee=2_000
    )
    pool.add_transaction(second)
    miner = _builder(chain, protocol_accounts["carol"].keypair, pool)
    carried: list[int] = []
    for _ in range(2):
        block = miner.build(timestamp=chain.state.timestamps[-1] + 1)
        assert block is not None
        assert block.proofs == ()
        assert len(block.transactions) == 1
        assert block.coinbase is not None
        assert block.coinbase.payload["amount"] == block.transactions[0].fee
        assert chain.add_block(block) is not None
        pool.reset(chain.state)  # the node re-bases the pool after every block
        carried.append(block.transactions[0].nonce)
    # One transaction per block, in the pool's order: a sender's transfers stay
    # in nonce order, so the two faucet transfers land in two blocks.
    assert carried == [first.nonce, second.nonce]
    assert len(pool) == 0
    assert miner.build(timestamp=chain.state.timestamps[-1] + 1) is None


def test_a_proof_block_on_a_one_block_epoch_still_takes_the_pool(
    live_chain: Any, chain_match: Any, miner_keys: dict[str, Any], protocol_accounts: Any
) -> None:
    """The epoch's last block protects nothing, so a proof block flushes it."""
    chain = live_chain.chain
    match = chain_match(chain, epoch=3)
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    pool.add_proof(match.proof)
    pool.add_transaction(
        WalletService(chain.params, chain.state).build_transfer(
            live_chain.faucet, protocol_accounts["alice"].address, COINS
        )
    )
    winner = match.proof.winner
    block = _builder(chain, miner_keys[winner], pool).build(
        timestamp=chain.state.timestamps[-1] + 1
    )
    assert block is not None
    assert [proof.proof_id for proof in block.proofs] == [match.proof.proof_id]
    assert len(block.transactions) == 1
    assert pool.pending_transaction_count == 1, "the builder leaves the pool to the node"


def test_a_proof_block_leaves_a_transaction_for_every_block_the_epoch_has_left(
    live_chain: Any, protocol_accounts: Any
) -> None:
    """A block is the chain's clock, so the pool keeps one transaction per block left.

    Epoch 4 of testnet covers heights 20-24: a pool of three transactions fills
    the epoch exactly and rides in heartbeats instead, a pool deeper than the
    epoch is carried in full, and the epoch's last block flushes what is left
    because no later block of that epoch can be starved by it.
    """
    chain = live_chain.chain
    cases = {(3, 20): 0, (12, 20): 7, (3, 24): 3}
    for (count, height), expected in cases.items():
        pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
        for _ in range(count):
            pool.add_transaction(
                WalletService(chain.params, pool.projection).build_transfer(
                    live_chain.faucet, protocol_accounts["alice"].address, COINS
                )
            )
        builder = BlockBuilder(
            params=TESTNET,
            chain=chain,
            mempool=pool,
            keypair=protocol_accounts["carol"].keypair,
        )
        assert builder._transaction_budget(height=height) == expected, (count, height)


def test_a_bootstrap_block_takes_the_whole_pool(devnet_chain: Any, protocol_accounts: Any) -> None:
    """Before proofs are required the builder carries everything the scripts queued."""
    chain = devnet_chain
    faucet = faucet_keypair(chain.params.network_id)
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    for name in ("alice", "bob"):
        pool.add_transaction(
            WalletService(chain.params, pool.projection).build_transfer(
                faucet, protocol_accounts[name].address, COINS
            )
        )
    builder = BlockBuilder(
        params=chain.params, chain=chain, mempool=pool, keypair=protocol_accounts["carol"].keypair
    )
    block = builder.build(timestamp=chain.state.timestamps[-1] + 1)
    assert block is not None
    assert len(block.transactions) == 2


def test_a_proof_block_records_the_win(
    live_chain: Any, chain_match: Any, miner_keys: dict[str, Any]
) -> None:
    chain = live_chain.chain
    match = chain_match(chain, epoch=3)
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    pool.add_proof(match.proof)
    winner = match.proof.winner
    builder = _builder(chain, miner_keys[winner], pool)
    block = builder.build(timestamp=chain.state.timestamps[-1] + 1)
    assert block is not None
    assert [proof.proof_id for proof in block.proofs] == [match.proof.proof_id]
    assert block.header.miner == winner
    chain.add_block(block)
    state = chain.state
    assert match.proof.game_hash in state.proofs
    assert state.proofs[match.proof.game_hash].winner == winner
    assert state.matches[match.proof.match_id].epoch == 3
    stats = state.miner_stats[winner]
    assert stats.wins == 1
    assert stats.games == 1


def test_build_and_append_reports_a_refusal(live_chain: Any, protocol_accounts: Any) -> None:
    chain = live_chain.chain
    builder = _builder(chain, protocol_accounts["carol"].keypair)
    assert builder.build_and_append(timestamp=chain.state.timestamps[-1] + 1) is None
    assert chain.height == live_chain.chain.height


def test_the_builder_seals_against_the_declared_bits(protocol_accounts: Any) -> None:
    params = DEVNET.model_copy(update={"genesis_hash": None, "seal_bits": 8})
    genesis, state = build_genesis(params, timestamp=1_700_000_000)
    chain = Chain(params=params, genesis_block=genesis, genesis_state=state, book=None)
    builder = _builder(chain, protocol_accounts["carol"].keypair)
    block = builder.build(timestamp=1_700_000_001)
    assert block is not None
    assert block.header.seal_bits == 8
    assert seal_valid(block_hash(block.header), 8)
    assert block_size(block) > 0


def test_a_body_the_chain_refuses_is_priced_before_it_is_sealed(
    protocol_params: Any, protocol_book: Any, protocol_accounts: Any
) -> None:
    """The pool prices a swap marginally, the block at one clearing price (H-02).

    A round trip through one pool projects more native than the block pays for it,
    so a transfer that spends the projection is admitted by the mempool and
    refused by ``apply_block_body``. Before the fix the builder rebuilt that body
    on every poll -- every miner address, forever -- and the chain could not
    advance. It now prices the body itself and drops the transaction the chain
    named, so the swaps still land and the chain still moves.
    """
    params = protocol_params
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    carol = protocol_accounts["carol"]
    pool_id = derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)

    genesis, state = build_genesis(
        params,
        timestamp=1_700_000_000,
        miner=carol.address,
        allocations=(
            GenesisAllocation(alice.address, alice.keypair.public_key_hex, 10 * COINS),
            GenesisAllocation(
                alice.address, alice.keypair.public_key_hex, 20 * COINS, C960_ASSET_ID
            ),
            GenesisAllocation(bob.address, bob.keypair.public_key_hex, 100 * COINS),
            GenesisAllocation(bob.address, bob.keypair.public_key_hex, 100 * COINS, C960_ASSET_ID),
        ),
        pools=(
            GenesisPool(
                creator=alice.address,
                asset_a=NATIVE_ASSET,
                amount_a=10 * COINS,
                asset_b=C960_ASSET_ID,
                amount_b=20 * COINS,
            ),
        ),
        tokens=(
            TokenRecord(
                name=C960_VARIANT,
                variant=C960,
                owner=alice.address,
                registered_at_height=0,
            ),
        ),
    )
    chain = Chain(params=params, genesis_block=genesis, genesis_state=state, book=protocol_book)
    assert chain.height == 0

    def tx(keypair: Any, nonce: int, kind: TxType, payload: dict[str, object]) -> Transaction:
        unsigned = Transaction(
            network=params.network_id,
            type=kind,
            sender=encode_address(keypair.public_key_bytes, params),
            nonce=nonce,
            fee=params.min_fee,
            payload={"public_key": keypair.public_key_hex, **payload},
        )
        return sign_transaction(keypair, unsigned)

    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    out = tx(
        bob.keypair,
        0,
        TxType.SWAP,
        {
            "pool_id": pool_id,
            "amount_in": 1 * COINS,
            "min_amount_out": 0,
            "deadline_height": 10,
        },
    )
    back = tx(
        bob.keypair,
        1,
        TxType.SWAP,
        {
            "pool_id": pool_id,
            "asset_in": C960_ASSET_ID,
            "amount_in": 2 * COINS,
            "min_amount_out": 0,
            "deadline_height": 10,
        },
    )
    for item in (out, back):
        pool.add_transaction(item)
    # Bob spends every native unit the pool's own projection says the round trip
    # earned -- which is more than the block's single clearing price pays.
    projected = pool.projection.account(bob.address).balance
    spend = tx(
        bob.keypair,
        2,
        TxType.TRANSFER,
        {"to": alice.address, "amount": projected - params.min_fee},
    )
    pool.add_transaction(spend)

    chosen = tuple(pool.select_transactions(height=1))
    assert len(chosen) == 3
    scratch = chain.state.copy()
    scratch.height = 1
    scratch.timestamps = [*scratch.timestamps, 1_700_000_600]
    # A header stand-in: the rule under test reads the height and nothing else.
    header: Any = SimpleNamespace(height=1)
    with pytest.raises(BlockValidationError) as caught:
        apply_block_body(scratch, params, header, chosen, book=chain.book)
    # The failure names the transaction, which is what lets the builder drop it.
    assert caught.value.txid == txid(spend)

    builder = _builder(chain, carol.keypair, pool)
    block = builder.build(timestamp=1_700_000_600)
    assert block is not None
    assert [txid(item) for item in block.transactions] == [txid(out), txid(back)]
    assert not pool.has_transaction(txid(spend))
    chain.add_block(block)
    assert chain.height == 1
    assert chain.tip_hash == block_hash(block.header)


def test_a_body_carries_its_proofs_in_proof_id_order(live_chain: Any, chain_match: Any) -> None:
    """Groups are ordered within themselves; a body is ordered across them.

    2026-12-27: the builder took the weighed quota, then the custom-token
    extras, and concatenated the two. Every body the testnet node built for its
    standard miner carried a standard win beside a Chess960 extra whose proof id
    sorted first, ``_check_body`` refused the body ("proofs must be ordered by
    proof_id"), and the chain moved by heartbeats alone. The ids below are
    relabelled so the extra sorts *before* the weighed proof: that is the order
    the two selections produced on the live chain, and it has to come out
    sorted.
    """
    chain = live_chain.chain
    proof = chain_match(chain, epoch=3).proof
    earlier = proof.model_copy(update={"proof_id": "0f" * 32})
    later = proof.model_copy(update={"proof_id": "f0" * 32})
    # Quota first, extras second: each group sorted, the pair not.
    build = ordered_proofs((later,), (earlier,))
    assert [item.proof_id for item in build] == [earlier.proof_id, later.proof_id]
    assert ordered_proofs((), ()) == ()
    assert ordered_proofs((proof,)) == (proof,)


def test_a_proof_block_stays_under_the_block_cap_when_the_pool_is_full(
    live_chain: Any, chain_match: Any, miner_keys: dict[str, Any], protocol_accounts: Any
) -> None:
    """The body budget reserves the header, coinbase and proof bytes.

    On 2026-12-18 the testnet node stopped at height 573 while its mempool held
    more than the 1 MiB block cap. ``select_transactions`` filled that cap with
    the transactions' own bytes and the builder then added the header, coinbase
    and proof on top, so every proof-carrying block it built was refused as
    oversized. The builder retried the same candidate forever instead of moving
    the chain.
    """
    chain = live_chain.chain
    params = chain.params
    match = chain_match(chain, epoch=3)
    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    pool.add_proof(match.proof)
    for name in ("alice", "bob"):
        account = protocol_accounts[name]
        for _ in range(90):
            pool.add_transaction(
                WalletService(params, pool.projection).build_transfer(
                    account.keypair, live_chain.faucet_address, 1
                )
            )
    assert pool.transaction_bytes > params.max_block_bytes

    block = _builder(chain, miner_keys[match.proof.winner], pool).build(
        timestamp=chain.state.timestamps[-1] + 1
    )
    assert block is not None
    assert [proof.proof_id for proof in block.proofs] == [match.proof.proof_id]
    assert block.transactions
    assert block_size(block) <= params.max_block_bytes
    assert chain.add_block(block) is not None
    assert chain.height == 4
