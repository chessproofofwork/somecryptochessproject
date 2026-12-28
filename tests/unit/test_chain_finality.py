"""Epoch-boundary finality: attestations, threshold, reorg refusal and slashing."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from tests.support import load_test_genesis

from sccp.chain.block import block_hash, bootstrap_end_height, checkpoint_hash
from sccp.chain.chain import Chain
from sccp.chain.finality import (
    FinalityCheckpoint,
    eligible_weights,
    sign_attestation,
    threshold_reached,
    verify_attestations,
)
from sccp.chain.genesis import faucet_keypair
from sccp.chain.mempool import Mempool
from sccp.chain.state import epoch_end_height, epoch_of
from sccp.chain.tx import apply_transaction, sign_transaction, validate_transaction
from sccp.chess.openings import OpeningBook
from sccp.config import NetworkParams
from sccp.crypto.address import encode_address
from sccp.crypto.pq import hybrid_keypair_from_seed
from sccp.errors import FinalityError
from sccp.miner.block_builder import BlockBuilder
from sccp.node.finality import CheckpointWalker
from sccp.node.service import NodeService
from sccp.protocol.models import FinalitySet, Transaction, TxType
from sccp.wallet.service import WalletService

GENESIS_DIR = Path(__file__).resolve().parents[2] / "genesis"

COINS = 100_000_000


def _checkpoint(chain: Any, accounts: Any, height: int = 3) -> tuple[str, FinalitySet]:
    stored = chain.block_at_height(height)
    assert stored is not None
    block_hash_hex = checkpoint_hash(stored.header)
    attestations = tuple(
        sign_attestation(
            accounts[name].keypair,
            network=chain.params.network_id,
            height=height,
            block_hash=block_hash_hex,
            signer=accounts[name].address,
        )
        for name in ("alice", "bob")
    )
    return block_hash_hex, FinalitySet(
        height=height, block_hash=block_hash_hex, attestations=attestations
    )


def _mine(
    chain: Any,
    keypair: Any,
    *,
    finality: FinalitySet | None = None,
    transaction: Transaction | None = None,
    proof: Any = None,
    timestamp: int | None = None,
    pool: Mempool | None = None,
) -> Any:
    if pool is None:
        pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    if transaction is not None:
        pool.add_transaction(transaction)
    if proof is not None:
        pool.add_proof(proof)
    stamp = timestamp or chain.state.timestamps[-1] + 1
    block = BlockBuilder(
        params=chain.params,
        chain=chain,
        mempool=pool,
        keypair=keypair,
        finality=finality,
    ).build(timestamp=stamp)
    assert block is not None
    chain.add_block(block)
    return block


def _transfer(chain: Any, keypair: Any, to: str) -> Transaction:
    return WalletService(chain.params, chain.state).build_transfer(keypair, to, COINS)


def test_one_attestation_is_valid_but_below_the_two_thirds_threshold(
    live_chain: Any, protocol_accounts: Any
) -> None:
    chain = live_chain.chain
    assert epoch_end_height(3, chain.params) == 3
    _, full = _checkpoint(chain, protocol_accounts)
    partial = FinalitySet(
        height=full.height,
        block_hash=full.block_hash,
        attestations=(full.attestations[0],),
    )

    _mine(
        chain,
        live_chain.accounts["carol"].keypair,
        finality=partial,
        transaction=_transfer(
            chain, live_chain.accounts["alice"].keypair, live_chain.accounts["bob"].address
        ),
    )

    assert chain.height == 4
    assert chain.state.finalized_height == 0
    assert chain.tip.header.finality == partial
    assert threshold_reached(1, 2) is False


def test_two_of_two_attestations_finalise_the_checkpoint(
    live_chain: Any, protocol_accounts: Any
) -> None:
    chain = live_chain.chain
    block_hash_hex, full = _checkpoint(chain, protocol_accounts)

    _mine(
        chain,
        live_chain.accounts["carol"].keypair,
        finality=full,
        transaction=_transfer(
            chain, live_chain.accounts["alice"].keypair, live_chain.accounts["bob"].address
        ),
    )

    assert chain.state.finalized_height == 3
    assert chain.state.finalized_hash == block_hash_hex
    assert threshold_reached(2, 2) is True


def test_a_non_roster_signer_is_refused(live_chain: Any, protocol_accounts: Any) -> None:
    chain = live_chain.chain
    block_hash_hex, _ = _checkpoint(chain, protocol_accounts)
    outsider = sign_attestation(
        live_chain.faucet,
        network=chain.params.network_id,
        height=3,
        block_hash=block_hash_hex,
        signer=live_chain.faucet_address,
    )
    forged = FinalitySet(height=3, block_hash=block_hash_hex, attestations=(outsider,))

    with pytest.raises(FinalityError, match="not on the checkpoint roster"):
        _mine(
            chain,
            live_chain.accounts["carol"].keypair,
            finality=forged,
            transaction=_transfer(
                chain, live_chain.accounts["alice"].keypair, live_chain.accounts["bob"].address
            ),
        )


def test_a_finalised_checkpoint_refuses_a_heavier_conflicting_branch(
    live_chain: Any, protocol_accounts: Any, chain_match: Any
) -> None:
    chain = live_chain.chain
    _, full = _checkpoint(chain, protocol_accounts)
    _mine(
        chain,
        live_chain.accounts["carol"].keypair,
        finality=full,
        transaction=_transfer(
            chain, live_chain.accounts["alice"].keypair, live_chain.accounts["bob"].address
        ),
    )
    assert chain.state.finalized_height == 3

    # A branch that forks below the finalised checkpoint and then earns more
    # work: block 4 carries a real proof, unlike the heartbeat that finalised
    # the main branch.
    fork = Chain(
        params=chain.params,
        genesis_block=chain.genesis_block,
        genesis_state=chain.genesis_state,
        book=chain.book,
    )
    for height in (1, 2):
        stored = chain.block_at_height(height)
        assert stored is not None
        fork.add_block(stored.block)

    side3 = _mine(
        fork,
        live_chain.accounts["carol"].keypair,
        timestamp=chain.block_at_height(3).header.timestamp + 1,
    )
    match = chain_match(chain, epoch=3)
    winner = next(
        account for account in protocol_accounts.values() if account.address == match.proof.winner
    )
    side4 = _mine(
        fork,
        winner.keypair,
        proof=match.proof,
        timestamp=side3.header.timestamp + 1,
    )
    assert fork.tip.chain_work > chain.tip.chain_work

    old_tip = chain.tip_hash
    chain.add_block(side3)
    chain.add_block(side4)

    assert chain.tip_hash == old_tip
    assert chain.has(block_hash(side4.header)) is True


def test_the_node_collects_attestations_and_reports_the_finalised_height(
    live_chain: Any, protocol_accounts: Any
) -> None:
    chain = live_chain.chain
    service = NodeService(
        params=chain.params,
        chain=chain,
        mempool=Mempool(params=chain.params, tip_state=chain.state, book=chain.book),
    )
    checkpoint = service.latest_finality_checkpoint()
    assert checkpoint is not None and checkpoint.height == 3

    block_hash_hex, full = _checkpoint(chain, protocol_accounts)
    first = service.submit_finality_attestation(full.attestations[0])
    assert first.accepted and first.attested_weight == 1 and first.threshold_met is False
    second = service.submit_finality_attestation(full.attestations[1])
    assert second.threshold_met is True

    pending = service.finality_view()
    assert pending.finalized_height == 0
    assert pending.checkpoint is not None
    assert pending.checkpoint.block_hash == block_hash_hex
    assert pending.checkpoint.attested_weight == 2
    assert pending.checkpoint.threshold_met is True

    finality = service.finality_set_for_next_block(4)
    assert finality is not None
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    pool.add_transaction(
        _transfer(chain, live_chain.accounts["alice"].keypair, live_chain.accounts["bob"].address)
    )
    block = BlockBuilder(
        params=chain.params,
        chain=chain,
        mempool=pool,
        keypair=live_chain.accounts["carol"].keypair,
        finality=finality,
    ).build(timestamp=chain.state.timestamps[-1] + 1)
    assert block is not None
    assert service.ingest_block(block).accepted

    assert service.status().finalized_height == 3
    assert service.status().finalized_hash == block_hash_hex
    assert service.finality_set_for_next_block(5) is None


def test_a_collected_attestation_set_is_published_not_mutated(
    live_chain: Any, protocol_accounts: Any
) -> None:
    """The collected set grows by replacement, so a reader needs no lock.

    ``GET /v1/finality`` reads the set off a request thread while
    ``POST /v1/finality/attestations`` grows it. A reader that captured the
    tuple keeps exactly the set it saw; the next signature is published as a new
    object under the same key, signer-sorted, and re-submitting one is a no-op
    rather than a second entry.
    """
    chain = live_chain.chain
    service = NodeService(
        params=chain.params,
        chain=chain,
        mempool=Mempool(params=chain.params, tip_state=chain.state, book=chain.book),
    )
    checkpoint = service.latest_finality_checkpoint()
    assert checkpoint is not None
    _, full = _checkpoint(chain, protocol_accounts)
    key = (checkpoint.height, checkpoint.block_hash)

    service.submit_finality_attestation(full.attestations[0])
    held = service._finality_attestations[key]
    assert [entry.signer for entry in held] == [full.attestations[0].signer]

    repeat = service.submit_finality_attestation(full.attestations[0])
    assert repeat.duplicate is True
    assert service._finality_attestations[key] is held

    service.submit_finality_attestation(full.attestations[1])
    grown = service._finality_attestations[key]
    assert grown is not held, "the set was mutated under a reader's snapshot"
    assert [entry.signer for entry in grown] == sorted(entry.signer for entry in full.attestations)
    assert held == (full.attestations[0],)
    assert service._finality_attestations_for(checkpoint) == grown
    assert service.finality_view().checkpoint is not None


def test_finality_equivocation_forfeits_pending_rewards_and_resets_weight(
    live_chain: Any, protocol_accounts: Any
) -> None:
    chain = live_chain.chain
    block_hash_hex, _ = _checkpoint(chain, protocol_accounts)
    alice = protocol_accounts["alice"]
    first = sign_attestation(
        alice.keypair,
        network=chain.params.network_id,
        height=3,
        block_hash=block_hash_hex,
        signer=alice.address,
    )
    second = sign_attestation(
        alice.keypair,
        network=chain.params.network_id,
        height=3,
        block_hash="ab" * 32,
        signer=alice.address,
    )
    state = chain.state.copy()
    alice_account = state.ensure(alice.address)
    alice_account.immature = 10 * COINS
    alice_account.coinbase_queue = [(1, 10 * COINS)]
    # The token leg is unvested earnings too (audit M-08).
    alice_account.immature_assets["c960"] = 10 * COINS
    alice_account.asset_coinbase_queue = [(1, 10 * COINS, "c960")]
    state.stats(alice.address).wins = 7
    immature = alice_account.immature
    faucet = live_chain.faucet
    tx = Transaction(
        network=chain.params.network_id,
        type=TxType.SLASH_EQUIVOCATION,
        sender=live_chain.faucet_address,
        nonce=state.account(live_chain.faucet_address).nonce,
        fee=chain.params.min_fee,
        payload={
            "first": first.model_dump(mode="json"),
            "second": second.model_dump(mode="json"),
            "public_key": faucet.public_key_hex,
        },
    )
    signed = sign_transaction(faucet, tx)
    validate_transaction(signed, chain.params, state, height=4)
    burned = state.burned
    apply_transaction(state, signed, height=4)

    account = state.account(alice.address)
    assert account.immature == 0
    assert account.coinbase_queue == []
    assert account.immature_assets == {}
    assert account.asset_coinbase_queue == []
    assert state.stats(alice.address).wins == 0
    assert account.banned_until == 4 + chain.params.ban_blocks
    assert state.burned == burned + immature
    assert state.burned_assets == {"c960": 10 * COINS}
    assert alice.address not in state.witnesses

    same = sign_attestation(
        alice.keypair,
        network=chain.params.network_id,
        height=3,
        block_hash=block_hash_hex,
        signer=alice.address,
    )
    redundant = sign_transaction(
        faucet,
        tx.model_copy(
            update={
                "payload": {
                    **tx.payload,
                    "second": same.model_dump(mode="json"),
                }
            }
        ),
    )
    with pytest.raises(FinalityError, match="same block"):
        check_state = state.copy()
        check_state.ensure(live_chain.faucet_address).nonce = tx.nonce
        validate_transaction(redundant, chain.params, check_state, height=4)


def test_a_seat_slashed_at_the_checkpoint_cannot_attest_it(
    live_chain: Any, protocol_accounts: Any
) -> None:
    """A roster snapshot can outlive eligibility: the vote is refused, not fatal.

    The epoch record is built from the parent state before a boundary block's
    body runs (``block.py`` opens the epoch, then applies the transactions), so a
    ``slash_equivocation`` inside that block bans a seat the checkpoint's roster
    still names. The seat can still sign a perfectly valid checkpoint payload,
    which is why roster membership alone is not enough -- the weight table is
    recomputed against the checkpoint's own state. Indexing that table without a
    guard raised ``KeyError``, so one genuine signature from a slashed seat took
    down the connection instead of being refused.
    """
    chain = live_chain.chain
    params = chain.params
    bob = protocol_accounts["bob"]
    loaded = chain.block_at_height(3)
    assert loaded is not None
    assert epoch_end_height(3, params) == 3
    height = loaded.height
    epoch = epoch_of(height, params)
    block_hash_hex = checkpoint_hash(loaded.header)
    attestations = {
        name: sign_attestation(
            protocol_accounts[name].keypair,
            network=params.network_id,
            height=height,
            block_hash=block_hash_hex,
            signer=protocol_accounts[name].address,
        )
        for name in ("alice", "bob")
    }

    # The checkpoint's own state, as a boundary block leaves it when its body
    # bans a seat the opening snapshot had just named: ``block.py`` opens the
    # epoch first and applies the transactions afterwards.
    state = chain.state_of(loaded).copy()
    slash = sign_transaction(
        live_chain.faucet,
        Transaction(
            network=params.network_id,
            type=TxType.SLASH_EQUIVOCATION,
            sender=live_chain.faucet_address,
            nonce=state.account(live_chain.faucet_address).nonce,
            fee=params.min_fee,
            payload={
                "first": attestations["bob"].model_dump(mode="json"),
                "second": sign_attestation(
                    bob.keypair,
                    network=params.network_id,
                    height=height,
                    block_hash="ab" * 32,
                    signer=bob.address,
                ).model_dump(mode="json"),
                "public_key": live_chain.faucet.public_key_hex,
            },
        ),
    )
    validate_transaction(slash, params, state, height=height)
    apply_transaction(state, slash, height=height)

    # Bob is still on the roster the checkpoint carries, and carries no weight.
    assert bob.address in state.epochs[epoch].roster
    assert bob.address not in eligible_weights(state, height)

    checkpoint = FinalityCheckpoint(height=height, block_hash=block_hash_hex, state=state)
    with pytest.raises(FinalityError, match="carries no weight there"):
        verify_attestations(
            checkpoint,
            FinalitySet(
                height=height,
                block_hash=block_hash_hex,
                attestations=(attestations["alice"], attestations["bob"]),
            ),
            network=params.network_id,
            block_height=height + 1,
        )

    # Alice is the whole of the remaining weight, so the checkpoint still closes.
    result = verify_attestations(
        checkpoint,
        FinalitySet(
            height=height,
            block_hash=block_hash_hex,
            attestations=(attestations["alice"],),
        ),
        network=params.network_id,
        block_height=height + 1,
    )
    assert result.threshold_met
    assert result.total_weight == 1


def test_finality_state_survives_a_snapshot_round_trip(
    live_chain: Any, protocol_accounts: Any
) -> None:
    chain = live_chain.chain
    _, full = _checkpoint(chain, protocol_accounts)
    _mine(
        chain,
        live_chain.accounts["carol"].keypair,
        finality=full,
        transaction=_transfer(
            chain, live_chain.accounts["alice"].keypair, live_chain.accounts["bob"].address
        ),
    )
    restored = type(chain.state).from_snapshot(chain.params, chain.state.snapshot())
    assert restored.finalized_height == chain.state.finalized_height == 3
    assert restored.finalized_hash == chain.state.finalized_hash
    assert restored.state_root() == chain.state.state_root()


def test_a_checkpoint_older_than_the_attestation_window_is_refused(
    live_chain: Any, protocol_accounts: Any
) -> None:
    """The bound that makes ``retention.prune_epochs`` safe.

    An epoch record holds the roster a checkpoint is verified against, so the only
    way to prune records is to bound how old an attested checkpoint may be. The
    edge is inclusive: at exactly ``attestation_window_epochs`` the checkpoint
    still verifies, which is the record the sweep keeps.
    """
    chain = live_chain.chain
    block_hash_hex, full = _checkpoint(chain, protocol_accounts)
    params = chain.params
    checkpoint = FinalityCheckpoint(height=3, block_hash=block_hash_hex, state=chain.state)

    inside = 3 + params.attestation_window_epochs * params.epoch_length
    assert verify_attestations(
        checkpoint, full, network=params.network_id, block_height=inside
    ).threshold_met

    with pytest.raises(FinalityError, match="epochs old"):
        verify_attestations(
            checkpoint,
            full,
            network=params.network_id,
            block_height=inside + params.epoch_length,
        )


def test_one_third_is_not_a_quorum_and_two_thirds_is() -> None:
    assert threshold_reached(1, 3) is False
    assert threshold_reached(2, 3) is True


def test_a_walk_over_unmatched_epochs_replays_nothing_and_is_not_repeated(
    protocol_params: NetworkParams,
    protocol_book: OpeningBook,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The walk replays each old boundary, so it must not run once per poll.

    When no boundary has an eligible roster, ``latest_finality_checkpoint``
    walks every one of them back to genesis, and a boundary below the resident
    state window is replayed from the nearest snapshot: 46 replays and 5.4
    seconds of CPU at height 233 on the testnet, whose epochs are 5 blocks and
    whose first snapshot after genesis is at 200. The miner asks once a second,
    so the node spent more CPU than a core had, with no traffic at all -- the
    event loop starved, the health check timed out and the supervisor restarted
    a node that was only ever walking the same boundaries again.

    Two things are asserted here, because they answer two different walks. The
    *first* walk after a restart finds the caches empty, so it may not pay a
    replay to learn what the epoch record already says: an epoch that never
    opened a matchable roster is rosterless in every state it has, and the walk
    reads that from the tip instead of deriving it again. Every walk after it
    is answered by the branch it was computed on, and a boundary already judged
    to have no roster is not replayed at all. Both are asserted here by counting
    the replays themselves.
    """
    params = NetworkParams.model_validate({**protocol_params.model_dump(), "epoch_length": 5})
    genesis_block, genesis_state = load_test_genesis(GENESIS_DIR / "devnet.json", params)
    chain = Chain(
        params=params,
        genesis_block=genesis_block,
        genesis_state=genesis_state,
        book=protocol_book,
    )
    faucet = faucet_keypair("devnet")
    miner = hybrid_keypair_from_seed(bytes([0x2A]) * 32)
    miner_address = encode_address(miner.public_key_bytes, params)
    clock = chain.state.timestamps[-1]
    for _ in range(19):
        # The bootstrap window: these blocks owe no proof, and none of them
        # registers a witness, so no boundary has a roster to attest it.
        clock += params.target_block_seconds
        _mine(chain, miner, timestamp=clock)
    assert chain.state.finalized_height == 0

    replayed: list[int] = []
    walk_one_boundary = Chain.state_of
    walked: list[str] = []
    walk = CheckpointWalker._walk

    def counting(self: Chain, stored: Any, *args: Any, **kwargs: Any) -> Any:
        replayed.append(stored.height)
        return walk_one_boundary(self, stored, *args, **kwargs)

    def counting_walk(self: CheckpointWalker) -> Any:
        walked.append(self.chain.tip_hash)
        return walk(self)

    monkeypatch.setattr(Chain, "state_of", counting)
    monkeypatch.setattr(CheckpointWalker, "_walk", counting_walk)
    service = NodeService(
        params=params,
        chain=chain,
        mempool=Mempool(params=params, tip_state=chain.state, book=chain.book),
    )

    assert service.latest_finality_checkpoint() is None
    assert replayed == [], "an epoch that never opened a roster is judged without a replay"
    assert len(walked) == 1

    replayed.clear()
    assert service.latest_finality_checkpoint() is None
    assert replayed == [], "the second poll replayed the boundaries the first one judged"
    assert len(walked) == 1, "the second poll walked a branch the first one had already walked"

    for _ in range(5):
        # Heartbeat blocks past the bootstrap window carry one transaction each.
        clock += params.target_block_seconds
        _mine(chain, miner, timestamp=clock, transaction=_transfer(chain, faucet, miner_address))
    assert chain.height == 24

    replayed.clear()
    assert service.latest_finality_checkpoint() is None
    assert replayed == [], "the boundary the node had not judged needs no replay either"
    assert len(walked) == 2, "a new block must be walked exactly once"


