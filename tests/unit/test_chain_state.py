"""Ledger state: epochs, balances, commitments and snapshots (plan 5.11)."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from sccp.chain import retention
from sccp.chain.state import (
    Account,
    HtlcRecord,
    HtlcStatus,
    State,
    SwapCommitment,
    TokenRecord,
    epoch_end_height,
    epoch_of,
    epoch_start_height,
    first_matchable_epoch,
)
from sccp.chain.state_tree import StateTree
from sccp.config import DEVNET, MAINNET, NetworkParams, VariantParams, derive_variant_asset_id
from sccp.crypto.address import encode_address
from sccp.crypto.pq import hybrid_keypair_from_seed
from sccp.errors import StateError
from sccp.protocol.beacon import commitment
from sccp.protocol.models import Availability, Beacon, RosterMember

ALICE = "sccpt1qz4metcfj6spestnykg7dxh5q95nz70jducmanvg"
BOB = "sccpt1qzg85eqh9as0t9z86sq02n7k5ug54cd0uu6mkp0s"


def _state() -> State:
    return State(params=DEVNET, height=0, timestamps=[1_700_000_000])


def _cold_root(state: State) -> str:
    """The root rebuilt from the leaves that exist, ignoring the cached tree.

    This is the invariant the incremental tree has to satisfy: whatever the
    dirty set says, the committed root must be the one a fresh tree over the
    current ledger produces. Every mutation test compares against it.
    """
    leaves = {address: state.leaf_value(address) for address in state.accounts}
    for pool_id in state.pools:
        leaves[f"pool:{pool_id}"] = state.leaf_value(f"pool:{pool_id}")
    for htlc_id in state.htlcs:
        leaves[f"htlc:{htlc_id}"] = state.leaf_value(f"htlc:{htlc_id}")
    for swap_commit in state.swap_commits:
        leaves[f"swap_commit:{swap_commit}"] = state.leaf_value(f"swap_commit:{swap_commit}")
    for name in state.tokens:
        leaves[f"token:{name}"] = state.leaf_value(f"token:{name}")
    if state.finalized_height > 0:
        leaves["finality"] = state.leaf_value("finality")
    present = {key: value for key, value in leaves.items() if value is not None}
    return StateTree.from_leaves(present).root_hex


def _miners(params: NetworkParams, count: int) -> list[str]:
    """``count`` distinct addresses for ``params``, derived from fixed seeds."""
    return [
        encode_address(hybrid_keypair_from_seed(bytes([index]) * 32).public_key_bytes, params)
        for index in range(1, count + 1)
    ]


def _beacon(params: NetworkParams, epoch: int) -> Beacon:
    """A beacon for ``epoch``; ``open_epoch`` stores it without checking it."""
    return Beacon(network=params.network_id, epoch=epoch, hash="11" * 32, block_hash="22" * 32)


def _matchable_state(params: NetworkParams, addresses: Sequence[str]) -> State:
    """A tip state where ``addresses`` are registered, committed and revealed.

    The epoch it sets up is :func:`first_matchable_epoch`, the earliest one a
    network can pair in, and every miner commits ``rounds_per_epoch`` games.
    """
    epoch = first_matchable_epoch(params)
    state = State(params=params, height=epoch * params.epoch_length, timestamps=[1_700_000_000])
    state.availability[epoch] = {}
    state.reveals[epoch] = {}
    for index, address in enumerate(addresses, start=1):
        account = state.ensure(address)
        account.public_key = f"{index:02x}" * 1985
        account.engine = "mock-v1"
        state.availability[epoch][address] = Availability(
            network=params.network_id,
            miner=address,
            epoch=epoch,
            max_games=params.rounds_per_epoch,
            commitment=commitment(address, epoch, f"{index:02x}" * 32),
        )
        state.reveals[epoch][address] = f"{index:02x}" * 32
    return state


def test_epoch_arithmetic_and_its_refusals() -> None:
    """Epoch bounds are half-open, and a negative height is refused.

    These assertions used to sit after the ``return`` that ends
    :func:`_matchable_state`, where they never ran: ``mypy --warn-unreachable``
    reported the block as dead code (audit T-02).
    """
    assert epoch_of(0, DEVNET) == 0
    assert epoch_of(3, DEVNET) == 3
    assert epoch_of(4, MAINNET) == 0
    assert epoch_of(40, MAINNET) == 2
    assert epoch_start_height(2, MAINNET) == 40
    assert epoch_end_height(2, MAINNET) == 59
    assert epoch_end_height(0, DEVNET) == 0
    assert first_matchable_epoch(DEVNET) == DEVNET.availability_lead
    for helper in (epoch_of, epoch_start_height):
        with pytest.raises(StateError):
            helper(-1, DEVNET)


def test_state_rejects_negative_height_minted_and_burned() -> None:
    with pytest.raises(StateError, match="height"):
        State(params=DEVNET, height=-1)
    with pytest.raises(StateError, match="minted"):
        State(params=DEVNET, minted=-1)
    with pytest.raises(StateError, match="burned"):
        State(params=DEVNET, burned=-1)


def test_account_defaults_and_rejections() -> None:
    assert Account().total == 0
    with pytest.raises(StateError):
        Account(balance=-1)
    with pytest.raises(StateError):
        Account(nonce=True)


def test_account_lookup_does_not_store_until_ensure() -> None:
    state = _state()
    assert state.account(ALICE).balance == 0
    assert ALICE not in state.accounts
    state.ensure(ALICE).balance = 5
    assert state.account(ALICE).balance == 5


def test_state_root_tracks_balances() -> None:
    state = _state()
    empty = state.state_root()
    state.ensure(ALICE).balance = 1
    first = state.state_root()
    assert first != empty
    state.ensure(BOB).balance = 1
    assert state.state_root() != first
    alice = state.ensure(ALICE)
    alice.balance = 0
    bob = state.ensure(BOB)
    bob.balance = 0
    assert state.state_root() != empty, "a zeroed leaf is still a leaf"
    assert state.state_root() == _cold_root(state)


def test_credit_coinbase_matures_after_the_configured_delay() -> None:
    state = _state()
    state.credit_coinbase(ALICE, 1_000, 10)
    assert state.account(ALICE).immature == 1_000
    assert state.account(ALICE).balance == 0
    assert state.minted == 1_000
    maturity = DEVNET.coinbase_maturity
    assert state.release_matured(10 + maturity - 1) == 0
    assert state.release_matured(10 + maturity) == 1_000
    assert state.account(ALICE).balance == 1_000
    assert state.account(ALICE).immature == 0
    assert state.spendable(ALICE) == 1_000
    assert state.release_matured(10 + maturity + 1) == 0


def test_release_matured_releases_accounts_and_entries_independently() -> None:
    state = _state()
    maturity = DEVNET.coinbase_maturity
    state.credit_coinbase(ALICE, 1_000, 10)
    state.credit_coinbase(ALICE, 2_000, 11)
    state.credit_coinbase(BOB, 3_000, 10)
    assert state.minted == 6_000

    assert state.release_matured(10 + maturity - 1) == 0
    assert state.release_matured(10 + maturity) == 4_000
    alice = state.account(ALICE)
    assert alice.balance == 1_000
    assert alice.immature == 2_000
    assert alice.coinbase_queue == [(11, 2_000)]
    bob = state.account(BOB)
    assert bob.balance == 3_000
    assert bob.immature == 0
    assert bob.coinbase_queue == []

    assert state.release_matured(11 + maturity - 1) == 0
    assert state.release_matured(11 + maturity) == 2_000
    assert state.account(ALICE).balance == 3_000
    assert state.account(ALICE).immature == 0
    assert state.account(ALICE).coinbase_queue == []


def test_credit_coinbase_ignores_zero_and_rejects_negative() -> None:
    state = _state()
    state.credit_coinbase(ALICE, 0, 1)
    assert state.minted == 0
    with pytest.raises(StateError):
        state.credit_coinbase(ALICE, -1, 1)


def test_open_epoch_records_an_unmatchable_early_epoch() -> None:
    state = _state()
    record = state.open_epoch(0, beacon=None, height=0)
    assert record.matchable is False
    assert record.roster == {}
    assert state.roster_for(0) == {}
    assert record.roster_root == State.roster_root_of({})


def test_open_epoch_closes_the_previous_epoch() -> None:
    state = _state()
    state.open_epoch(0, beacon=None, height=0)
    second = state.open_epoch(1, beacon=None, height=1)
    assert state.epochs[0].ended_at_height == 0
    assert second.ended_at_height is None


def test_roster_root_commits_key_and_quota() -> None:
    def root(key: str, games: int) -> str:
        return State.roster_root_of(
            {ALICE: RosterMember(public_key=key, engine="mock-v1", max_games=games)}
        )

    assert root("11" * 1985, 3) != root("11" * 1985, 4)
    assert root("11" * 1985, 3) != root("22" * 1985, 3)
    assert root("11" * 1985, 3) == root("11" * 1985, 3)


def test_snapshot_round_trip_preserves_the_ledger() -> None:
    state = _state()
    state.ensure(ALICE).balance = 42
    state.credit_coinbase(ALICE, 7, 0)
    state.burned = 9
    state.open_epoch(0, beacon=None, height=0)
    state.tip_hash = "ab" * 32
    restored = State.from_snapshot(DEVNET, state.snapshot())
    assert restored.state_root() == state.state_root()
    assert restored.minted == 7
    assert restored.burned == 9
    assert sorted(restored.epochs) == [0]
    assert restored.tip_hash == "ab" * 32
    assert restored.timestamps == state.timestamps
    assert restored.account(ALICE).immature == 7


def test_a_debt_is_repaired_to_zero_and_then_round_trips() -> None:
    """A negative balance is a debt the ledger cannot even write down (audit C-01).

    The old applier subtracted a fee the sender did not have, which left
    ``balance`` negative in a live ``State`` while ``Account`` refuses to
    construct such a value -- so the node could not load its own snapshot after
    a restart. ``repair_negative_balances`` is the scheduled half of that fix:
    it clamps the debt to zero at the network's upgrade height, which makes the
    ledger representable again.
    """
    state = _state()
    state.ensure(ALICE).balance = 5
    state.ensure(BOB).balance = -DEVNET.min_fee
    with pytest.raises(StateError):  # the ledger cannot write the debt down
        Account(balance=state.account(BOB).balance)

    assert state.repair_negative_balances() == 1
    assert state.account(BOB).balance == 0
    assert state.account(ALICE).balance == 5
    assert state.state_root() == _cold_root(state)

    # The repaired ledger survives the round trip that used to fail.
    restored = State.from_snapshot(DEVNET, state.snapshot())
    assert restored.state_root() == state.state_root()
    assert restored.account(BOB).balance == 0

    # Idempotent, so every later block calls it without changing a root.
    assert state.repair_negative_balances() == 0
    assert state.state_root() == restored.state_root()


def test_the_burn_counter_is_not_a_state_root_leaf() -> None:
    """The reduced balances commit the burn; the display counter must not fork the chain."""
    state = _state()
    before = state.state_root()
    state.burned = 9
    assert state.state_root() == before


def test_closed_htlc_records_are_reclaimed_only_once_buried() -> None:
    """A closed lock leaves the trie at a deterministic burial depth (L-04)."""
    state = _state()
    locked = HtlcRecord(
        htlc_id="11" * 32,
        sender=ALICE,
        beneficiary=BOB,
        hashlock="22" * 32,
        timelock_height=50,
        amount=7,
        created_at_height=5,
    )
    claimed = HtlcRecord(
        htlc_id="33" * 32,
        sender=ALICE,
        beneficiary=BOB,
        hashlock="44" * 32,
        timelock_height=50,
        amount=7,
        created_at_height=5,
        status=HtlcStatus.CLAIMED,
        closed_at_height=10,
        preimage="55" * 32,
    )
    refunded = HtlcRecord(
        htlc_id="66" * 32,
        sender=ALICE,
        beneficiary=BOB,
        hashlock="77" * 32,
        timelock_height=50,
        amount=7,
        created_at_height=5,
        status=HtlcStatus.REFUNDED,
        closed_at_height=12,
    )
    state.htlcs[locked.htlc_id] = locked
    state.htlcs[claimed.htlc_id] = claimed
    state.htlcs[refunded.htlc_id] = refunded
    for record in (locked, claimed, refunded):
        state.mark_htlc(record.htlc_id)
    assert state.state_root() == _cold_root(state)

    # The boundary: closed at 10, still readable at 10 + retention - 1 ...
    assert state.reclaim_closed_htlcs(10 + 1_000 - 1, retention=1_000) == 0
    assert set(state.htlcs) == {locked.htlc_id, claimed.htlc_id, refunded.htlc_id}

    # ... and gone at 10 + retention, while the locked record always stays and
    # the record closed two blocks later waits for its own burial height.
    assert state.reclaim_closed_htlcs(10 + 1_000, retention=1_000) == 1
    assert set(state.htlcs) == {locked.htlc_id, refunded.htlc_id}
    assert state.state_root() == _cold_root(state)
    assert state.reclaim_closed_htlcs(12 + 1_000, retention=1_000) == 1
    assert set(state.htlcs) == {locked.htlc_id}
    assert state.state_root() == _cold_root(state)

    # A non-positive window is a caller bug, not a rule that deletes live locks.
    with pytest.raises(StateError):
        state.reclaim_closed_htlcs(20_000, retention=0)


def _swap_commitment(*, expires_at_height: int) -> SwapCommitment:
    return SwapCommitment(sender=ALICE, expires_at_height=expires_at_height, committed_at_height=0)


def _token_record() -> TokenRecord:
    asset = derive_variant_asset_id("dragonchess", "DRG", 8, "standard")
    variant = VariantParams(
        name="dragonchess",
        rules="chess",
        ruleset="standard",
        asset=asset,
        symbol="DRG",
        display_name="Dragon Chess",
        subsidy=40,
        halving_interval=10,
        max_supply=100,
        min_plies=1,
    )
    return TokenRecord(
        name="dragonchess",
        variant=variant,
        owner=ALICE,
        registered_at_height=7,
        initial_supply=123,
    )


def test_registered_tokens_are_committed_and_survive_a_snapshot() -> None:
    state = _state()
    record = _token_record()
    state.tokens[record.name] = record
    asset = record.variant.asset
    assert asset is not None
    state.credit_asset(ALICE, asset, record.initial_supply)
    before = state.state_root()

    restored = State.from_snapshot(DEVNET, state.snapshot())
    assert restored.state_root() == before
    restored_record = restored.tokens["dragonchess"]
    assert restored_record == record
    assert restored.variant("dragonchess") == record.variant
    assert restored.variant_for_asset(asset) == record.variant
    assert restored.variant_params()["dragonchess"] == record.variant
    assert "dragonchess" in restored.variant_names()
    assert restored.asset_balance(ALICE, asset) == record.initial_supply


def test_snapshot_without_tokens_restores_an_empty_registry() -> None:
    state = _state()
    document = state.snapshot()
    document.pop("tokens", None)
    restored = State.from_snapshot(DEVNET, document)
    assert restored.tokens == {}


def test_snapshot_rejects_a_token_that_shadows_a_built_in() -> None:
    """The built-in variant path still exists for legacy networks and tests."""
    variant = VariantParams(
        name="dragonchess",
        rules="chess",
        ruleset="standard",
        asset=derive_variant_asset_id("dragonchess", "FAKE", 8, "standard"),
        symbol="FAKE",
        display_name="Fake Dragon",
        subsidy=1,
        min_plies=1,
        opening_book="none",
    )
    params = NetworkParams.model_validate(
        {**DEVNET.model_dump(), "variants": [variant.model_dump()]}
    )
    state = State(params=params)
    document = state.snapshot()
    document["tokens"] = {
        "dragonchess": TokenRecord(
            name="dragonchess",
            variant=variant,
            owner=ALICE,
            registered_at_height=1,
        ).as_dict()
    }
    with pytest.raises(StateError, match="cannot redefine built-in variant"):
        State.from_snapshot(params, document)


def test_snapshot_rejects_two_tokens_with_the_same_asset_id() -> None:
    state = _state()
    document = state.snapshot()
    first = _token_record()
    second_variant = first.variant.model_copy(
        update={
            "name": "dragonchess2",
            "symbol": "DRG2",
            "display_name": "Dragon Chess 2",
        }
    )
    second = TokenRecord(
        name="dragonchess2",
        variant=second_variant,
        owner=ALICE,
        registered_at_height=8,
    )
    document["tokens"] = {
        first.name: first.as_dict(),
        second.name: second.as_dict(),
    }
    with pytest.raises(StateError, match="reuses asset id"):
        State.from_snapshot(DEVNET, document)


def test_snapshot_without_a_burned_counter_restores_it_as_zero() -> None:
    """A snapshot written before 0.33.0 still restores; the new counter starts at zero."""
    state = _state()
    document = state.snapshot()
    document.pop("burned")
    restored = State.from_snapshot(DEVNET, document)
    assert restored.burned == 0


def test_copy_is_independent() -> None:
    state = _state()
    copy = state.copy()
    copy.ensure(ALICE).balance = 1
    copy.height = 9
    assert state.account(ALICE).balance == 0
    assert state.height == 0


def test_a_copied_epoch_owns_its_end_height_and_shares_its_sealed_tables() -> None:
    """An epoch record is cloned shallowly: only ``ended_at_height`` is ever written.

    The roster, the commitments, the quotas and the beacon are built where the
    epoch opens and never edited again, so a second state needs its own record
    object and nothing more. Deep-copying an epoch per epoch per block was the
    other half of what ``State.copy`` spent on the live testnet chain.
    """
    state = _state()
    state.open_epoch(0, beacon=None, height=0)
    copy = state.copy()
    original = state.epochs[0]
    cloned = copy.epochs[0]
    assert cloned is not original, "the copy must own the record"
    assert cloned.roster is original.roster, "the sealed tables are shared"

    copy.close_tip_epoch()
    assert cloned.ended_at_height == 0
    assert original.ended_at_height is None, "closing the copy closed the original epoch"


def test_from_snapshot_rejects_a_foreign_network() -> None:
    state = _state()
    with pytest.raises(StateError, match="snapshot is for 'devnet'"):
        State.from_snapshot(MAINNET, state.snapshot())


def test_the_incremental_root_always_matches_a_cold_rebuild() -> None:
    """Every leaf kind: the cached tree must equal a tree built from the leaves."""
    state = _state()
    assert state.state_root() == _cold_root(state) == State(params=DEVNET).state_root()

    steps = [
        lambda: setattr(state.ensure(ALICE), "balance", 100),
        lambda: setattr(state.ensure(BOB), "balance", 40),
        lambda: state.credit_coinbase(ALICE, 60, 0),
        lambda: state.release_matured(DEVNET.coinbase_maturity),
        lambda: state.credit_asset(ALICE, "ab" * 32, 7),
        lambda: state.debit_asset(ALICE, "ab" * 32, 3),
        lambda: state.swap_commits.__setitem__("cd" * 32, _swap_commitment(expires_at_height=5)),
        lambda: state.mark_swap_commit("cd" * 32),
        lambda: state.tokens.__setitem__(_token_record().name, _token_record()),
        lambda: state.mark_token(_token_record().name),
        lambda: state.expire_swap_commits(6),
        lambda: setattr(state, "height", 3),
        lambda: setattr(state, "finalized_height", 3),
        lambda: setattr(state, "finalized_hash", "ef" * 32),
        lambda: state.mark_finality(),
    ]
    for index, step in enumerate(steps):
        step()
        assert state.state_root() == _cold_root(state), f"step {index} diverged from a cold rebuild"


def test_reading_the_root_twice_changes_nothing() -> None:
    state = _state()
    state.ensure(ALICE).balance = 5
    first = state.state_root()
    assert state.state_root() == first
    assert state.leaf_count() == 1
    assert len(state._tree) == 1


def test_a_copy_shares_the_tree_without_sharing_its_outcome() -> None:
    state = _state()
    state.ensure(ALICE).balance = 10
    parent_root = state.state_root()
    child = state.copy()
    assert child._tree is state._tree, "an immutable tree should be shared, not rebuilt"
    child.ensure(ALICE).balance = 999
    child.ensure(BOB).balance = 1
    assert child.state_root() != parent_root
    assert state.state_root() == parent_root, "the child must not touch its parent"
    assert state.account(ALICE).balance == 10
    assert child.state_root() == _cold_root(child)


def test_a_restored_snapshot_reaches_the_same_cold_root() -> None:
    state = _state()
    state.ensure(ALICE).balance = 10
    state.credit_coinbase(ALICE, 5, 0)
    state.tokens[_token_record().name] = _token_record()
    state.mark_token(_token_record().name)
    state.height = 2
    state.finalized_height = 2
    state.finalized_hash = "ab" * 32
    state.mark_finality()
    root = state.state_root()
    restored = State.from_snapshot(DEVNET, state.snapshot())
    assert restored.state_root() == root
    assert restored.state_root() == _cold_root(restored)
    assert restored.leaf_count() == state.leaf_count()


def test_a_leaf_added_behind_the_dirty_set_still_reaches_the_root() -> None:
    """The count guard: a direct registry write must not leave a stale root."""
    state = _state()
    state.ensure(ALICE).balance = 1
    state.state_root()
    record = _token_record()
    state.tokens[record.name] = record
    assert state.state_root() == _cold_root(state)


def _epoch_state(epoch_length: int) -> State:
    """A state with availability and a reveal committed for epochs 0, 1 and 2."""
    params = DEVNET.model_copy(update={"epoch_length": epoch_length})
    state = State(params=params, height=epoch_length * 2, timestamps=[1_700_000_000])
    for epoch in (0, 1, 2):
        state.availability[epoch] = {
            ALICE: Availability(
                network=params.network_id,
                miner=ALICE,
                epoch=epoch,
                max_games=3,
                commitment="ab" * 32,
            )
        }
        state.reveals[epoch] = {ALICE: "cd" * 32}
    return state


def test_epoch_commitments_are_pruned_once_their_epoch_has_opened() -> None:
    """L-07: raw availability/reveal entries die with the epoch that consumed them.

    ``open_epoch`` is the only reader: it turns these entries into the epoch's
    roster, quotas and beacon, and every later reader uses that record. One epoch
    of retention keeps the entries for the epoch that is opening now.
    """
    state = _epoch_state(epoch_length=5)
    assert set(state.availability) == {0, 1, 2}

    # Height 10 is epoch 2 with a retention of one: epochs 0 and 1 are dead.
    assert retention.prune_epoch_commitments(state, 10, retention_epochs=1) == 2
    assert set(state.availability) == {2}
    assert set(state.reveals) == {2}

    # Nothing else to do at the same height, and one more epoch retires epoch 2.
    assert retention.prune_epoch_commitments(state, 10, retention_epochs=1) == 0
    assert retention.prune_epoch_commitments(state, 15, retention_epochs=1) == 1
    assert state.availability == {}
    assert state.reveals == {}

    with pytest.raises(StateError):
        retention.prune_epoch_commitments(state, 15, retention_epochs=0)


def test_the_pruning_sweeps_agree_across_nodes_and_change_no_root() -> None:
    """L-07: the sweeps are a function of state and height, and not of the root."""
    params = DEVNET.model_copy(update={"epoch_length": 5})
    state = _epoch_state(epoch_length=5)
    state.ensure(ALICE).balance = 10  # a real leaf, so the root is not the empty tree
    twin = State.from_snapshot(params, state.snapshot())
    root = state.state_root()
    assert twin.state_root() == root

    assert retention.prune_epoch_commitments(state, 20, retention_epochs=1) == 3
    assert retention.prune_epoch_commitments(twin, 20, retention_epochs=1) == 3
    assert state.snapshot() == twin.snapshot()

    # Neither map is a leaf of ``state_root``: the sweep changes what a node
    # remembers, not the root its blocks commit, which is what makes it safe.
    assert state.state_root() == root
