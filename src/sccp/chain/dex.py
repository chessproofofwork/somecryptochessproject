"""Constant-product liquidity pools (PROTOCOL.md section 10.6).

The DEX is consensus state, not a browser-side order book. A pool is an ordered
pair of assets, two reserves and a share ledger; a swap is one signed transaction
that moves both assets in the same state transition. That makes the price and the
LP claim as auditable as a transfer, and it means a client cannot fake a fill.

The native ZQWX side is the empty string in state and protocol payloads. It is
the same convention a native ``transfer`` uses by omitting ``asset``: only the
other side of a pair ever needs an asset id. Pools are ordered by asset key, so
``pool_id`` is a pure function of the pair and both nodes derive the same id.

The curve is ``x * y = k`` with a proportional fee:

``amount_out = amount_in * (10000 - fee_bps) * reserve_out /
               (reserve_in * 10000 + amount_in * (10000 - fee_bps))``

Integer division rounds in the pool's favour. The fee stays in the input reserve,
which is what pays liquidity providers.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import isqrt
from typing import Final

from sccp.errors import StateError
from sccp.serialization import Domain, domain_hex

NATIVE_ASSET: Final = ""
"""The native ZQWX side of a pair; any 64-hex asset id names a variant token."""

BPS_DENOMINATOR: Final = 10_000


def normalize_pair(
    asset_x: str, amount_x: int, asset_y: str, amount_y: int
) -> tuple[str, int, str, int]:
    """Order a pair by asset key, carrying each amount with its side."""
    if asset_x == asset_y:
        raise StateError("a pool needs two different assets")
    if asset_x > asset_y:
        return asset_y, amount_y, asset_x, amount_x
    return asset_x, amount_x, asset_y, amount_y


def pool_id(asset_x: str, asset_y: str) -> str:
    """The deterministic id of a pool pair, independent of side order."""
    first, second = sorted((asset_x, asset_y))
    if first == second:
        raise StateError("a pool needs two different assets")
    return domain_hex(Domain.POOL, {"asset_a": first, "asset_b": second})


def initial_shares(amount_a: int, amount_b: int) -> int:
    """``isqrt(amount_a * amount_b)`` for a pool's first deposit."""
    if amount_a <= 0 or amount_b <= 0:
        return 0
    return isqrt(amount_a * amount_b)


def added_shares(
    reserve_a: int,
    reserve_b: int,
    total_shares: int,
    amount_a: int,
    amount_b: int,
) -> int:
    """Shares for a deposit, bounded by the scarcer side of the pair.

    A deposit that is not exactly proportional credits the minimum of the two
    implied share counts. The excess stays in the pool: the chain cannot refund it
    without a second transfer, and silently crediting it would let a depositor
    mint shares out of an imbalanced pair. The wallet pre-fills the exact ratio.
    """
    if amount_a <= 0 or amount_b <= 0 or total_shares <= 0:
        return 0
    if reserve_a <= 0 or reserve_b <= 0:
        return 0
    by_a = amount_a * total_shares // reserve_a
    by_b = amount_b * total_shares // reserve_b
    return min(by_a, by_b)


def removed_amounts(
    reserve_a: int,
    reserve_b: int,
    total_shares: int,
    shares: int,
) -> tuple[int, int]:
    """The two reserves a share redemption pays out, rounded down."""
    if shares <= 0 or total_shares <= 0:
        return 0, 0
    return reserve_a * shares // total_shares, reserve_b * shares // total_shares


def swap_output(
    reserve_in: int,
    reserve_out: int,
    amount_in: int,
    fee_bps: int,
) -> int:
    """The output of a fee-paying constant-product swap, rounded down."""
    if amount_in <= 0 or reserve_in <= 0 or reserve_out <= 0:
        return 0
    if not 0 <= fee_bps < BPS_DENOMINATOR:
        raise StateError(f"swap fee {fee_bps} is outside [0, {BPS_DENOMINATOR})")
    amount_after_fee = amount_in * (BPS_DENOMINATOR - fee_bps)
    numerator = amount_after_fee * reserve_out
    denominator = reserve_in * BPS_DENOMINATOR + amount_after_fee
    return numerator // denominator


def swap_commitment(
    *,
    sender: str,
    pool_id: str,
    asset_in: str,
    amount_in: int,
    min_amount_out: int,
    deadline_height: int,
    salt: str,
) -> str:
    """``H("sccp/v1/swap-commit", order)``: what a ``swap_commit`` publishes.

    The preimage is the whole order -- the pool, the side, the size, the floor,
    the deadline -- plus one 32-byte salt. The commitment is a digest of that
    tuple, so the block that carries the ``swap_commit`` reveals none of it, and
    the later ``swap`` that carries the salt proves the order it executes is the
    one that was committed to.

    ``asset_in`` is the empty string for native ZQWX, matching every other pool
    side in state and in payloads: one asset must not have two spellings, or two
    commitments could name one order.

    This function is the single definition. The wallet builds a commitment with
    it, block validation recomputes it from a reveal's payload to find the
    record, and the applier recomputes it again to consume that record, so a
    signer and a validator cannot disagree about what was committed to.
    """
    if len(salt) != 64 or salt != salt.lower() or salt.strip("0123456789abcdef"):
        raise StateError("a swap salt must be a 32-byte lowercase hex string")
    return domain_hex(
        Domain.SWAP_COMMIT,
        {
            "sender": sender,
            "pool_id": pool_id,
            "asset_in": asset_in,
            "amount_in": amount_in,
            "min_amount_out": min_amount_out,
            "deadline_height": deadline_height,
            "salt": salt,
        },
    )


