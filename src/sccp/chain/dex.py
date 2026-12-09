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

MINIMUM_LIQUIDITY: Final = 1_000
"""Shares a new pool locks for its whole life and no one can ever redeem.

A pool's very first deposit sets the price of every share after it, so the
creator of a pool is the one party who can choose that price. Uniswap V2's
answer is to make the choice cost something: the first ``MINIMUM_LIQUIDITY``
shares belong to nobody, so a depositor who lands one share still holds a claim
on a pool whose share count is at least this large, and a creator cannot buy the
pool back down to a price of "one share is worth everything".

:func:`sccp.chain.tx._apply_remove_liquidity` iterates ``pool.shares``, so the
locked remainder is unreachable by construction: no address owns it, no
redemption names it, and ``pool.total_shares`` keeps it in the denominator.

The value the chain actually prices against is
``NetworkParams.minimum_liquidity``, which ``rules_hash`` commits; this constant
is the shipped networks' value and the default for the pure helpers above, so a
path that reads a ``State`` must pass the parameter and a path that does not is
explicitly off-chain (0.76.0, docs/audits/META_ANALYSIS_12_9_26.md section 7).
"""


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
    """``isqrt(amount_a * amount_b)`` for a pool's first deposit.

    This is the pool's whole ``total_shares``. :data:`MINIMUM_LIQUIDITY` of it is
    locked, so a pool this prices at or below the floor is not creatable at all
    (:func:`locks_minimum_liquidity`); the creator is credited the rest
    (:func:`creator_shares`).
    """
    if amount_a <= 0 or amount_b <= 0:
        return 0
    return isqrt(amount_a * amount_b)


def locks_minimum_liquidity(
    amount_a: int, amount_b: int, *, minimum_liquidity: int = MINIMUM_LIQUIDITY
) -> bool:
    """Whether a first deposit mints a share *and* funds the locked floor.

    A pool whose ``initial_shares`` is exactly the floor has nothing left to
    credit its creator, and a pool below it would be born with less locked
    liquidity than the floor promises, so both are refused. The floor is
    ``NetworkParams.minimum_liquidity`` on chain; the keyword default is the
    shipped networks' value, for callers that have no ``State`` to read
    (audit H-01).
    """
    return initial_shares(amount_a, amount_b) > minimum_liquidity


def creator_shares(
    amount_a: int, amount_b: int, *, minimum_liquidity: int = MINIMUM_LIQUIDITY
) -> int:
    """The shares a pool's creator is credited: the initial mint less the floor."""
    return max(0, initial_shares(amount_a, amount_b) - minimum_liquidity)


def added_shares(
    reserve_a: int,
    reserve_b: int,
    total_shares: int,
    amount_a: int,
    amount_b: int,
) -> int:
    """Shares for a deposit, bounded by the scarcer side of the pair.

    A deposit that is not exactly proportional credits the minimum of the two
    implied share counts. The amounts that mint corresponds to are
    :func:`deposit_amounts`, and those are the only ones the pool takes: a
    lopsided deposit keeps its change instead of donating it, so a depositor
    cannot be made to pay for shares that were never minted to them. The wallet
    pre-fills the exact ratio, which is what makes ``min_shares`` meaningful.
    """
    if amount_a <= 0 or amount_b <= 0 or total_shares <= 0:
        return 0
    if reserve_a <= 0 or reserve_b <= 0:
        return 0
    by_a = amount_a * total_shares // reserve_a
    by_b = amount_b * total_shares // reserve_b
    return min(by_a, by_b)


def deposit_amounts(
    reserve_a: int,
    reserve_b: int,
    total_shares: int,
    shares: int,
) -> tuple[int, int]:
    """The two amounts minting ``shares`` costs, rounded up.

    The counterpart of :func:`added_shares` and of :func:`removed_amounts`: a
    share is a claim on ``reserve / total_shares`` of each side, so the deposit
    that mints it pays that fraction rounded up. The result never exceeds the
    amounts a mint was computed from, because ``shares`` is bounded by each
    implied share count and rounding cannot cross the integer it was derived
    from.
    """
    if shares <= 0 or total_shares <= 0:
        return 0, 0
    return (
        (shares * reserve_a + total_shares - 1) // total_shares,
        (shares * reserve_b + total_shares - 1) // total_shares,
    )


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
    "MINIMUM_LIQUIDITY",
    "NATIVE_ASSET",
    "PoolAuction",
    "SwapFill",
    "added_shares",
    "clear_pool",
    "creator_shares",
    "deposit_amounts",
    "initial_shares",
    "locks_minimum_liquidity",
    "normalize_pair",
    "pool_id",
    "proportional_amount",
    "removed_amounts",
    "swap_commitment",
    "swap_output",
]
