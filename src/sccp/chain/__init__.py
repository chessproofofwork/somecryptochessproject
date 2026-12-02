"""The ledger: transactions, state, blocks, fork choice, mempool and storage.

Modules:

- :mod:`sccp.chain.tx` -- transaction validation, application and the txid rule.
- :mod:`sccp.chain.state` -- accounts, bonds, proof registry, epoch records and
  snapshots.
- :mod:`sccp.chain.block` -- header/body validation, merkle roots, seal check.
- :mod:`sccp.chain.chain` -- append, fork choice, reorg and orphan handling.
- :mod:`sccp.chain.mempool` -- tx/proof pools, nonces, fees, expiry, rebroadcast.
- :mod:`sccp.chain.difficulty` -- ``k`` and ``seal_bits`` retargeting.
- :mod:`sccp.chain.dex` -- constant-product pool arithmetic and pool ids.
- :mod:`sccp.chain.storage` -- SQLite persistence, WAL mode and snapshots.
- :mod:`sccp.chain.timeout` -- bonded timeout claims, disputes and finalisation.
- :mod:`sccp.chain.finality` -- checkpoint attestations, 2/3 weight and the
  equivocation slash.

Nothing in this package performs network I/O or touches wall-clock time except
where a caller injects an explicit timestamp; every consensus rule is a pure
function of block data and the state it produces.
"""

from __future__ import annotations

__all__ = [
    "block",
    "chain",
    "dex",
    "difficulty",
    "finality",
    "mempool",
    "state",
    "storage",
    "timeout",
    "tx",
]
