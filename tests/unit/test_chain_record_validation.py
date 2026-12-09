"""Ledger record validation: accounts, pools, swaps and HTLCs (audit T-01).

Every one of these records is written by a transaction, snapshotted to disk and
read back by a node that has to trust nothing it did not compute. So each
``from_dict`` re-checks what its constructor checked: a snapshot is an input like
any other, and a hand-edited one must be refused at load rather than become a
negative balance two blocks later.

``test_chain_state.py`` covers the flows that build these records; this module is
their validation surface.
"""

from __future__ import annotations

import pytest

from sccp.chain.state import Account, HtlcRecord, Pool, SwapCommitment
from sccp.errors import StateError


def test_an_account_holds_non_negative_integers_only() -> None:
    with pytest.raises(StateError, match="must be a non-negative integer"):
        Account(balance=-1)
    with pytest.raises(StateError, match="must be a non-negative integer"):
        Account(nonce=True)
    with pytest.raises(StateError, match="keys must be asset ids"):
        Account(assets={"": 1})
    with pytest.raises(StateError, match="amounts must be non-negative"):
        Account(assets={"ab" * 32: -1})
    with pytest.raises(StateError, match="amounts must be non-negative"):
        Account(immature_assets={"ab" * 32: True})


def test_a_restored_account_is_checked_like_a_new_one() -> None:
    """A snapshot is an input: the same bounds apply to a document read off disk."""
    Account.from_dict(
        {
            "balance": 1,
            "immature": 0,
            "nonce": 0,
            "engine": None,
            "variant": "standard",
            "public_key": None,
            "coinbase_queue": [[1, 2]],
            "asset_coinbase_queue": [[1, 2, "ab" * 32]],
        }
    )
    for document, message in (
        ({"balance": "1"}, "must be an integer"),
        ({"engine": 7}, "must be a string or null"),
        ({"coinbase_queue": 1}, "must be a list"),
        ({"coinbase_queue": [[1]]}, "pairs"),
        ({"assets": 1}, "must be an object"),
        ({"assets": {"": 1}}, "keys must be asset ids"),
        ({"assets": {"ab" * 32: -1}}, "amounts must be non-negative"),
        ({"asset_coinbase_queue": 1}, "must be a list"),
        ({"asset_coinbase_queue": [[1, 2]]}, "asset_coinbase_queue entries"),
    ):
        with pytest.raises(StateError, match=message):
            Account.from_dict(document)


def test_a_restored_pool_must_be_internally_consistent() -> None:
    """A pool's reserve and share fields are consensus numbers, so each is checked on load."""
    pool = Pool(
        pool_id="ab" * 32,
        asset_a="",
        asset_b="cd" * 32,
        reserve_a=10,
        reserve_b=20,
        total_shares=10,
        shares={"sccpt1alice": 10},
    )
    document = pool.as_dict()
    assert Pool.from_dict(pool.pool_id, document) == pool
    for key, value in (("reserve_a", -1), ("total_shares", "ten"), ("shares", 1)):
        with pytest.raises(StateError):
            Pool.from_dict(pool.pool_id, {**document, key: value})


def test_a_restored_swap_commitment_checks_its_own_id() -> None:
    """The id is the hash of the record, so a mismatched pair is a corrupt snapshot."""
    with pytest.raises(StateError, match="lowercase hex digest"):
        SwapCommitment.from_dict("ab", {})
    with pytest.raises(StateError):
        SwapCommitment.from_dict("ab" * 32, {"amount": -1})


def test_a_restored_htlc_checks_its_own_id() -> None:
    with pytest.raises(StateError):
        HtlcRecord.from_dict("ab", {})
