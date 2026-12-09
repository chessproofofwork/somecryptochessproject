"""Pool maths, difficulty bounds and mempool bookkeeping (audit T-01).

Three small ledger surfaces that a test suite tends to exercise only on the happy
path: the DEX helpers round in the protocol's direction and refuse to divide by
nothing; ``Difficulty`` is the header's declared work and cannot be constructed out
of range; and the mempool's removals are idempotent, because a node pruning a
block's transactions will ask for some of them twice.

``test_dex.py`` and ``test_chain_state.py`` cover the flows these sit inside.
"""

from __future__ import annotations

import pytest

from sccp.chain.dex import removed_amounts
from sccp.chain.difficulty import MAX_SEAL_BITS, Difficulty
from sccp.chain.mempool import Mempool
from sccp.chain.state import State
from sccp.config import NetworkParams
from sccp.errors import MempoolError, StateError


def test_removing_what_is_not_pending_is_not_an_error() -> None:
    """A node that applies a block asks for its transactions and proofs again; that is fine."""
    pool = Mempool(params=_params(), tip_state=State(params=_params()), book=None)
    pool.remove_transaction("00" * 32)
    pool.remove_proof("00" * 32)
    assert pool.transactions == {}
    assert pool.proofs == {}


def test_a_proof_for_another_network_never_enters_the_pool(signed_match) -> None:
    """The mempool checks the network before it replays anything: it is the cheapest boundary."""
    params = signed_match.params
    pool = Mempool(params=params, tip_state=State(params=params), book=None)
    stranger = signed_match.proof.model_copy(update={"network": "testnet"})
    with pytest.raises(MempoolError, match="proof is for"):
        pool.add_proof(stranger)


def test_a_withdrawal_of_no_shares_pays_nothing() -> None:
    """Zero shares is not a rounding question: there is no claim to price."""
    assert removed_amounts(1_000, 2_000, 100, 0) == (0, 0)
    assert removed_amounts(1_000, 2_000, 0, 10) == (0, 0)
    # One share of a hundred pays a hundredth of each side, rounded up.
    assert removed_amounts(1_000, 2_000, 100, 1) == (10, 20)


def test_a_difficulty_must_declare_reachable_work() -> None:
    """Both knobs are header fields the miner chooses, so both bounds are enforced."""
    with pytest.raises(StateError, match="wins_required"):
        Difficulty(wins_required=0, seal_bits=1)
    with pytest.raises(StateError, match="seal_bits"):
        Difficulty(wins_required=1, seal_bits=MAX_SEAL_BITS + 1)


def _params() -> NetworkParams:
    """Devnet parameters, imported lazily so the module has one dependency."""
    from sccp.config import DEVNET

    return DEVNET
