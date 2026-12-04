"""Thread safety of the node's shared mutable state (audit D-10).

``NodeService`` is the process's concurrency boundary: every sync route is a
plain ``def``, so FastAPI runs it on the anyio worker pool and two request
threads really are inside the object at once. The ledger underneath is safe for
a reason worth relying on -- a ``State`` is replaced, never mutated -- so what is
left is the mutable *side tables* (transcripts, finality attestations, the peer
table) and the caches keyed by the tip hash.

Each test below pins one of the failure modes the audit names: a cache stored
under a tip it did not walk, a dict mutated while another thread iterates it, and
a game listed twice while a block is being ingested. They are deterministic: the
races are reproduced by holding the lock or by moving the tip by hand, not by
hoping a scheduler interleaves two threads the right way.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any

from sccp.chain.mempool import Mempool
from sccp.node.p2p import PeerRecord, PeerTable
from sccp.node.service import NodeService


def _service(chain: Any) -> NodeService:
    """A node over an existing chain, without storage or a listening socket."""
    return NodeService(
        params=chain.params,
        chain=chain,
        mempool=Mempool(params=chain.params, tip_state=chain.state, book=chain.book),
    )


class _AdvancingChain:
    """A chain whose tip hash moves after the first read.

    That is exactly the interleaving the audit describes: a request thread reads
    the tip to look up a cache entry, a block lands, and the thread keeps going.
    Delegating everything else to a real chain keeps the walk honest.
    """

    def __init__(self, chain: Any, moved: str) -> None:
        self._chain = chain
        self._moved = moved
        self.reads = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._chain, name)

    @property
    def tip_hash(self) -> str:
        self.reads += 1
        return self._chain.tip_hash if self.reads == 1 else self._moved


def test_the_rating_cache_is_stored_under_the_tip_it_walked(devnet_chain: Any) -> None:
    """A block landing mid-walk must not cache a stale ledger under the new tip."""
    service = _service(devnet_chain)
    try:
        walked = devnet_chain.tip_hash
        service.chain = _AdvancingChain(devnet_chain, "ab" * 32)
        ledger = service._rating_ledger()

        assert service.chain.reads == 1, "the tip has to be read once, not once per use"
        assert service._ratings == (walked, ledger)
    finally:
        service.close()


def test_the_subsidy_cache_is_stored_under_the_tip_it_walked(devnet_chain: Any) -> None:
    """Same shape as the ratings cache: read the key once, then publish."""
    service = _service(devnet_chain)
    try:
        walked = devnet_chain.tip_hash
        service.chain = _AdvancingChain(devnet_chain, "cd" * 32)
        total = service._minted_subsidy()

        assert service.chain.reads == 1
        assert service._minted_subsidy_cache == (walked, total)
    finally:
        service.close()


def test_a_second_read_at_an_unchanged_tip_reuses_the_ledger(devnet_chain: Any) -> None:
    """The cache still has to work: same tip, same ledger, no second replay."""
    service = _service(devnet_chain)
    try:
        first = service._rating_ledger()
        service.chain = _AdvancingChain(devnet_chain, "ab" * 32)
        assert service._rating_ledger() is first
    finally:
        service.close()


def test_add_transcript_waits_for_the_write_lock(devnet_chain: Any) -> None:
    """``add_transcript`` is a write path, and it takes the node's lock."""
    service = _service(devnet_chain)
    try:
        transcript = _transcript(devnet_chain, match_id="m" * 32, game_hash="ab" * 32)
        with service.write_lock:  # held for as long as a block takes to ingest
            writer = threading.Thread(target=service.add_transcript, args=(transcript,))
            writer.start()
            writer.join(timeout=0.2)
            assert writer.is_alive(), "the insert ran while the lock was held"
            assert service.transcripts == {}

        writer.join(timeout=5)
        assert not writer.is_alive()
        assert service.transcript("m" * 32) is transcript
        assert service._transcript_for_game("ab" * 32) is transcript
    finally:
        service.close()


def test_concurrent_transcript_writes_and_scans_stay_consistent(
    devnet_chain: Any,
) -> None:
    """Writers and the scanning reader interleave without losing or tearing state.

    ``_transcript_for_game`` walks every transcript and ``add_transcript`` can
    run on another request thread, so the two are the pair the audit names. The
    scan copies under the lock, which is what keeps iteration off the live dict;
    the loop here is the evidence, not the assertion.
    """
    service = _service(devnet_chain)
    writers = 4
    per_writer = 25
    try:

        def write(worker: int) -> None:
            for index in range(per_writer):
                service.add_transcript(
                    _transcript(
                        devnet_chain,
                        match_id=f"{worker}{index:03d}".ljust(32, "0"),
                        game_hash=None,
                    )
                )

        def scan() -> None:
            for _ in range(200):
                assert service._transcript_for_game("ab" * 32) is None

        threads = [threading.Thread(target=write, args=(worker,)) for worker in range(writers)]
        threads.append(threading.Thread(target=scan))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
            assert not thread.is_alive()

        assert len(service.transcripts) == writers * per_writer
    finally:
        service.close()


def test_a_settled_game_is_not_also_reported_as_pending(
    live_chain: Any, chain_match: Any, mine_block: Any, miner_keys: dict[str, Any]
) -> None:
    """The ingestion window must not list one game twice."""
    chain = live_chain.chain
    match = chain_match(chain, epoch=3)
    mine_block(chain, miner_keys[match.proof.winner], proofs=(match.proof,))
    service = _service(chain)
    try:
        # The window ``_ingest_block`` opens: the proof is in the ledger and the
        # mempool has not forgotten it yet. Reproduce it by putting it back.
        service.mempool.proofs[match.proof.proof_id] = match.proof
        games = service.games()

        assert games.pending == 0
        assert games.total == 1
        assert [game.game_hash for game in games.games] == [match.proof.game_hash]
    finally:
        service.close()


def test_the_peer_table_snapshot_is_safe_to_read_while_it_grows() -> None:
    """``/v1/peers`` reads a copy, so an inserting writer cannot break it."""
    table = PeerTable(max_peers=10_000)
    stop = threading.Event()

    def grow() -> None:
        index = 0
        while not stop.is_set():
            table.add(f"http://peer-{index}.example", trusted=True)
            index += 1

    writer = threading.Thread(target=grow)
    writer.start()
    try:
        seen = 0
        for _ in range(100):
            snapshot = table.snapshot()
            assert all(isinstance(record, PeerRecord) for record in snapshot)
            assert [record.url for record in snapshot] == sorted(record.url for record in snapshot)
            seen = max(seen, len(snapshot))
    finally:
        stop.set()
        writer.join(timeout=5)
    assert not writer.is_alive()
    assert seen > 0


def test_the_peer_table_keeps_its_lock_out_of_equality() -> None:
    """Two tables over the same peers compare equal: the lock is machinery."""
    left = PeerTable()
    right = PeerTable()
    left.add("http://a.example", trusted=True)
    right.add("http://a.example", trusted=True)
    assert left.records == right.records
    assert left.lock is not right.lock


def _transcript(chain: Any, *, match_id: str, game_hash: str | None) -> Any:
    """A transcript-shaped object: ``add_transcript`` reads only these fields."""
    return SimpleNamespace(
        certificate=SimpleNamespace(network=chain.params.network_id, match_id=match_id),
        result=SimpleNamespace(game_hash=game_hash),
        pgn="1. e4 *",
    )
