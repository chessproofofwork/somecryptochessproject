"""What a slash confiscates: a seat's unvested earnings (docs/design/NO_BOND.md §5).

There is no bond to seize, so the cost of equivocating is what the seat accrued
by mining, and those earnings arrive in two parallel ledgers:

* ``Account.immature`` / ``Account.coinbase_queue`` -- the native subsidy;
* ``Account.immature_assets`` / ``Account.asset_coinbase_queue`` -- every
  variant-token block reward (:meth:`sccp.chain.state.State.credit_asset_coinbase`).

Both ledgers vest the same way (:meth:`sccp.chain.state.State.release_matured`),
so a slash has to empty both. Taking only the native one left the token queue to
move into spendable balances ``coinbase_maturity`` blocks later, while the seat
was still serving its ``ban_blocks`` sentence (audit M-08).

The forfeit lives here rather than in either applier because the two appliers --
``timeout.apply_slash`` for a clock witness and ``finality.apply_equivocation``
for a finality signer -- must not be able to drift apart on what they take.
"""

from __future__ import annotations

from sccp.chain.state import State


def forfeit_pending_rewards(state: State, address: str) -> int:
    """Empty both coinbase ledgers of ``address``; return the native total taken.

    The native total is added to :attr:`sccp.chain.state.State.burned` and each
    asset total to :attr:`sccp.chain.state.State.burned_assets`, so the supply
    arithmetic reports what the slash destroyed instead of leaving it implied by
    the reduced queues.
    """
    account = state.ensure(address)
    forfeited = account.immature
    account.immature = 0
    account.coinbase_queue.clear()
    forfeited_assets = dict(account.immature_assets)
    account.immature_assets.clear()
    account.asset_coinbase_queue.clear()
    state.burned += forfeited
    for asset, amount in forfeited_assets.items():
        state.burned_assets[asset] = state.burned_assets.get(asset, 0) + amount
    return forfeited


__all__ = ["forfeit_pending_rewards"]
