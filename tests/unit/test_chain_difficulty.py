"""Difficulty schedule and the seal target (PROTOCOL.md sections 12-13)."""

from __future__ import annotations

import pytest

from sccp.chain.difficulty import (
    MAX_SEAL_BITS,
    WIN_UNIT,
    Difficulty,
    block_work,
    earned_block_work,
    expected_interval_seconds,
    initial_difficulty,
    next_difficulty,
    recent_timestamp_window,
    seal_valid,
)
from sccp.config import DEVNET, MAINNET, TESTNET, NetworkParams
from sccp.errors import StateError
from sccp.protocol.beacon import MTP_WINDOW


def _params(**overrides: object) -> NetworkParams:
    return TESTNET.model_copy(update=overrides)


def _window(params: NetworkParams, start: int, step_seconds: int) -> list[int]:
    return [start + index * step_seconds for index in range(params.retarget_interval)]


def test_work_counts_k_and_the_seal() -> None:
    assert block_work(0, 1) == 1 + WIN_UNIT
    assert block_work(4, 3) == 16 + 3 * WIN_UNIT
    assert Difficulty(wins_required=2, seal_bits=1).work == 2 + 2 * WIN_UNIT
    for bad in (-1, MAX_SEAL_BITS + 1):
        with pytest.raises(StateError):
            block_work(bad, 1)
    with pytest.raises(StateError):
        block_work(0, 0)
    with pytest.raises(StateError):
        Difficulty(wins_required=0, seal_bits=0)


def test_earned_work_credits_the_chess_term_only_for_carried_proofs() -> None:
    """A proofless block earns its seal work; the k term is for real proofs."""
    assert earned_block_work(0, 1, 0) == 1
    assert earned_block_work(0, 1, 1) == 1 + WIN_UNIT
    assert earned_block_work(4, 3, 0) == 16
    assert earned_block_work(4, 3, 2) == 16
    assert earned_block_work(4, 3, 3) == 16 + 3 * WIN_UNIT
    assert earned_block_work(4, 3, 0) < earned_block_work(4, 3, 3)
    with pytest.raises(StateError):
        earned_block_work(0, 0, 0)
    with pytest.raises(StateError):
        earned_block_work(-1, 1, 1)


def test_initial_difficulty_reads_the_network() -> None:
    assert initial_difficulty(DEVNET) == Difficulty(
        wins_required=DEVNET.wins_required, seal_bits=DEVNET.seal_bits
    )


def test_seal_target_covers_the_declared_bits() -> None:
    assert seal_valid("ff" * 32, 0) is True
    assert seal_valid("00" + "ff" * 31, 8) is True
    assert seal_valid("01" + "ff" * 31, 8) is False
    with pytest.raises(StateError):
        seal_valid("ff" * 32, MAX_SEAL_BITS + 1)
    with pytest.raises(StateError):
        seal_valid("not-hex", 8)


def test_expected_interval_uses_the_first_and_last_sample() -> None:
    assert expected_interval_seconds(TESTNET) == TESTNET.target_block_seconds * 9


def test_retargeting_is_disabled_for_devnet() -> None:
    parent = Difficulty(wins_required=1, seal_bits=0)
    assert (
        next_difficulty(
            DEVNET,
            parent,
            height=DEVNET.retarget_interval,
            timestamps=_window(DEVNET, 1_700_000_000, 10_000),
        )
        == parent
    )


def test_a_retarget_without_its_window_is_an_error() -> None:
    """A short list is a schedule the caller cannot evaluate, not a no-op.

    The old behaviour -- carry the parent's difficulty forward -- is what froze
    mainnet's difficulty while a light client retargeted (audit H-01).
    """
    parent = Difficulty(wins_required=3, seal_bits=4)
    params = _params()
    assert next_difficulty(params, parent, height=5, timestamps=_window(params, 0, 1)) == parent
    with pytest.raises(StateError, match="retarget at height"):
        next_difficulty(params, parent, height=params.retarget_interval, timestamps=[0] * 5)


def test_every_shipped_network_retains_a_full_retarget_window() -> None:
    """Retention is derived from the parameters, so no network can freeze."""
    for params in (MAINNET, TESTNET, DEVNET):
        assert recent_timestamp_window(params) >= params.retarget_interval, params.network_id
        assert recent_timestamp_window(params) >= MTP_WINDOW, params.network_id
    assert recent_timestamp_window(MAINNET) == MAINNET.retarget_interval, (
        "mainnet's retarget interval sets its retention: the 11-timestamp median "
        "window used to truncate the retarget window below the 40 a retarget needs"
    )


def test_mainnet_retargets_on_the_window_it_now_retains() -> None:
    """The schedule moves both levers on a window of exactly the retained size."""
    keep = recent_timestamp_window(MAINNET)
    parent = Difficulty(wins_required=MAINNET.wins_required, seal_bits=MAINNET.seal_bits)
    height = MAINNET.retarget_interval
    fast = [1_700_000_000 + index for index in range(keep)]
    raised = next_difficulty(MAINNET, parent, height=height, timestamps=fast)
    assert raised.seal_bits == parent.seal_bits + 1
    assert raised.wins_required == parent.wins_required + 1
    slow = [1_700_000_000 + index * MAINNET.target_block_seconds * 5 for index in range(keep)]
    lowered = next_difficulty(MAINNET, parent, height=height, timestamps=slow)
    assert lowered.seal_bits == parent.seal_bits - 1
    assert lowered.wins_required == parent.wins_required - 1


