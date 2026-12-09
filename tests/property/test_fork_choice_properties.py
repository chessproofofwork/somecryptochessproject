"""Hypothesis invariants for fork choice (audit T-04).

``Chain._better`` is the whole of the consensus rule a node applies when two
branches compete: heaviest cumulative work, ties broken by the lower block hash.
It is four lines and a total order, which makes it the kind of thing a
randomised property pins harder than any example test -- a tie-break that is
accidentally *not* a strict order shows up as a reorg between two nodes that
disagree, and that is the failure this file exists to make impossible.

Work is generated with :func:`sccp.chain.difficulty.earned_block_work`, so the
numbers compared are the ones a block actually earns rather than arbitrary
integers.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from sccp.chain.chain import Chain
from sccp.chain.difficulty import earned_block_work

HASHES = st.text(alphabet="0123456789abcdef", min_size=64, max_size=64)
BLOCK_WORKS = st.lists(
    st.tuples(
        st.integers(min_value=0, max_value=32),  # seal_bits
        st.integers(min_value=1, max_value=10),  # wins_required
        st.integers(min_value=0, max_value=10),  # proofs carried
    ),
    min_size=0,
    max_size=8,
)


def _branch(works: list[tuple[int, int, int]], block_hash: str) -> Any:
    """A branch-shaped object: ``_better`` reads exactly these two fields."""
    return SimpleNamespace(
        chain_work=sum(earned_block_work(*work) for work in works),
        block_hash=block_hash,
    )


@settings(max_examples=150, deadline=None)
@given(BLOCK_WORKS, HASHES)
def test_a_branch_never_beats_itself(works: list[tuple[int, int, int]], block_hash: str) -> None:
    branch = _branch(works, block_hash)
    assert not Chain._better(branch, branch)


@settings(max_examples=150, deadline=None)
@given(BLOCK_WORKS, HASHES, BLOCK_WORKS, HASHES)
def test_two_branches_are_ordered_exactly_one_way(
    left_works: list[tuple[int, int, int]],
    left_hash: str,
    right_works: list[tuple[int, int, int]],
    right_hash: str,
) -> None:
    """A strict total order: never both, and (for distinct hashes) never neither."""
    left = _branch(left_works, left_hash)
    right = _branch(right_works, right_hash)
    if left_hash == right_hash:
        return
    assert Chain._better(left, right) != Chain._better(right, left)


@settings(max_examples=150, deadline=None)
@given(BLOCK_WORKS, HASHES, st.integers(min_value=1, max_value=64))
def test_more_work_wins_whatever_the_hash(
    works: list[tuple[int, int, int]], block_hash: str, extra: int
) -> None:
    lighter = _branch(works, block_hash)
    heavier: Any = SimpleNamespace(chain_work=lighter.chain_work + extra, block_hash="f" * 64)
    assert Chain._better(heavier, lighter)


@settings(max_examples=150, deadline=None)
@given(BLOCK_WORKS, HASHES, HASHES)
def test_a_work_tie_goes_to_the_lower_hash(
    works: list[tuple[int, int, int]], left_hash: str, right_hash: str
) -> None:
    """The tie-break is a coin both nodes flip the same way: the smaller digest."""
    if left_hash == right_hash:
        return
    left = _branch(works, left_hash)
    right = _branch(works, right_hash)
    winner = min(left_hash, right_hash)
    assert Chain._better(left, right) is (left_hash == winner)


@settings(max_examples=150, deadline=None)
@given(BLOCK_WORKS, BLOCK_WORKS, BLOCK_WORKS, HASHES)
def test_the_order_is_transitive(
    bottom_works: list[tuple[int, int, int]],
    middle_works: list[tuple[int, int, int]],
    top_works: list[tuple[int, int, int]],
    block_hash: str,
) -> None:
    bottom = _branch(bottom_works, block_hash)
    middle: Any = SimpleNamespace(chain_work=bottom.chain_work + 1, block_hash=block_hash)
    top: Any = SimpleNamespace(chain_work=middle.chain_work + 1, block_hash=block_hash)
    assert Chain._better(middle, bottom)
    assert Chain._better(top, middle)
    assert Chain._better(top, bottom)
