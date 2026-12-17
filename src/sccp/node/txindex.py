"""An O(1) transaction lookup over the chain's adopted branch.

``GET /v1/transactions/{txid}`` used to walk ``Chain.main_chain()`` from genesis
and hash every body item until it found the id. A chain with a few thousand
blocks is seconds of pure-Python hashing per request, and because that hashing
holds the GIL a handful of concurrent polls from the miners, relay and traffic
generator pinned every AnyIO worker thread of the node at once. The testnet
node then answered nothing else.

This index hashes each body item once -- when the index is first filled, when a
block extends the tip, or when a reorg replaces the adopted branch -- and a
lookup becomes one dictionary read. It is a cache over the chain, never a
source of truth: the chain's tip is what it syncs to, and any tip it did not
follow directly (a reorg, or orphan children adopted together) rebuilds it from
the branch the chain now calls adopted.
"""

from __future__ import annotations

import threading
from typing import NamedTuple

from sccp.chain.chain import Chain, StoredBlock
from sccp.chain.tx import txid as txid
from sccp.protocol.models import Transaction


class TransactionLocation(NamedTuple):
    """Where a confirmed transaction sits on the adopted branch."""

    height: int
    block_hash: str
    transaction: Transaction


class TransactionIndex:
    """A ``txid`` -> :class:`TransactionLocation` map kept at the adopted tip."""

    def __init__(self) -> None:
        self._locations: dict[str, TransactionLocation] = {}
        self._tip: str | None = None
        self._lock = threading.Lock()

    def locate(self, chain: Chain, digest: str) -> TransactionLocation | None:
        """Where ``digest`` is on ``chain``'s adopted branch, or ``None``.

        The index is synced first, so a block or a reorg that moved the tip
        since the last visit is never answered from the branch it replaced.
        """
        with self._lock:
            self._sync(chain)
            return self._locations.get(digest)

    def sync(self, chain: Chain) -> None:
        """Bring the index in line with ``chain``'s adopted tip.

        Called after an accepted block so the next lookup does not pay for the
        new block's hashes, and by :meth:`locate` so a lookup can never see a
        branch the chain has already left.
        """
        with self._lock:
            self._sync(chain)

    def _sync(self, chain: Chain) -> None:
        tip_hash = chain.tip_hash
        if tip_hash == self._tip:
            return
        if self._tip is not None:
            old_tip = chain.get(self._tip)
            new_tip = chain.get(tip_hash)
            if (
                old_tip is not None
                and new_tip is not None
                and new_tip.parent_hash == old_tip.block_hash
            ):
                self._index_into(self._locations, new_tip)
                self._tip = tip_hash
                return
        self._rebuild(chain)

    def _rebuild(self, chain: Chain) -> None:
        """Re-index the adopted branch, retrying if a block lands mid-scan."""
        while True:
            tip_hash = chain.tip_hash
            locations: dict[str, TransactionLocation] = {}
            for stored in chain.main_chain():
                self._index_into(locations, stored)
            if chain.tip_hash == tip_hash:
                self._locations = locations
                self._tip = tip_hash
                return

    @staticmethod
    def _index_into(locations: dict[str, TransactionLocation], stored: StoredBlock) -> None:
        block = stored.block
        coinbase = block.coinbase
        if coinbase is not None:
            locations[txid(coinbase)] = TransactionLocation(
                stored.height, stored.block_hash, coinbase
            )
        for transaction in block.transactions:
            locations[txid(transaction)] = TransactionLocation(
                stored.height, stored.block_hash, transaction
            )