def test_slow_intervals_lower_both_levers() -> None:
    params = _params()
    parent = Difficulty(wins_required=3, seal_bits=4)
    slow = _window(params, 1_700_000_000, params.target_block_seconds * 5)
    lowered = next_difficulty(params, parent, height=params.retarget_interval, timestamps=slow)
    assert lowered.seal_bits == 3
    assert lowered.wins_required == 2


def test_proof_starvation_lowers_k_even_at_target_cadence() -> None:
    """A proofless window at the target spacing still moves k down (recovery).

    Blocks paced at ``target_block_seconds`` are neither slow nor fast, so the
    spacing test alone leaves difficulty untouched. Without the starvation signal
    a two- or three-seat roster that cannot fill a proof block would never lower
    ``k`` and could never settle a proof again (docs/design/ONBOARDING.md).
    """
    params = _params(wins_required=3, k_max=10, k_min=1, proof_starvation_retarget=True)
    parent = Difficulty(wins_required=3, seal_bits=4)
    neutral = _window(params, 0, params.target_block_seconds)
    starved = next_difficulty(
        params,
        parent,
        height=params.retarget_interval,
        timestamps=neutral,
        proof_counts=[0] * params.retarget_interval,
    )
    assert starved.wins_required == 2
    assert starved.seal_bits == 3

    # A window that actually settled proofs is left exactly as the schedule had it.
    healthy = next_difficulty(
        params,
        parent,
        height=params.retarget_interval,
        timestamps=neutral,
        proof_counts=[params.wins_required] * params.retarget_interval,
    )
    assert healthy == parent


def test_proof_starvation_is_ignored_when_the_network_disables_it() -> None:
    params = _params(proof_starvation_retarget=False)
    parent = Difficulty(wins_required=3, seal_bits=4)
    neutral = _window(params, 0, params.target_block_seconds)
    unchanged = next_difficulty(
        params,
        parent,
        height=params.retarget_interval,
        timestamps=neutral,
        proof_counts=[0] * params.retarget_interval,
    )
    assert unchanged == parent


def test_proof_starvation_needs_a_full_window_of_counts() -> None:
    params = _params(wins_required=3, proof_starvation_retarget=True)
    parent = Difficulty(wins_required=3, seal_bits=4)
    neutral = _window(params, 0, params.target_block_seconds)
    # A young chain whose counts are not yet a full interval never triggers it.
    unchanged = next_difficulty(
        params,
        parent,
        height=params.retarget_interval,
        timestamps=neutral,
        proof_counts=[0, 0],
    )
    assert unchanged == parent


def test_proof_starvation_floors_at_k_min() -> None:
    params = _params(wins_required=1, k_min=1, proof_starvation_retarget=True)
    parent = Difficulty(wins_required=1, seal_bits=0)
    neutral = _window(params, 0, params.target_block_seconds)
    floored = next_difficulty(
        params,
        parent,
        height=params.retarget_interval,
        timestamps=neutral,
        proof_counts=[0] * params.retarget_interval,
    )
    assert floored.wins_required == params.k_min == 1


def test_fast_intervals_raise_both_levers() -> None:
    params = _params()
    parent = Difficulty(wins_required=3, seal_bits=4)
    fast = _window(params, 1_700_000_000, 1)
    raised = next_difficulty(params, parent, height=params.retarget_interval, timestamps=fast)
    assert raised.seal_bits == 5
    assert raised.wins_required == 4


def test_steady_state_is_a_no_op() -> None:
    params = _params()
    parent = Difficulty(wins_required=3, seal_bits=4)
    steady = _window(params, 1_700_000_000, params.target_block_seconds)
    assert (
        next_difficulty(params, parent, height=params.retarget_interval, timestamps=steady)
        == parent
    )


def test_k_moves_only_within_its_bounds_and_the_grace_period() -> None:
    params = _params(k_min=1, k_max=4)
    fast = _window(params, 1_700_000_000, 1)
    moved = next_difficulty(
        params, Difficulty(wins_required=3, seal_bits=4), height=10, timestamps=fast
    )
    assert moved.wins_required == 4
    assert moved.seal_bits == 5

    graced = next_difficulty(
        params,
        Difficulty(wins_required=3, seal_bits=4),
        height=10,
        timestamps=fast,
        last_k_change_height=8,
    )
    assert graced.wins_required == 3, "k may not move twice inside one epoch"
    assert graced.seal_bits == 5

    ceiling = next_difficulty(
        _params(k_min=1, k_max=3),
        Difficulty(wins_required=3, seal_bits=4),
        height=10,
        timestamps=fast,
    )
    assert ceiling.wins_required == 3
    floor = next_difficulty(
        _params(k_min=1, k_max=4),
        Difficulty(wins_required=1, seal_bits=4),
        height=10,
        timestamps=_window(params, 1_700_000_000, params.target_block_seconds * 2),
    )
    assert floor.wins_required == 1
    assert floor.seal_bits == 3


def test_non_monotonic_timestamps_are_rejected() -> None:
    params = _params()
    backwards = _window(params, 1_700_000_000, 1)
    backwards[-1] = backwards[0] - 1
    with pytest.raises(StateError, match="monotonic"):
        next_difficulty(
            params,
            Difficulty(wins_required=3, seal_bits=4),
            height=params.retarget_interval,
            timestamps=backwards,
        )