def proportional_amount(
    amount_a: int,
    reserve_a: int,
    reserve_b: int,
) -> int:
    """The B side that keeps ``amount_a`` at the pool's current ratio.

    Rounded up, so the deposit clears ``added_shares``' proportional test rather
    than falling a unit short. This is a quoting helper for clients; consensus
    validates the two amounts it is given.
    """
    if amount_a <= 0 or reserve_a <= 0:
        return 0
    return (amount_a * reserve_b + reserve_a - 1) // reserve_a


# -- the per-block clearing auction ------------------------------------------


@dataclass(frozen=True, slots=True)
class SwapFill:
    """What one swap gets in a block's clearing auction.

    ``amount_in`` is what is actually taken from the swapper (never more than
    the swap's ``amount_in``, and zero when the order is cancelled), and
    ``amount_out`` is what it is paid. A cancelled order takes nothing, pays
    nothing, and still consumes its nonce and fee: the fee buys the block space
    the order occupied, and a cancelled order is not a failed transaction.
    """

    amount_in: int
    amount_out: int
    cancelled: bool = False

    @property
    def filled(self) -> bool:
        """Whether the order moved any value."""
        return not self.cancelled and self.amount_out > 0


@dataclass(frozen=True, slots=True)
class PoolAuction:
    """One pool's single clearing price for one block.

    Every swap for the pool in the block is filled at the price this object
    fixes, which is derived from the pool's reserves at the **start of the
    block** and the block's whole swap set for that pool -- never from where a
    swap happens to sit in the block. That is what removes the ordering
    advantage a later swap used to have: two swaps of the same size in the same
    block pay the same price.

    Both directions may clear in one block. Each direction's total output is
    computed from the pre-auction reserves, and if the two together would
    overdraw either reserve, both are scaled by one common factor. Scaling the
    output (rather than the input) is a pro-rata fill: every order in a
    direction keeps the same price and receives a smaller share.
    """

    pool_id: str
    asset_a: str
    asset_b: str
    fee_bps: int
    total_in_a: int
    total_in_b: int
    out_a: int
    out_b: int

    def output_for(self, *, asset_in: str, amount_in: int, min_amount_out: int) -> SwapFill:
        """The fill for one order, or a cancellation when its limit is missed.

        A limit order is filled or cancelled, never partially: its share is
        ``amount_in * out / total_in``, and if that is below
        ``min_amount_out`` the order is better off not trading at all. The
        caller's input stays in its account, so nothing needs refunding.
        """
        if amount_in <= 0:
            return SwapFill(amount_in=0, amount_out=0, cancelled=True)
        if asset_in == self.asset_a:
            total_in, out = self.total_in_a, self.out_a
        elif asset_in == self.asset_b:
            total_in, out = self.total_in_b, self.out_b
        else:  # pragma: no cover - callers check the asset is a pool side
            return SwapFill(amount_in=0, amount_out=0, cancelled=True)
        if total_in <= 0 or out <= 0:
            return SwapFill(amount_in=0, amount_out=0, cancelled=True)
        share = amount_in * out // total_in
        if share <= 0 or share < min_amount_out:
            return SwapFill(amount_in=0, amount_out=0, cancelled=True)
        return SwapFill(amount_in=amount_in, amount_out=share)


def clear_pool(
    *,
    pool_id: str,
    asset_a: str,
    asset_b: str,
    reserve_a: int,
    reserve_b: int,
    fee_bps: int,
    total_in_a: int,
    total_in_b: int,
) -> PoolAuction:
    """Fix one pool's clearing price for a block, given the block's swap totals."""
    out_a = swap_output(reserve_a, reserve_b, total_in_a, fee_bps) if total_in_a else 0
    out_b = swap_output(reserve_b, reserve_a, total_in_b, fee_bps) if total_in_b else 0
    if out_a < 0 or out_b < 0:  # pragma: no cover - swap_output never returns < 0
        raise StateError("a clearing output cannot be negative")
    # A direction can pay at most the other reserve plus what the opposite
    # direction brings into it. One common scale keeps both directions at the
    # same price per unit.
    limit_a = reserve_b + total_in_b
    limit_b = reserve_a + total_in_a
    scale_num, scale_den = 1, 1
    if out_a > limit_a:
        scale_num, scale_den = limit_a, out_a
    if out_b > limit_b and limit_b * scale_den < scale_num * out_b:
        scale_num, scale_den = limit_b, out_b
    return PoolAuction(
        pool_id=pool_id,
        asset_a=asset_a,
        asset_b=asset_b,
        fee_bps=fee_bps,
        total_in_a=total_in_a,
        total_in_b=total_in_b,
        out_a=out_a * scale_num // scale_den,
        out_b=out_b * scale_num // scale_den,
    )


__all__ = [
    "BPS_DENOMINATOR",
    "NATIVE_ASSET",
    "PoolAuction",
    "SwapFill",
    "added_shares",
    "clear_pool",
    "initial_shares",
    "normalize_pair",
    "pool_id",
    "proportional_amount",
    "removed_amounts",
    "swap_commitment",
    "swap_output",
]
