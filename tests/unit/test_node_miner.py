"""The node's optional proof-settling miner."""

from __future__ import annotations

import logging
import threading
from typing import Any

import pytest

from sccp.chain.mempool import Mempool
from sccp.config import DEVNET
from sccp.node.miner import NodeMiner
from sccp.node.service import NodeService


def test_node_miner_mines_the_bootstrap_window_then_waits_for_proofs() -> None:
    service = NodeService.open(DEVNET)
    miner = NodeMiner(service, _address())
    for expected in (1, 2, 3):
        block = miner.mine_once()
        assert block is not None
        assert block.header.height == expected
        assert not block.proofs
    assert miner.mine_once() is None
    assert service.height == 3
    service.close()


def test_a_prebuilt_chain_disables_empty_bootstrap_mining() -> None:
    service = NodeService.open(DEVNET)
    miner = NodeMiner(service, _address(), mine_bootstrap=False)
    assert miner.mine_once() is None
    assert service.height == 0
    service.close()


def test_node_miner_settles_a_pending_proof(live_chain: Any, chain_match: Any) -> None:
    chain = live_chain.chain
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    service = NodeService(params=chain.params, chain=chain, mempool=pool)
    match = chain_match(chain, epoch=3)
    service.announce_proof(match.proof)
    miner = NodeMiner(service, match.proof.winner)
    block = miner.mine_once()
    assert block is not None
    assert [proof.proof_id for proof in block.proofs] == [match.proof.proof_id]
    assert service.height == 4
    assert not service.mempool.proofs
    assert miner.mine_once() is None
    service.close()


def test_a_paced_miner_waits_for_the_tip_to_age(live_chain: Any, chain_match: Any) -> None:
    """Pacing keeps block timestamps at the target, so the retarget stays neutral."""
    chain = live_chain.chain
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    service = NodeService(params=chain.params, chain=chain, mempool=pool)
    match = chain_match(chain, epoch=3)
    service.announce_proof(match.proof)
    now = [chain.state.timestamps[-1]]
    spacing = chain.params.target_block_seconds
    miner = NodeMiner(
        service,
        match.proof.winner,
        clock=lambda: now[0],
        min_interval_seconds=spacing,
    )
    # A block mined in the tip's own second would make the chain look too fast,
    # which the difficulty schedule answers by demanding more wins per block.
    assert miner.mine_once() is None
    now[0] += spacing - 1
    assert miner.mine_once() is None
    now[0] += 1
    block = miner.mine_once()
    assert block is not None
    assert block.header.height == 4
    assert block.header.timestamp == now[0]
    assert service.height == 4
    service.close()


def _address() -> str:
    from sccp.crypto.address import encode_address
    from sccp.crypto.pq import hybrid_keypair_from_seed

    return encode_address(hybrid_keypair_from_seed(bytes([5]) * 32).public_key_bytes, DEVNET)


def test_a_repeated_reason_is_logged_once_and_again_only_when_it_changes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The miner polls once a second, so its reason must not be logged that often.

    A stalled chain repeats the same reason -- an expired roster, a beacon that is
    not published yet -- for hours, and a line per poll buries the one line an
    operator needs. The first occurrence is the answer to "why is the chain not
    advancing", so it is kept, and so is every change; only the repeats go.
    """
    service = NodeService.open(DEVNET)
    miner = NodeMiner(service, _address())
    with caplog.at_level(logging.WARNING, logger="sccp.node.miner"):
        miner._note("roster for epoch 3 has no active witnesses")
        miner._note("roster for epoch 3 has no active witnesses")
        miner._note("beacon for round 900 is not published yet")
        miner._note("beacon for round 900 is not published yet")
    assert [record.getMessage() for record in caplog.records] == [
        "miner: roster for epoch 3 has no active witnesses",
        "miner: beacon for round 900 is not published yet",
    ]
    assert miner.last_error == "beacon for round 900 is not published yet"
    service.close()


def test_the_miner_does_not_hold_the_write_lock_while_building(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write must not wait for a block the miner is building.

    Building one block is not bounded: the finality set for a boundary below the
    resident state window replays the chain from the nearest snapshot, which on
    a chain whose snapshots are sparse (or longer than ``snapshot_interval``,
    where the only snapshot is genesis) is seconds of CPU. The build used to run
    inside ``write_lock``, so every write route -- and the drivers that retry
    against them -- waited for it, once per poll, and on a small host the node
    looked hung: health checks timed out, the supervisor restarted it, and the
    restart replayed the chain the miner was still paying for.
    """
    service = NodeService.open(DEVNET)
    miner = NodeMiner(service, _address())
    building = threading.Event()
    release = threading.Event()
    walk = NodeService.finality_set_for_next_block

    def slow_walk(self: NodeService, height: int) -> Any:
        # Stands in for the replay: in flight and slow, which is all the lock
        # discipline under test has to be correct for.
        building.set()
        assert release.wait(10.0), "the test never released the build"
        return walk(self, height)

    monkeypatch.setattr(NodeService, "finality_set_for_next_block", slow_walk)
    built: list[Any] = []
    worker = threading.Thread(target=lambda: built.append(miner.mine_once()), daemon=True)
    worker.start()
    try:
        assert building.wait(10.0), "the miner never started building"
        acquired = service.write_lock.acquire(timeout=1.0)
        assert acquired, "the miner held the write lock while building the block"
        service.write_lock.release()
        release.set()
        worker.join(timeout=10.0)
    finally:
        release.set()
        worker.join(timeout=10.0)
    assert built and built[0] is not None
    assert service.height == 1
    service.close()
