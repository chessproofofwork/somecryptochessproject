"""Commit-reveal swaps: pre-trade privacy on top of the clearing auction.

``swap_commit`` publishes a digest of an order; the later ``swap`` carries the
salt that makes the digest match. These tests pin the properties that make that
worth doing and the rules that keep it safe to run:

- the commitment hides the pool, side, size, floor and deadline, and the reveal
  cannot change any of them;
- a reveal is valid only in a *later* block than its commitment, so a block's
  transaction order cannot make one valid or invalid;
- a record is single use and expires, so commitments cannot grow state forever;
- the state root changes only when a commitment exists, so a chain that never
  uses this feature keeps the roots it had.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from sccp.chain import dex
from sccp.chain.block import HEADER_VERSION, apply_block_body
from sccp.chain.dex import NATIVE_ASSET
from sccp.chain.dex import pool_id as derive_pool_id
from sccp.chain.state import ZERO_HASH, State, SwapCommitment, TokenRecord
from sccp.chain.tx import (
    MAX_SWAP_DEADLINE_BLOCKS,
    TxFailure,
    apply_transaction,
    sign_transaction,
    validate_transaction,
)
from sccp.config import C960, C960_ASSET_ID, C960_VARIANT, DEVNET
from sccp.crypto.address import encode_address
from sccp.errors import (
    BlockValidationError,
    StateError,
    TxValidationError,
    WalletServiceError,
)
from sccp.protocol.models import BlockHeader, Transaction, TxType
from sccp.wallet.service import WalletService

COINS = 100_000_000
HEIGHT = 5
START = 1_700_000_000
SALT = "5a" * 32
OTHER_SALT = "a5" * 32


def _state(accounts: Mapping[str, Any]) -> State:
    state = State(params=DEVNET, height=HEIGHT - 1, timestamps=[START])
    state.tokens[C960_VARIANT] = TokenRecord(
        name=C960_VARIANT,
        variant=C960,
        owner=next(iter(accounts.values())).address,
        registered_at_height=0,
    )
    for account in accounts.values():
        entry = state.ensure(account.address)
        entry.public_key = account.keypair.public_key_hex
        entry.balance = 1_000 * COINS
        entry.assets[C960_ASSET_ID] = 100 * COINS
    return state


def _tx(keypair: Any, kind: TxType, nonce: int, payload: dict[str, object]) -> Transaction:
    unsigned = Transaction(
        network=DEVNET.network_id,
        type=kind,
        sender=encode_address(keypair.public_key_bytes, DEVNET),
        nonce=nonce,
        fee=DEVNET.min_fee,
        payload={"public_key": keypair.public_key_hex, **payload},
    )
    return sign_transaction(keypair, unsigned)


def _commit(
    keypair: Any,
    commitment: str,
    *,
    expires: int = HEIGHT + 10,
    nonce: int = 0,
) -> Transaction:
    return _tx(
        keypair,
        TxType.SWAP_COMMIT,
        nonce,
        {"commitment": commitment, "expires_at_height": expires},
    )


def _reveal(
    keypair: Any,
    pool_id: str,
    *,
    amount_in: int,
    min_amount_out: int = 0,
    deadline: int = HEIGHT + 10,
    salt: str = SALT,
    asset_in: str | None = None,
    nonce: int = 0,
) -> Transaction:
    payload: dict[str, object] = {
        "pool_id": pool_id,
        "amount_in": amount_in,
        "min_amount_out": min_amount_out,
        "deadline_height": deadline,
        "salt": salt,
    }
    if asset_in is not None:
        payload["asset_in"] = asset_in
    return _tx(keypair, TxType.SWAP, nonce, payload)


def _commitment_for(
    keypair: Any,
    pool_id: str,
    *,
    amount_in: int,
    min_amount_out: int = 0,
    deadline: int = HEIGHT + 10,
    salt: str = SALT,
    asset_in: str | None = None,
) -> str:
    return dex.swap_commitment(
        sender=encode_address(keypair.public_key_bytes, DEVNET),
        pool_id=pool_id,
        asset_in=asset_in or NATIVE_ASSET,
        amount_in=amount_in,
        min_amount_out=min_amount_out,
        deadline_height=deadline,
        salt=salt,
    )


def _apply(state: State, tx: Transaction, *, height: int = HEIGHT) -> None:
    validate_transaction(tx, DEVNET, state, height=height)
    apply_transaction(state, tx, height=height)


def _reason(state: State, tx: Transaction, *, height: int = HEIGHT) -> TxFailure:
    with pytest.raises(TxValidationError) as excinfo:
        validate_transaction(tx, DEVNET, state, height=height)
    return excinfo.value.reason


def _pool(state: State, alice: Any) -> str:
    """Create the ZQWX/C960 pool ``_state`` funds, and return its id."""
    _apply(
        state,
        _tx(
            alice.keypair,
            TxType.CREATE_POOL,
            0,
            {"asset_b": C960_ASSET_ID, "amount_a": 10 * COINS, "amount_b": 20 * COINS},
        ),
    )
    return derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)


def _header(state: State, height: int, timestamp: int) -> BlockHeader:
    return BlockHeader(
        version=HEADER_VERSION,
        network=DEVNET.network_id,
        height=height,
        prev_hash=ZERO_HASH,
        merkle_root=ZERO_HASH,
        state_root=ZERO_HASH,
        roster_root=ZERO_HASH,
        timestamp=timestamp,
        epoch=0,
        beacon_hash=ZERO_HASH,
        wins_required=DEVNET.wins_required,
        seal_bits=0,
        seal_nonce=0,
        miner=next(iter(state.accounts)),
    )


def _advance(state: State, height: int) -> State:
    """A child state at ``height`` with a timestamp history the block can use."""
    child = state.copy()
    child.height = height
    child.timestamps = [START, START + height]
    return child


# -- the commitment digest ----------------------------------------------------


def test_the_commitment_is_a_deterministic_digest_of_the_whole_order() -> None:
    order: dict[str, Any] = {
        "sender": "zc1" + "ab" * 32,
        "pool_id": "cd" * 32,
        "asset_in": NATIVE_ASSET,
        "amount_in": 7,
        "min_amount_out": 3,
        "deadline_height": 42,
        "salt": SALT,
    }
    commitment = dex.swap_commitment(**order)
    assert len(commitment) == 64 and commitment == commitment.lower()
    assert dex.swap_commitment(**order) == commitment
    # Every term is covered: changing any one of them renames the commitment.
    for key, value in (
        ("sender", "zc1" + "ba" * 32),
        ("pool_id", "dc" * 32),
        ("asset_in", "ef" * 32),
        ("amount_in", 8),
        ("min_amount_out", 4),
        ("deadline_height", 43),
        ("salt", OTHER_SALT),
    ):
        assert dex.swap_commitment(**{**order, key: value}) != commitment, key


def test_a_salt_must_be_one_canonical_spelling() -> None:
    order: dict[str, Any] = {
        "sender": "zc1" + "ab" * 32,
        "pool_id": "cd" * 32,
        "asset_in": NATIVE_ASSET,
        "amount_in": 1,
        "min_amount_out": 0,
        "deadline_height": 42,
    }
    for salt in ("", "ab" * 31, "AB" * 32, "zz" * 32, "  " + "ab" * 31):
        with pytest.raises(StateError, match="salt"):
            dex.swap_commitment(**{**order, "salt": salt})


# -- the commit ---------------------------------------------------------------


def test_a_commitment_stores_no_order_terms(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    pool_id = _pool(state, alice)

    commitment = _commitment_for(bob.keypair, pool_id, amount_in=COINS, min_amount_out=7)
    _apply(state, _commit(bob.keypair, commitment))

    record = state.swap_commits[commitment]
    assert record.sender == bob.address
    assert record.committed_at_height == HEIGHT
    assert record.expires_at_height == HEIGHT + 10
    # What the chain holds is a digest and three integers: no pool, no size.
    assert set(record.as_dict()) == {"sender", "expires_at_height", "committed_at_height"}
    assert pool_id not in record.as_dict().values()
    assert state.account(bob.address).balance == 1_000 * COINS - DEVNET.min_fee


def test_a_commitment_is_bounded_on_both_sides_and_needs_a_fee(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    bob = protocol_accounts["bob"]
    commitment = "11" * 32

    assert _reason(state, _commit(bob.keypair, commitment, expires=HEIGHT)) is TxFailure.WINDOW
    distant = _commit(bob.keypair, commitment, expires=HEIGHT + MAX_SWAP_DEADLINE_BLOCKS + 1)
    assert _reason(state, distant) is TxFailure.WINDOW
    last = _commit(bob.keypair, commitment, expires=HEIGHT + MAX_SWAP_DEADLINE_BLOCKS)
    validate_transaction(last, DEVNET, state, height=HEIGHT)

    assert _reason(state, _commit(bob.keypair, "ab" * 31)) is TxFailure.SCHEMA
    unknown = _tx(
        bob.keypair,
        TxType.SWAP_COMMIT,
        0,
        {"commitment": commitment, "expires_at_height": HEIGHT + 1, "pool_id": "cd" * 32},
    )
    assert _reason(state, unknown) is TxFailure.SCHEMA

    broke = _state(protocol_accounts)
    broke.ensure(bob.address).balance = 0
    assert _reason(broke, _commit(bob.keypair, commitment)) is TxFailure.BALANCE


def test_a_live_commitment_cannot_be_committed_again(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    bob = protocol_accounts["bob"]
    commitment = "22" * 32
    _apply(state, _commit(bob.keypair, commitment, expires=HEIGHT + 2, nonce=0))
    assert _reason(state, _commit(bob.keypair, commitment, nonce=1)) is TxFailure.DUPLICATE
    # Once the record can no longer be revealed, the same digest is usable again.
    validate_transaction(
        _commit(bob.keypair, commitment, nonce=1, expires=HEIGHT + 4),
        DEVNET,
        state,
        height=HEIGHT + 3,
    )


# -- the reveal ---------------------------------------------------------------


def test_a_reveal_executes_the_committed_order_and_spends_the_record(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    pool_id = _pool(state, alice)

    commitment = _commitment_for(bob.keypair, pool_id, amount_in=COINS, min_amount_out=1 * COINS)
    _apply(state, _commit(bob.keypair, commitment, nonce=0))
    reveal = _reveal(bob.keypair, pool_id, amount_in=COINS, min_amount_out=1 * COINS, nonce=1)
    _apply(state, reveal, height=HEIGHT + 1)

    assert commitment not in state.swap_commits
    assert state.asset_balance(bob.address, C960_ASSET_ID) > 100 * COINS
    assert state.pools[pool_id].reserve_a == 11 * COINS


def test_a_reveal_without_a_live_commitment_is_refused(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    pool_id = _pool(state, alice)

    assert _reason(state, _reveal(bob.keypair, pool_id, amount_in=COINS)) is TxFailure.WINDOW
    # A commitment for another salt is not a commitment for this reveal.
    _apply(state, _commit(bob.keypair, _commitment_for(bob.keypair, pool_id, amount_in=COINS)))
    changed = _reveal(bob.keypair, pool_id, amount_in=COINS, salt=OTHER_SALT, nonce=1)
    assert _reason(state, changed) is TxFailure.WINDOW
    # ... and a malformed salt is a schema failure, not a missing record.
    malformed = _reveal(bob.keypair, pool_id, amount_in=COINS, salt="nope", nonce=1)
    assert _reason(state, malformed) is TxFailure.SCHEMA


def test_a_reveal_cannot_change_a_term_the_commitment_covered(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    pool_id = _pool(state, alice)
    _apply(state, _commit(bob.keypair, _commitment_for(bob.keypair, pool_id, amount_in=COINS)))

    for tampered in (
        _reveal(bob.keypair, pool_id, amount_in=2 * COINS, nonce=1),
        _reveal(bob.keypair, pool_id, amount_in=COINS, min_amount_out=1, nonce=1),
        _reveal(bob.keypair, pool_id, amount_in=COINS, deadline=HEIGHT + 11, nonce=1),
        _reveal(bob.keypair, pool_id, amount_in=COINS, asset_in=C960_ASSET_ID, nonce=1),
    ):
        assert _reason(state, tampered) is TxFailure.WINDOW


def test_a_reveal_must_be_mined_after_its_commitment(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    pool_id = _pool(state, alice)
    _apply(state, _commit(bob.keypair, _commitment_for(bob.keypair, pool_id, amount_in=COINS)))

    same_block = _reveal(bob.keypair, pool_id, amount_in=COINS, nonce=1)
    assert _reason(state, same_block, height=HEIGHT) is TxFailure.WINDOW
    later = _reveal(bob.keypair, pool_id, amount_in=COINS, nonce=1)
    validate_transaction(later, DEVNET, state, height=HEIGHT + 1)


def test_the_expiry_bounds_the_reveal_and_is_what_the_prune_uses(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    pool_id = _pool(state, alice)
    commitment = _commitment_for(bob.keypair, pool_id, amount_in=COINS)
    _apply(state, _commit(bob.keypair, commitment, expires=HEIGHT + 2))

    stale = _reveal(bob.keypair, pool_id, amount_in=COINS, deadline=HEIGHT + 10, nonce=1)
    assert _reason(state, stale, height=HEIGHT + 3) is TxFailure.WINDOW
    # At the expiry height itself the record is still live and still prunable to
    # nothing; one block later it is gone.
    assert state.expire_swap_commits(HEIGHT + 2) == 0
    assert commitment in state.swap_commits
    assert state.expire_swap_commits(HEIGHT + 3) == 1
    assert state.swap_commits == {}


# -- state, snapshots and blocks ----------------------------------------------


def test_commitments_reach_the_state_root_only_when_there_are_some(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    bob = protocol_accounts["bob"]
    assert "swap_commits" not in state.snapshot()
    plain = state.state_root()

    commitment = "33" * 32
    _apply(state, _commit(bob.keypair, commitment))
    after = state.snapshot()
    assert after["swap_commits"] == {
        commitment: {
            "sender": bob.address,
            "expires_at_height": HEIGHT + 10,
            "committed_at_height": HEIGHT,
        }
    }
    # The record is consensus state: it moves the root, so a node that skipped it
    # could not produce this block's state_root.
    assert state.state_root() != plain
    assert state.copy().snapshot() == after
    restored = State.from_snapshot(DEVNET, after)
    assert restored.swap_commits == state.swap_commits
    assert restored.state_root() == state.state_root()
    # Pruning every record returns the *document* to its commitment-free shape;
    # the fee the commit paid is the only lasting difference.
    state.expire_swap_commits(HEIGHT + 11)
    assert "swap_commits" not in state.snapshot()
    assert state.state_root() != plain


def test_a_malformed_record_is_refused_rather_than_stored() -> None:
    with pytest.raises(StateError, match="sender"):
        SwapCommitment(sender="", expires_at_height=2, committed_at_height=1)
    with pytest.raises(StateError, match="non-negative"):
        SwapCommitment(sender="zc1abc", expires_at_height=-1, committed_at_height=1)
    with pytest.raises(StateError, match="before it is committed"):
        SwapCommitment(sender="zc1abc", expires_at_height=1, committed_at_height=2)
    with pytest.raises(StateError, match="32-byte"):
        SwapCommitment.from_dict(
            "ab", {"sender": "zc1abc", "expires_at_height": 1, "committed_at_height": 0}
        )
    with pytest.raises(StateError, match="sender"):
        SwapCommitment.from_dict("ab" * 32, {"expires_at_height": 1, "committed_at_height": 0})


def test_a_block_carries_a_commit_and_executes_it_in_a_later_block(
    protocol_accounts: Mapping[str, Any],
) -> None:
    """The real block path: commit in one block, reveal in the next."""
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    pool_id = _pool(state, alice)
    commitment = _commitment_for(bob.keypair, pool_id, amount_in=COINS, min_amount_out=1 * COINS)

    first = _advance(state, HEIGHT)
    apply_block_body(
        first,
        DEVNET,
        _header(first, HEIGHT, START + HEIGHT),
        (_commit(bob.keypair, commitment, nonce=0),),
        (),
    )
    assert commitment in first.swap_commits

    second = _advance(first, HEIGHT + 1)
    reveal = _reveal(bob.keypair, pool_id, amount_in=COINS, min_amount_out=1 * COINS, nonce=1)
    apply_block_body(second, DEVNET, _header(second, HEIGHT + 1, START + HEIGHT + 1), (reveal,), ())
    assert second.swap_commits == {}
    assert second.asset_balance(bob.address, C960_ASSET_ID) > 100 * COINS


def test_a_block_cannot_commit_and_reveal_in_one_block_in_either_order(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    pool_id = _pool(state, alice)
    commitment = _commitment_for(bob.keypair, pool_id, amount_in=COINS)
    commit = _commit(bob.keypair, commitment, nonce=0)
    reveal = _reveal(bob.keypair, pool_id, amount_in=COINS, nonce=1)

    for ordered in ((commit, reveal), (reveal, commit)):
        work = _advance(state, HEIGHT)
        with pytest.raises(BlockValidationError):
            apply_block_body(work, DEVNET, _header(work, HEIGHT, START + HEIGHT), ordered, ())


def test_an_expired_commitment_is_pruned_by_the_block_that_follows_it(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    bob = protocol_accounts["bob"]
    commitment = "55" * 32
    applied = _advance(state, HEIGHT)
    apply_block_body(
        applied,
        DEVNET,
        _header(applied, HEIGHT, START + HEIGHT),
        (_commit(bob.keypair, commitment, expires=HEIGHT + 1),),
        (),
    )
    assert commitment in applied.swap_commits
    # The next block opens after the expiry, so the record is gone before any of
    # its transactions run and a late reveal cannot bring it back.
    following = _advance(applied, HEIGHT + 2)
    apply_block_body(following, DEVNET, _header(following, HEIGHT + 2, START + HEIGHT + 2), (), ())
    assert following.swap_commits == {}


def test_a_mempool_will_not_queue_a_reveal_behind_its_commitment(
    protocol_accounts: Mapping[str, Any],
) -> None:
    """Admission projects the next block, so a pending commit is already there.

    ``sccp dex swap --private`` therefore has to wait for its commitment's block
    rather than submitting both at once -- and a node that received both in that
    order refuses the second with a window error instead of holding a pair that
    no block could carry.
    """
    from sccp.chain.mempool import Mempool
    from sccp.errors import MempoolError

    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    pool_id = _pool(state, alice)
    pool = Mempool(DEVNET, state)

    commitment = _commitment_for(bob.keypair, pool_id, amount_in=COINS)
    pool.add_transaction(_commit(bob.keypair, commitment, nonce=0))
    pending_reveal = _reveal(bob.keypair, pool_id, amount_in=COINS, nonce=1)
    with pytest.raises(MempoolError, match="later block"):
        pool.add_transaction(pending_reveal)

    # Mine the commit, then the same reveal is admissible.
    tipped = state.copy()
    tipped.height = HEIGHT
    applied = _commit(bob.keypair, commitment, nonce=0)
    apply_transaction(tipped, applied, height=HEIGHT)
    waiting = Mempool(DEVNET, tipped)
    waiting.add_transaction(_reveal(bob.keypair, pool_id, amount_in=COINS, nonce=1))
    assert waiting.pending_transaction_count == 1
    selected = waiting.select_transactions(height=HEIGHT + 1)
    assert [tx.type for tx in selected] == [TxType.SWAP]


# -- the wallet builders ------------------------------------------------------


def test_the_wallet_builds_both_halves_of_a_private_swap(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    pool_id = _pool(state, alice)
    wallet = WalletService(DEVNET, state)

    commit = wallet.build_swap_commit(
        bob.keypair,
        pool_id=pool_id,
        asset_in=None,
        amount_in=COINS,
        min_amount_out=1 * COINS,
        salt=SALT,
    )
    assert commit.type is TxType.SWAP_COMMIT
    assert set(commit.payload) == {"commitment", "expires_at_height", "public_key"}
    _apply(state, commit)
    assert commit.payload["commitment"] in state.swap_commits

    reveal = wallet.build_swap(
        bob.keypair,
        pool_id=pool_id,
        asset_in=None,
        amount_in=COINS,
        min_amount_out=1 * COINS,
        salt=SALT,
    )
    assert reveal.payload["salt"] == SALT
    _apply(state, reveal, height=HEIGHT + 1)
    assert state.swap_commits == {}
    assert state.asset_balance(bob.address, C960_ASSET_ID) > 100 * COINS


def test_the_wallet_refuses_a_commitment_it_could_not_reveal(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    pool_id = _pool(state, alice)
    wallet = WalletService(DEVNET, state)
    order: dict[str, Any] = {
        "pool_id": pool_id,
        "asset_in": None,
        "amount_in": COINS,
        "min_amount_out": 0,
    }

    with pytest.raises(WalletServiceError, match="salt"):
        wallet.build_swap_commit(bob.keypair, salt="nope", **order)
    with pytest.raises(WalletServiceError, match="expiring"):
        wallet.build_swap_commit(bob.keypair, salt=SALT, expires_at_height=state.height, **order)
    with pytest.raises(WalletServiceError, match="outlive"):
        wallet.build_swap_commit(
            bob.keypair,
            salt=SALT,
            expires_at_height=state.height + MAX_SWAP_DEADLINE_BLOCKS + 1,
            **order,
        )
    with pytest.raises(WalletServiceError, match="deadline"):
        wallet.build_swap_commit(
            bob.keypair,
            salt=SALT,
            deadline_height=state.height + MAX_SWAP_DEADLINE_BLOCKS + 1,
            **order,
        )
    with pytest.raises(WalletServiceError, match="positive"):
        wallet.build_swap_commit(bob.keypair, salt=SALT, **{**order, "amount_in": 0})
    with pytest.raises(WalletServiceError, match="negative"):
        wallet.build_swap_commit(bob.keypair, salt=SALT, **{**order, "min_amount_out": -1})
    with pytest.raises(WalletServiceError, match="salt"):
        wallet.build_swap(bob.keypair, salt="nope", **order)
