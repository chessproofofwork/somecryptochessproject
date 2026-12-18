"""The node's optional proof-settling miner."""

from __future__ import annotations

import logging
import threading
from typing import Any

import pytest

from sccp.chain.mempool import Mempool
from sccp.config import DEVNET
from sccp.errors import ChainError
from sccp.miner.block_builder import BlockBuilder
from sccp.node.finality import CheckpointWalker
from sccp.node.miner import NodeMiner
from sccp.node.service import NodeService
from sccp.wallet.service import WalletService

COINS = 100_000_000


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


def test_the_miner_tries_another_candidate_when_ingest_refuses_one(
    live_chain: Any, chain_match: Any, protocol_accounts: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ingest failure for one candidate must not end the poll.

    The node's settlement miner tries every proof winner and then its own
    address for a heartbeat block. Its ingest used to sit outside the candidate
    ``try``, so a block the chain refused (for example, one over the size cap)
    escaped ``mine_once``, was swallowed by ``run`` and retried forever; the
    heartbeat candidate behind it was never reached and the chain froze.
    """
    chain = live_chain.chain
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    match = chain_match(chain, epoch=3)
    service = NodeService(params=chain.params, chain=chain, mempool=pool)
    service.announce_proof(match.proof)
    pool.add_transaction(
        WalletService(chain.params, chain.state).build_transfer(
            live_chain.faucet, protocol_accounts["alice"].address, COINS
        )
    )

    real_ingest = NodeService.ingest_block
    attempted: list[Any] = []

    def refuse_first(self: NodeService, block: Any, *, now: int | None = None) -> Any:
        attempted.append(block)
        if len(attempted) == 1:
            raise ChainError(f"block is over the cap: {block.header.miner}")
        return real_ingest(self, block, now=now)

    monkeypatch.setattr(NodeService, "ingest_block", refuse_first)
    miner = NodeMiner(service, _address())
    block = miner.mine_once()
    assert block is not None
    assert len(attempted) == 2
    assert block.header.height == 4
    assert block.proofs == ()
    assert service.height == 4
    assert service.mempool.has_proof(match.proof.proof_id)
    assert miner.last_error is None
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


def test_the_miner_says_why_a_stalled_chain_stopped_advancing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A node that cannot build has to say what it is waiting for.

    The devnet testnet froze at its last block with an empty pool: no proof to
    settle, nothing for a heartbeat block to carry, and no line in the log -- so
    an operator could not tell a deliberate pause from a stall, and the first
    health check to time out read as the node's fault. The poll repeats once a
    second, so the reason is logged once and again only when it changes.
    """
    service = NodeService.open(DEVNET)
    miner = NodeMiner(service, _address())
    for expected in (1, 2, 3):
        assert miner.mine_once() is not None
        assert service.height == expected
    with caplog.at_level(logging.WARNING, logger="sccp.node.miner"):
        assert miner.mine_once() is None
        assert miner.mine_once() is None
    assert [record.getMessage() for record in caplog.records] == [
        "miner: block 4: no proof this node may settle is pending and a heartbeat "
        "block carries exactly one pending transaction, so there is nothing to "
        "build; the chain advances when a transaction arrives"
    ]
    assert miner.last_error is not None
    service.close()


def test_a_miner_that_cannot_extend_the_bootstrap_window_says_so(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``--no-mine-bootstrap`` is a configuration, and the log names it.

    A pre-built chain is fed to the node by a script, so the background miner is
    told not to extend the bootstrap window. Silence there is the same trap: the
    node legitimately builds nothing, and the operator still has to be told which
    flag stopped it.
    """
    service = NodeService.open(DEVNET)
    miner = NodeMiner(service, _address(), mine_bootstrap=False)
    with caplog.at_level(logging.WARNING, logger="sccp.node.miner"):
        assert miner.mine_once() is None
    assert [record.getMessage() for record in caplog.records] == [
        "miner: block 1: it is inside the bootstrap window and this node does not "
        "extend it (--no-mine-bootstrap), so it waits for the bootstrap chain"
    ]
    assert service.height == 0
    service.close()


def test_a_failed_attempt_is_not_replaced_by_the_nothing_to_build_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real failure outranks "the pool is empty", so the note keeps it.

    The candidate loop notes whatever stopped it. When a candidate *raised*, that
    message is the diagnosis; a later candidate declining quietly must not
    overwrite it with the generic reason, or the operator chases an empty pool
    while the actual error scrolls away.
    """
    from sccp.miner.block_builder import BlockBuilder

    service = NodeService.open(DEVNET)
    miner = NodeMiner(service, _address())
    for _ in range(3):
        assert miner.mine_once() is not None

    def refuse(*_: Any, **__: Any) -> Any:
        raise ChainError("the boundary block has no drand attestation")

    monkeypatch.setattr(BlockBuilder, "build", refuse)
    assert miner.mine_once() is None
    assert miner.last_error == "the boundary block has no drand attestation"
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


def test_a_poll_that_builds_nothing_does_not_walk_finality_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The checkpoint is a property of the tip, so a poll that adds nothing is free.

    The miner asks for the finality set every poll, and finding it walks epoch
    boundaries back to the newest one with a roster, replaying each one's state.
    Nothing in that answer depends on the poll: only a new block (or a reorg)
    moves it. On 2026-12-06 the node walked the whole way to genesis on every ask
    -- 5.4s of CPU a second on a node with no traffic at all -- which starved the
    event loop until the health check restarted it. A poll that builds nothing
    must not pay for the walk again.
    """
    walks: list[str] = []
    walk = CheckpointWalker._walk

    def counting_walk(self: CheckpointWalker) -> Any:
        walks.append(self.chain.tip_hash)
        return walk(self)

    monkeypatch.setattr(CheckpointWalker, "_walk", counting_walk)
    # Every candidate declines, which is exactly a poll that adds nothing.
    monkeypatch.setattr(BlockBuilder, "build", lambda self, **kwargs: None)
    service = NodeService.open(DEVNET)
    miner = NodeMiner(service, _address())
    try:
        assert miner.mine_once() is None
        assert len(walks) == 1
        assert miner.mine_once() is None
        assert miner.mine_once() is None
        assert len(walks) == 1, "a poll with no new block walked the boundaries again"
    finally:
        service.close()
