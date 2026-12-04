"""Reorg and mempool interactions: orphans return, expire or settle.

The chain's rules are covered per rule in ``tests/unit``. This file tests the
interaction the operator sees: a transaction that was in a block, then was not,
and what the node's pool does with it while the chain moves on.
"""

from __future__ import annotations

from typing import Any

from sccp.chain.chain import Chain
from sccp.chain.mempool import Mempool
from sccp.chain.tx import txid
from sccp.config import DEVNET
from sccp.node.service import NodeService
from sccp.wallet.service import WalletService


def _replay(chain: Chain, blocks: list[Any]) -> Chain:
    """A second chain object holding the same prefix, to mine a side branch."""
    fork = Chain(
        params=chain.params,
        genesis_block=chain.genesis_block,
        genesis_state=chain.genesis_state,
        book=chain.book,
    )
    for block in blocks:
        fork.add_block(block)
    return fork


def _service(chain: Chain) -> NodeService:
    """A node over ``chain``: its parameters must be the chain's own (D-14)."""
    return NodeService(
        params=chain.params,
        chain=chain,
        mempool=Mempool(params=chain.params, tip_state=chain.state, book=chain.book),
    )


def _prefix_before(chain: Chain, block: Any) -> list[Any]:
    """Every adopted block below ``block``, for a fork that excludes it."""
    return [stored.block for stored in chain.main_chain() if stored.height < block.header.height]


def test_an_orphaned_transaction_returns_to_the_pool(live_chain: Any, mine_block: Any) -> None:
    chain = live_chain.chain
    service = _service(chain)
    bob = live_chain.accounts["bob"]
    alice = live_chain.accounts["alice"]
    amount = 3 * 100_000_000
    tx = WalletService(DEVNET, chain.state).build_transfer(live_chain.faucet, bob.address, amount)
    before = chain.state.account(bob.address).balance

    block = mine_block(chain, live_chain.accounts["carol"].keypair, txs=(tx,))
    assert chain.state.account(bob.address).balance == before + amount

    # A competing branch is one block heavier: ingesting it reorgs the tip and
    # the orphaned transfer must be offered to the pool again. Each replacement
    # block is a heartbeat, so it carries exactly one transaction -- alice's,
    # which does not touch the faucet's nonce and leaves the orphan replayable.
    fork = _replay(chain, _prefix_before(chain, block))
    replacement = []
    for offset in (1, 2):
        filler = WalletService(DEVNET, fork.state).build_transfer(alice.keypair, bob.address, 1)
        replacement.append(
            mine_block(
                fork,
                live_chain.accounts["carol"].keypair,
                txs=(filler,),
                timestamp=block.header.timestamp + offset,
            )
        )
    for candidate in replacement:
        service.ingest_block(candidate)

    assert service.tip_hash == fork.tip_hash
    assert chain.state.account(bob.address).balance == before + 2
    assert txid(tx) in service.mempool.transactions


def test_a_rebroadcast_transaction_expires_on_the_pool_ttl(
    live_chain: Any, mine_block: Any
) -> None:
    chain = live_chain.chain
    service = _service(chain)
    bob = live_chain.accounts["bob"]
    alice = live_chain.accounts["alice"]
    tx = WalletService(DEVNET, chain.state).build_transfer(live_chain.faucet, bob.address, 1)
    block = mine_block(chain, live_chain.accounts["carol"].keypair, txs=(tx,))

    fork = _replay(chain, _prefix_before(chain, block))
    # The competing branch is one block *heavier*, so the reorg is decided by
    # cumulative work and not by the equal-work hash tie-break, which depends on
    # block content and would make this test flip whenever a header changes.
    # Each replacement block is a heartbeat, so it carries exactly one
    # transaction -- alice's, which leaves the orphan replayable.
    for offset in (1, 2):
        filler = WalletService(DEVNET, fork.state).build_transfer(alice.keypair, bob.address, 1)
        service.ingest_block(
            mine_block(
                fork,
                live_chain.accounts["carol"].keypair,
                txs=(filler,),
                timestamp=block.header.timestamp + offset,
            )
        )
    assert service.tip_hash == fork.tip_hash
    assert txid(tx) in service.mempool.transactions

    # The pool does not keep an orphan forever: past the TTL it is dropped, so a
    # reorg cannot be used to pin unbounded work in memory.
    service.mempool.prune(DEVNET.mempool_ttl_blocks * 10)
    assert txid(tx) not in service.mempool.transactions
