"""Bounded resource use under abuse: the pools that an attacker can grow.

Every collection an unauthenticated peer can add to has a bound. These tests
push each one far past its bound and assert the bound holds, because "bounded"
is a property of the code, not of a comment.
"""

from __future__ import annotations

from typing import Any

from sccp.chain.chain import MAX_ORPHANS
from sccp.chain.mempool import Mempool
from sccp.config import DEVNET
from sccp.errors import MempoolError
from sccp.node.p2p import MAX_SEEN_OBJECTS, GossipCache, GossipKind, PeerTable


def test_the_peer_table_stays_bounded_under_a_flood() -> None:
    table = PeerTable()
    accepted = 0
    for index in range(2_000):
        # Distinct public hosts: every one passes the shape check.
        url = f"http://node{index}.example.org:8645"
        try:
            table.add(url)
        except Exception:  # the refusal is the point
            continue
        accepted += 1
    assert accepted == len(table)
    assert len(table) <= table.max_peers
    assert accepted >= 1


def test_the_orphan_pool_is_bounded_under_a_flood(live_chain: Any) -> None:
    chain = live_chain.chain
    previous = chain.max_orphans
    chain.max_orphans = 8
    try:
        tip = chain.tip.block
        for index in range(500):
            header = tip.header.model_copy(
                update={"prev_hash": f"{index:064x}", "timestamp": tip.header.timestamp + index + 1}
            )
            chain.add_block(tip.model_copy(update={"header": header}))
    finally:
        chain.max_orphans = previous
    assert chain.pending_orphans() <= 8
    assert MAX_ORPHANS >= 8


def test_the_gossip_cache_evicts_instead_of_growing() -> None:
    cache = GossipCache()
    for index in range(MAX_SEEN_OBJECTS * 3):
        cache.check_and_add(GossipKind.TRANSACTION, f"id-{index}", now=index)
    # MAX_SEEN_OBJECTS is per kind and the cache has five kinds at most.
    assert len(cache) <= MAX_SEEN_OBJECTS * len(GossipKind)
    # The most recent id is remembered; the oldest is gone.
    assert cache.check_and_add(GossipKind.TRANSACTION, "id-0") is True
    assert cache.check_and_add(GossipKind.TRANSACTION, f"id-{MAX_SEEN_OBJECTS * 3 - 1}") is False


def test_the_mempool_refuses_to_grow_past_its_byte_cap(live_chain: Any) -> None:
    chain = live_chain.chain
    pool = Mempool(params=DEVNET, tip_state=chain.state, book=chain.book)
    pool.max_bytes = 1
    tx = _transfer(live_chain)
    try:
        pool.add_transaction(tx)
    except MempoolError as exc:
        assert "cap" in str(exc) or "full" in str(exc)
    else:  # pragma: no cover - a one-byte cap must refuse a transaction
        raise AssertionError("a one-byte pool accepted a transaction")
    assert len(pool.transactions) == 0


def _transfer(live_chain: Any) -> Any:
    from sccp.wallet.service import WalletService

    return WalletService(DEVNET, live_chain.chain.state).build_transfer(
        live_chain.faucet, live_chain.accounts["bob"].address, 1
    )
