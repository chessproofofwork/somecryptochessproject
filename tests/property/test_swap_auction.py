"""The DEX clearing auction: invariants over arbitrary batches.

The deterministic cases live in ``tests/unit/test_dex.py``. These tests ask the
same questions of random reserves, batch sizes and fees, because the auction's
safety is an inequality, not an example.
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from sccp.chain.dex import clear_pool, swap_output

AMOUNT = st.integers(min_value=1, max_value=10**14)
FEE = st.integers(min_value=0, max_value=9_999)


def _auction(
    reserve_a: int,
    reserve_b: int,
    total_in_a: int,
    total_in_b: int,
    fee_bps: int,
):
    return clear_pool(
        pool_id="ab" * 32,
        asset_a="",
        asset_b="cd" * 32,
        reserve_a=reserve_a,
        reserve_b=reserve_b,
        fee_bps=fee_bps,
        total_in_a=total_in_a,
        total_in_b=total_in_b,
    )


@settings(max_examples=250, deadline=None)
@given(
    reserve_a=AMOUNT,
    reserve_b=AMOUNT,
    total_in_a=st.integers(min_value=0, max_value=10**14),
    total_in_b=st.integers(min_value=0, max_value=10**14),
    fee_bps=FEE,
)
def test_a_batch_never_overdraws_either_reserve(
    reserve_a: int, reserve_b: int, total_in_a: int, total_in_b: int, fee_bps: int
) -> None:
    auction = _auction(reserve_a, reserve_b, total_in_a, total_in_b, fee_bps)
    assert auction.out_a >= 0 and auction.out_b >= 0
    assert auction.out_a <= reserve_b + total_in_b
    assert auction.out_b <= reserve_a + total_in_a
    # Reserves after the batch, without any per-order rounding.
    assert reserve_b + total_in_b - auction.out_a >= 0
    assert reserve_a + total_in_a - auction.out_b >= 0


@settings(max_examples=250, deadline=None)
@given(
    reserve_a=AMOUNT,
    reserve_b=AMOUNT,
    total_in_a=AMOUNT,
    fee_bps=FEE,
)
def test_a_single_direction_batch_never_decreases_k(
    reserve_a: int, reserve_b: int, total_in_a: int, fee_bps: int
) -> None:
    auction = _auction(reserve_a, reserve_b, total_in_a, 0, fee_bps)
    fill = auction.output_for(asset_in="", amount_in=total_in_a, min_amount_out=0)
    if not fill.filled:
        return
    assert fill.amount_in == total_in_a
    assert fill.amount_out <= auction.out_a
    new_a = reserve_a + fill.amount_in
    new_b = reserve_b - fill.amount_out
    assert new_a > 0 and new_b > 0
    assert new_a * new_b >= reserve_a * reserve_b


@settings(max_examples=250, deadline=None)
@given(
    reserve_a=AMOUNT,
    reserve_b=AMOUNT,
    fee_bps=FEE,
    shares=st.lists(st.integers(min_value=1, max_value=10**9), min_size=1, max_size=8),
)
def test_pro_rata_shares_are_bounded_and_sum_to_at_most_the_output(
    reserve_a: int, reserve_b: int, fee_bps: int, shares: list[int]
) -> None:
    total_in_a = sum(shares)
    auction = _auction(reserve_a, reserve_b, total_in_a, 0, fee_bps)
    fills = [auction.output_for(asset_in="", amount_in=share, min_amount_out=0) for share in shares]
    assert all(fill.amount_out <= fill.amount_in * auction.out_a // total_in_a for fill in fills)
    # Rounding is in the pool's favour: the shares never pay out more than the
    # direction's total output.
    assert sum(fill.amount_out for fill in fills) <= auction.out_a


@settings(max_examples=250, deadline=None)
@given(
    reserve_a=AMOUNT,
    reserve_b=AMOUNT,
    total_in_a=AMOUNT,
    fee_bps=FEE,
    minimum=st.integers(min_value=0, max_value=10**14),
)
def test_an_order_below_its_floor_is_cancelled_and_takes_nothing(
    reserve_a: int, reserve_b: int, total_in_a: int, fee_bps: int, minimum: int
) -> None:
    auction = _auction(reserve_a, reserve_b, total_in_a, 0, fee_bps)
    fill = auction.output_for(asset_in="", amount_in=total_in_a, min_amount_out=minimum)
    if not fill.filled:
        assert fill.amount_in == 0 and fill.amount_out == 0 and fill.cancelled
        return
    assert fill.amount_out >= minimum
    assert fill.amount_in == total_in_a


@settings(max_examples=200, deadline=None)
@given(
    reserve_a=AMOUNT,
    reserve_b=AMOUNT,
    total_in_a=AMOUNT,
    total_in_b=AMOUNT,
    fee_bps=FEE,
)
def test_a_worse_price_never_pays_more_than_the_marginal_curve(
    reserve_a: int, reserve_b: int, total_in_a: int, total_in_b: int, fee_bps: int
) -> None:
    """The auction's price, applied to the whole batch, is at most the marginal
    curve's output for that batch: a batch cannot beat the curve it is priced on."""
    auction = _auction(reserve_a, reserve_b, total_in_a, total_in_b, fee_bps)
    assert auction.out_a <= swap_output(reserve_a, reserve_b, total_in_a, fee_bps)
    assert auction.out_b <= swap_output(reserve_b, reserve_a, total_in_b, fee_bps)
