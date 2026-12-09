"""Hypothesis invariants for the retarget schedule (audit T-04).

:func:`sccp.chain.difficulty.next_difficulty` is a pure function of
``(params, parent, height, window)``, and the whole of its job is a pair of
monotonicity claims: a window whose blocks came *slower* than the target may only
make the next block easier, and a window that came faster may only make it harder
-- never the other way round. Getting that comparison backwards is a
one-character edit no example test catches by accident, and it is the edit that
either freezes the chain or hands it to whoever can produce a fast timestamp.

The schedule used here is mainnet's (interval 40, k 3, seal 16): it is the only
shipped network whose retarget is enabled *and* whose k/seal floors are not both
zero, so the clamps at ``MIN_SEAL_BITS``/``k_min`` are exercised rather than
trivially satisfied.
"""

from __future__ import annotations

from itertools import accumulate

from hypothesis import given, settings
from hypothesis import strategies as st

from sccp.chain.difficulty import (
    Difficulty,
    expected_interval_seconds,
    next_difficulty,
)
from sccp.config import MAINNET, NetworkParams
from sccp.errors import StateError

PARAMS: NetworkParams = MAINNET
INTERVAL = PARAMS.retarget_interval
EXPECTED = expected_interval_seconds(PARAMS)
CURRENT = Difficulty(wins_required=PARAMS.wins_required, seal_bits=PARAMS.seal_bits)

GAPS = st.lists(
    st.integers(min_value=0, max_value=max(1, EXPECTED)),
    min_size=INTERVAL - 1,
    max_size=INTERVAL - 1,
)
START = st.integers(min_value=1, max_value=10**9)


def _window(start: int, gaps: list[int]) -> list[int]:
    """``INTERVAL`` monotonic timestamps: the window a retarget is judged on."""
    return [start, *accumulate(gaps, initial=start)][:INTERVAL]


def _span(window: list[int]) -> int:
    return window[-1] - window[0]


@settings(max_examples=100, deadline=None)
@given(START, GAPS)
def test_the_schedule_is_a_function_of_its_arguments(start: int, gaps: list[int]) -> None:
    window = _window(start, gaps)
    first = next_difficulty(PARAMS, CURRENT, height=INTERVAL, timestamps=window)
    second = next_difficulty(PARAMS, CURRENT, height=INTERVAL, timestamps=window)
    assert first == second


@settings(max_examples=100, deadline=None)
@given(START, GAPS)
def test_a_non_retarget_height_carries_the_parent_difficulty(start: int, gaps: list[int]) -> None:
    window = _window(start, gaps)
    for offset in (1, INTERVAL // 2 or 1, INTERVAL - 1):
        height = INTERVAL + offset
        if height % INTERVAL == 0:  # pragma: no cover - INTERVAL >= 2 makes this unreachable
            continue
        assert next_difficulty(PARAMS, CURRENT, height=height, timestamps=window) == CURRENT


@settings(max_examples=150, deadline=None)
@given(START, GAPS)
def test_a_slow_window_never_makes_the_next_block_harder(start: int, gaps: list[int]) -> None:
    window = _window(start, gaps)
    if _span(window) * 3 <= EXPECTED * 4:  # not strictly slow
        return
    easier = next_difficulty(PARAMS, CURRENT, height=INTERVAL, timestamps=window)
    assert easier.seal_bits <= CURRENT.seal_bits
    assert easier.wins_required <= CURRENT.wins_required


@settings(max_examples=150, deadline=None)
@given(START, GAPS)
def test_a_fast_window_never_makes_the_next_block_easier(start: int, gaps: list[int]) -> None:
    window = _window(start, gaps)
    if _span(window) * 4 >= EXPECTED * 3:  # not strictly fast
        return
    harder = next_difficulty(PARAMS, CURRENT, height=INTERVAL, timestamps=window)
    assert harder.seal_bits >= CURRENT.seal_bits
    assert harder.wins_required >= CURRENT.wins_required


@settings(max_examples=50, deadline=None)
@given(START, GAPS, st.integers(min_value=1, max_value=INTERVAL - 1))
def test_a_short_window_is_refused_rather_than_guessed(
    start: int, gaps: list[int], drop: int
) -> None:
    """Carrying the parent's difficulty forward would be a different schedule."""
    window = _window(start, gaps)[drop:]
    try:
        next_difficulty(PARAMS, CURRENT, height=INTERVAL, timestamps=window)
    except StateError:
        return
    raise AssertionError("a retarget with fewer than retarget_interval samples was accepted")
