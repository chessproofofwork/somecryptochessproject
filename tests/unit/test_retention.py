"""The retention sweeps: what a node forgets, and the rules that make it safe.

``epochs`` was the one write-only map 0.76.0 could not sweep, because an
attestation could name a checkpoint from any point in history. These tests pin the
two halves that have to move together: ``prune_epochs`` drops what is past the
window, and it drops nothing a live attestation can still reach (audit L-07).
"""

from __future__ import annotations

import pytest

from sccp.chain.retention import prune_epochs
from sccp.chain.state import State, epoch_of
from sccp.config import DEVNET
from sccp.errors import StateError

START = 1_700_000_000


def _state(window: int, height: int) -> State:
    params = DEVNET.model_copy(update={"attestation_window_epochs": window})
    return State(params=params, height=height, timestamps=[START])


def _opened(window: int, height: int) -> State:
    state = _state(window, height)
    for epoch in range(epoch_of(height, DEVNET) + 1):
        state.open_epoch(epoch, beacon=None, height=epoch * state.params.epoch_length)
    return state


def test_the_sweep_drops_exactly_the_epochs_past_the_window() -> None:
    state = _opened(2, height=5)
    assert sorted(state.epochs) == [0, 1, 2, 3, 4, 5]

    assert prune_epochs(state, 5, retention_epochs=2) == 3

    # The horizon is ``epoch_of(height) - window`` and the comparison is strict,
    # so the record at the window's edge -- the oldest an attestation may still
    # name -- survives.
    assert sorted(state.epochs) == [3, 4, 5]


def test_a_sweep_moves_no_state_root_and_repeats_safely() -> None:
    state = _opened(2, height=5)
    root = state.state_root()

    assert prune_epochs(state, 5, retention_epochs=2) == 3
    assert state.state_root() == root
    assert prune_epochs(state, 5, retention_epochs=2) == 0


def test_the_window_is_the_only_thing_keeping_a_record() -> None:
    """A wider window keeps the record an attestation could still name."""
    state = _opened(4, height=5)

    assert prune_epochs(state, 5, retention_epochs=4) == 1
    assert sorted(state.epochs) == [1, 2, 3, 4, 5]


def test_a_window_below_one_epoch_is_refused() -> None:
    state = _state(1, height=0)
    with pytest.raises(StateError, match="at least one epoch"):
        prune_epochs(state, 0, retention_epochs=0)