def test_a_rosterless_stretch_does_not_replay_the_settled_boundary_per_block(
    protocol_params: NetworkParams,
    protocol_book: OpeningBook,
    protocol_accounts: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The checkpoint stops moving before the tip does, and must stop costing too.

    A fleet that stops committing availability leaves the recent boundaries
    rosterless, so the walk settles on an old checkpoint and keeps settling on it
    while the tip climbs. That boundary is the same one every block, but the tip
    it is looked up from is new every block, so the replay behind the answer is
    paid again every block -- the walk's cost, moved from the first poll to every
    poll after it, and growing with the chain exactly as before. The state a
    boundary produced is a property of the branch, so it is kept and a block that
    lands inside the epoch is answered from it.
    """
    params = NetworkParams.model_validate({**protocol_params.model_dump(), "epoch_length": 5})
    genesis_block, genesis_state = load_test_genesis(GENESIS_DIR / "devnet.json", params)
    chain = Chain(
        params=params,
        genesis_block=genesis_block,
        genesis_state=genesis_state,
        book=protocol_book,
    )
    faucet = faucet_keypair("devnet")
    miner = protocol_accounts["carol"].keypair
    seats = {"alice": "11" * 32, "bob": "22" * 32}
    alice = encode_address(protocol_accounts["alice"].keypair.public_key_bytes, params)

    # Fund and register both seats at once: nothing can be matched before
    # registration, and inside the bootstrap window a block still carries a
    # whole epoch's worth of transactions.
    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    for name in seats:
        keypair = protocol_accounts[name].keypair
        funded = encode_address(keypair.public_key_bytes, params)
        pool.add_transaction(
            WalletService(params, pool.projection).build_transfer(faucet, funded, 10 * COINS)
        )
        pool.add_transaction(
            WalletService(params, pool.projection).build_register(keypair, engine="mock-v1")
        )
    _mine(chain, miner, pool=pool)

    # A healthy fleet: commit availability and reveal once per epoch, which is
    # once per target epoch and so never a conflicting duplicate. Availability
    # names the epoch two ahead and the reveal the one after the next, so each
    # of the commits below opens the epoch it covers with a roster. This is also
    # the last stretch where a block may carry more than one transaction: past
    # the bootstrap window this miner has no proof, so its blocks are heartbeats
    # with a one-transaction body.
    while chain.height + 1 < bootstrap_end_height(params):
        pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
        if (chain.height + 1) % params.epoch_length == 0:
            epoch = epoch_of(chain.height + 1, params)
            for name, secret in seats.items():
                keypair = protocol_accounts[name].keypair
                pool.add_transaction(
                    WalletService(params, pool.projection).build_availability(
                        keypair, nonce_secret=secret, max_games=params.rounds_per_epoch
                    )
                )
                # A reveal may only name an epoch with a commitment behind it,
                # and the first epochs have none yet.
                if protocol_accounts[name].address in pool.projection.availability.get(
                    epoch + 1, {}
                ):
                    pool.add_transaction(
                        WalletService(params, pool.projection).build_reveal(
                            keypair, secret, epoch=epoch + 1
                        )
                    )
        if pool.pending_transaction_count == 0:
            pool.add_transaction(_transfer(chain, faucet, alice))
        _mine(chain, miner, pool=pool)

    # The fleet goes quiet. No availability is committed, so every boundary
    # after the last epoch it covered has nobody to attest it.
    for _ in range(4 * params.epoch_length):
        _mine(chain, miner, transaction=_transfer(chain, faucet, alice))
    rostered = max(epoch for epoch, record in chain.state.epochs.items() if record.matchable)
    assert rostered >= params.availability_lead, "the fleet never opened a roster"
    assert chain.state.epochs[rostered + 1].matchable is False
    assert chain.state.current_epoch() - rostered >= 2, "the walk must cross rosterless boundaries"
    assert chain.state.finalized_height == 0

    replayed: list[int] = []
    walk_one_boundary = Chain.state_of

    def counting(self: Chain, stored: Any, *args: Any, **kwargs: Any) -> Any:
        replayed.append(stored.height)
        return walk_one_boundary(self, stored, *args, **kwargs)

    monkeypatch.setattr(Chain, "state_of", counting)
    service = NodeService(
        params=params,
        chain=chain,
        mempool=Mempool(params=params, tip_state=chain.state, book=chain.book),
    )

    checkpoint = service.latest_finality_checkpoint()
    assert checkpoint is not None, "the walk did not reach the last rostered boundary"
    assert checkpoint.height == epoch_end_height(rostered, params)
    assert replayed == [checkpoint.height], "settling replays the boundary it settles on"

    for _ in range(3):
        # Blocks inside (or past) the quiet stretch: the newest rostered
        # boundary has not moved, so the answer and its state are still good.
        _mine(chain, miner, transaction=_transfer(chain, faucet, alice))
        replayed.clear()
        assert service.latest_finality_checkpoint() == checkpoint
        assert replayed == [], "a block replayed a settled boundary it did not move"


def test_a_matchable_boundary_is_replayed_once_and_then_remembered(
    live_chain: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shortcut rules epochs *out*; the checkpoint's own boundary is still read.

    The epoch record proves a rosterless boundary without a replay, but it cannot
    weigh a roster: the weights come from ``miner_stats`` in the state the
    boundary produced, so the boundary the walk settles on is replayed. That
    replay is the walk's irreducible cost and the reason the answer is memoised,
    so it is asserted to happen once per boundary rather than once per poll.
    """
    chain = live_chain.chain
    replayed: list[int] = []
    walk_one_boundary = Chain.state_of

    def counting(self: Chain, stored: Any, *args: Any, **kwargs: Any) -> Any:
        replayed.append(stored.height)
        return walk_one_boundary(self, stored, *args, **kwargs)

    monkeypatch.setattr(Chain, "state_of", counting)
    service = NodeService(
        params=chain.params,
        chain=chain,
        mempool=Mempool(params=chain.params, tip_state=chain.state, book=chain.book),
    )

    checkpoint = service.latest_finality_checkpoint()
    assert checkpoint is not None
    assert replayed == [checkpoint.height], "the settled boundary is replayed exactly once"

    replayed.clear()
    assert service.latest_finality_checkpoint() == checkpoint
    assert replayed == [], "a poll on the same tip replays nothing"


def test_a_new_block_invalidates_the_cached_checkpoint(
    live_chain: Any, protocol_accounts: Any
) -> None:
    """A cache for the tip must not survive the tip.

    ``latest_finality_checkpoint`` memoises its walk on the branch, so the block
    that arrives while the answer is cached has to make the node look again: a
    node attesting a checkpoint from the branch it used to be on is signing a
    block that is no longer the tip's. The reference is a node on the same chain
    that has never walked it.
    """
    chain = live_chain.chain
    service = NodeService(
        params=chain.params,
        chain=chain,
        mempool=Mempool(params=chain.params, tip_state=chain.state, book=chain.book),
    )
    first = service.latest_finality_checkpoint()
    assert first is not None and first.height == 3
    assert service.latest_finality_checkpoint() == first

    _mine(
        chain,
        live_chain.accounts["carol"].keypair,
        transaction=_transfer(
            chain, live_chain.accounts["alice"].keypair, live_chain.accounts["bob"].address
        ),
    )
    unwalked = NodeService(
        params=chain.params,
        chain=chain,
        mempool=Mempool(params=chain.params, tip_state=chain.state, book=chain.book),
    )
    assert service.latest_finality_checkpoint() == unwalked.latest_finality_checkpoint()


def _refuses(finality: FinalitySet, checkpoint: FinalityCheckpoint, **kwargs: Any) -> str:
    """The message ``verify_attestations`` refuses ``finality`` with."""
    with pytest.raises(FinalityError) as caught:
        verify_attestations(
            checkpoint,
            finality,
            network=kwargs.pop("network", checkpoint.state.network),
            block_height=kwargs.pop("block_height", finality.height + 1),
        )
    return str(caught.value)


def test_attestations_must_name_the_supplied_checkpoint(
    live_chain: Any, protocol_accounts: Any
) -> None:
    """The chain hands the verifier its own checkpoint; evidence for another one is silence."""
    chain = live_chain.chain
    block_hash_hex, full = _checkpoint(chain, protocol_accounts)
    other_height = FinalityCheckpoint(height=4, block_hash=block_hash_hex, state=chain.state)
    assert "different checkpoint" in _refuses(full, other_height)

    other_hash = FinalityCheckpoint(height=3, block_hash="ab" * 32, state=chain.state)
    assert "different checkpoint" in _refuses(full, other_hash)


def test_a_checkpoint_must_be_older_than_the_block_carrying_it(
    live_chain: Any, protocol_accounts: Any
) -> None:
    """A block cannot attest to itself: the hash it would attest includes the attestations."""
    chain = live_chain.chain
    block_hash_hex, full = _checkpoint(chain, protocol_accounts)
    checkpoint = FinalityCheckpoint(height=3, block_hash=block_hash_hex, state=chain.state)
    assert "older than the block" in _refuses(full, checkpoint, block_height=3)


def test_a_checkpoint_with_no_eligible_roster_cannot_finalise(
    live_chain: Any, protocol_accounts: Any
) -> None:
    """No roster is not "everyone agrees"; it is nothing to weigh (audit H-05)."""
    from dataclasses import replace as _replace

    chain = live_chain.chain
    block_hash_hex, full = _checkpoint(chain, protocol_accounts)
    empty = _replace(chain.state, epochs={})
    checkpoint = FinalityCheckpoint(height=3, block_hash=block_hash_hex, state=empty)
    assert "no eligible finality roster" in _refuses(full, checkpoint)


def test_each_attestation_is_checked_before_it_is_counted(
    live_chain: Any, protocol_accounts: Any
) -> None:
    """Network, checkpoint, duplicate and signature are four separate bindings."""

    chain = live_chain.chain
    block_hash_hex, full = _checkpoint(chain, protocol_accounts)
    checkpoint = FinalityCheckpoint(height=3, block_hash=block_hash_hex, state=chain.state)

    foreign = sign_attestation(
        protocol_accounts["alice"].keypair,
        network="testnet",
        height=3,
        block_hash=block_hash_hex,
        signer=protocol_accounts["alice"].address,
    )
    elsewhere = FinalitySet(height=3, block_hash=block_hash_hex, attestations=(foreign,))
    assert "this block is" in _refuses(elsewhere, checkpoint)

    wrong_block = full.attestations[0].model_copy(update={"block_hash": "ab" * 32})
    moved = FinalitySet(height=3, block_hash=block_hash_hex, attestations=(wrong_block,))
    assert "different checkpoint" in _refuses(moved, checkpoint)

    twice = FinalitySet(
        height=3,
        block_hash=block_hash_hex,
        attestations=(full.attestations[0], full.attestations[0]),
    )
    assert "attests twice" in _refuses(twice, checkpoint)

    shortened = full.attestations[0].model_copy(update={"signature": "00" * 8})
    broken = FinalitySet(height=3, block_hash=block_hash_hex, attestations=(shortened,))
    assert "does not verify" in _refuses(broken, checkpoint)

    impostor = sign_attestation(
        live_chain.faucet,
        network=chain.params.network_id,
        height=3,
        block_hash=block_hash_hex,
        signer=protocol_accounts["alice"].address,
    )
    forged = FinalitySet(height=3, block_hash=block_hash_hex, attestations=(impostor,))
    assert "does not verify" in _refuses(forged, checkpoint)


def test_a_roster_member_with_a_malformed_key_is_a_refusal_not_a_crash(
    live_chain: Any, protocol_accounts: Any
) -> None:
    chain = live_chain.chain
    block_hash_hex, full = _checkpoint(chain, protocol_accounts)
    record = chain.state.epochs[3]
    roster = dict(record.roster)
    seat = protocol_accounts["alice"].address
    roster[seat] = roster[seat].model_copy(update={"public_key": "zz"})
    from dataclasses import replace as _replace

    chain.state.epochs[3] = _replace(record, roster=roster)
    checkpoint = FinalityCheckpoint(height=3, block_hash=block_hash_hex, state=chain.state)
    assert "malformed key or signature" in _refuses(full, checkpoint)


def _equivocation_tx(state: Any, network: str, payload: dict[str, Any]) -> Transaction:
    """A ``slash_equivocation`` transaction carrying ``payload`` from an unrelated sender."""
    return Transaction(
        network=network,
        type=TxType.SLASH_EQUIVOCATION,
        sender=next(iter(state.accounts)),
        nonce=0,
        fee=state.params.min_fee,
        payload=payload,
    )


def test_equivocation_evidence_must_be_two_attestations_of_one_seat(
    live_chain: Any, protocol_accounts: Any
) -> None:
    """Slashing is irreversible, so every way the evidence can be wrong is an error.

    The two signatures are verified here rather than in the apply step: a bond may
    only be burned by evidence that actually proves a double signature.
    """
    from sccp.chain.finality import validate_equivocation

    chain = live_chain.chain
    block_hash_hex, _ = _checkpoint(chain, protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    state = chain.state.copy()

    def attestation(
        keypair: Any, signer: str, *, height: int = 3, block_hash: str = block_hash_hex
    ) -> dict[str, Any]:
        return sign_attestation(
            keypair,
            network=chain.params.network_id,
            height=height,
            block_hash=block_hash,
            signer=signer,
        ).model_dump(mode="json")

    first = attestation(alice.keypair, alice.address)
    second = attestation(alice.keypair, alice.address, block_hash="ab" * 32)

    def refuses(payload: dict[str, Any]) -> str:
        with pytest.raises(FinalityError) as caught:
            validate_equivocation(
                state, _equivocation_tx(state, chain.params.network_id, payload), 4
            )
        return str(caught.value)

    assert "unknown slash_equivocation payload fields" in refuses(
        {"first": first, "second": second, "note": "hi"}
    )
    assert "not a valid finality attestation" in refuses({"first": [], "second": second})
    assert "names two different signers" in refuses(
        {"first": first, "second": attestation(bob.keypair, bob.address, block_hash="ab" * 32)}
    )
    assert "same checkpoint height" in refuses(
        {
            "first": first,
            "second": attestation(alice.keypair, alice.address, height=2, block_hash="ab" * 32),
        }
    )
    foreign = {**first, "network": "testnet"}
    assert "another network" in refuses({"first": foreign, "second": second})
    assert "does not verify" in refuses(
        {"first": first, "second": attestation(bob.keypair, alice.address, block_hash="ab" * 32)}
    )
    nobody = "sccpt1nobody"
    assert "no registered public key" in refuses(
        {"first": {**first, "signer": nobody}, "second": {**second, "signer": nobody}}
    )


def test_a_token_win_carries_no_finality_weight(live_chain: Any) -> None:
    """Weight counts wins in the network's own variants, not in its tokens.

    ``MinerStats.wins`` keeps one number per miner, so a settled token game is
    counted there; ``token_wins`` marks the part of it that bought nothing, and
    :func:`eligible_weights` subtracts it. Without that split a mate-in-one
    token registered for one fee would mint a 2/3 quorum out of games nobody had
    to play -- audit H-05's zero-cost identity hole, one registration later.

    The roster runs under the public floor of zero, because that is where the
    attack pays: under devnet's floor of one the rigged seat keeps its vote
    whatever it won.
    """
    chain = live_chain.chain
    state = chain.state.copy()
    state.params = chain.params.model_copy(update={"finality_min_weight": 0})
    params = state.params
    epoch = state.current_epoch()
    record = state.epochs[epoch]
    assert record is not None and record.matchable
    height = epoch_end_height(epoch, params)
    honest, rigged = sorted(record.roster)[:2]

    state.stats(honest).wins = 3
    state.stats(rigged).wins = 9
    state.stats(rigged).token_wins = 9

    weights = eligible_weights(state, height)
    assert weights[honest] == 3
    assert weights[rigged] == 0
    total = sum(weights.values())
    assert not threshold_reached(weights[rigged], total)
    assert threshold_reached(weights[honest], total)

    # A win the network's own variant settled keeps its weight: the subtraction
    # is the token's, not the roster's.
    state.stats(rigged).token_wins = 0
    assert eligible_weights(state, height)[rigged] == 9
