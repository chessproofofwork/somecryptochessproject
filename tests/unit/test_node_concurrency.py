"""Thread safety of the node's shared mutable state (audit D-10).

``NodeService`` is the process's concurrency boundary: every sync route is a
plain ``def``, so FastAPI runs it on the anyio worker pool and two request
threads really are inside the object at once (``GET /v1/status`` is the one
exception -- it answers off the event loop, so a pool full of expensive reads
cannot fail a health check). The ledger underneath is safe for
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

import inspect
import threading
import time
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi.routing import APIRoute

from sccp.chain.chain import Chain
from sccp.chain.mempool import Mempool
from sccp.errors import MempoolError
from sccp.node.app import create_app
from sccp.node.p2p import PeerRecord, PeerTable
from sccp.node.service import NodeService
from sccp.protocol.models import Block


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
        advancing = _AdvancingChain(devnet_chain, "ab" * 32)
        service.chain = cast("Chain", advancing)
        ledger = service._rating_ledger()

        assert advancing.reads == 1, "the tip has to be read once, not once per use"
        assert service._ratings == (walked, ledger)
    finally:
        service.close()


def test_the_subsidy_cache_is_stored_under_the_tip_it_walked(devnet_chain: Any) -> None:
    """Same shape as the ratings cache: read the key once, then publish."""
    service = _service(devnet_chain)
    try:
        walked = devnet_chain.tip_hash
        advancing = _AdvancingChain(devnet_chain, "cd" * 32)
        service.chain = cast("Chain", advancing)
        total = service._minted_subsidy()

        assert advancing.reads == 1
        assert service._minted_subsidy_cache == (walked, total)
    finally:
        service.close()


def test_a_second_read_at_an_unchanged_tip_reuses_the_ledger(devnet_chain: Any) -> None:
    """The cache still has to work: same tip, same ledger, no second replay."""
    service = _service(devnet_chain)
    try:
        first = service._rating_ledger()
        service.chain = cast("Chain", _AdvancingChain(devnet_chain, "ab" * 32))
        assert service._rating_ledger() is first
    finally:
        service.close()


def test_a_burst_of_finality_reads_walks_the_boundaries_once(
    devnet_chain: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``GET /v1/finality`` is a worker-pool route, so a burst must not walk per thread.

    Every cache in the walker is written after a walk, never before it: callers
    that arrive together all read a miss, and took a replay each. On the
    2026-12-11 testnet that was a drand pairing and a PGN replay per thread,
    forty at a time, which saturated two vCPUs -- and the health check, queued in
    the same pool, reported the node wedged until autoheal restarted it. A
    restart emptied these caches and armed the next burst, every seven minutes.
    """
    service = _service(devnet_chain)
    walks: list[str] = []
    arrived = threading.Barrier(8)

    def slow_walk(self: Any) -> Any:
        walks.append("walk")
        # Long enough that every caller reaches ``latest`` while this one holds
        # the lock; without the lock they would all be inside ``_walk``.
        time.sleep(0.05)
        return None

    monkeypatch.setattr(type(service.checkpoints), "_walk", slow_walk)
    answers: list[Any] = []

    def read() -> None:
        arrived.wait()
        answers.append(service.latest_finality_checkpoint())

    readers = [threading.Thread(target=read) for _ in range(8)]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join(timeout=10)
    try:
        assert not any(reader.is_alive() for reader in readers)
        assert len(walks) == 1, "each caller walked the boundaries for itself"
        assert answers == [None] * 8, "a waiter has to see the walk's answer"
    finally:
        service.close()


def test_a_read_answers_from_the_cache_while_a_walk_is_in_flight(
    devnet_chain: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request path must not wait for a walk, and a second read must not start one.

    A walk below the resident state window replays from genesis -- a drand pairing
    per epoch boundary and a PGN replay per proof -- so on the 2026-12-11 testnet
    it outlived the client's timeout while the node answered ``/v1/status``. The
    miner poll was inside the same walk, which is why the chain stopped producing
    blocks at height 928: nothing was broken, everything was queued.
    """
    service = _service(devnet_chain)
    walks: list[str] = []
    walking = threading.Event()
    release = threading.Event()

    def slow_walk(self: Any) -> Any:
        walks.append("walk")
        walking.set()
        release.wait(5)
        return None

    monkeypatch.setattr(type(service.checkpoints), "_walk", slow_walk)
    try:
        # The first read starts a walk and is answered from the (empty) cache.
        assert service.checkpoints.answer() is None
        assert walking.wait(2), "the background walk never started"
        assert walks == ["walk"]

        # Reads that arrive during it answer immediately and start nothing: the
        # view and the miner's poll both go through this path.
        assert service.checkpoints.answer() is None
        service.finality_view()
        assert service.finality_set_for_next_block(devnet_chain.height + 1) is None
        assert walks == ["walk"], "a read walked, or started a second walk"
    finally:
        release.set()
        service.close()


def test_the_read_path_serves_the_answer_the_last_walk_produced(
    devnet_chain: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale answer is served, not held back: the walk that replaces it is running.

    The checkpoint served here is the one the previous walk produced. It is a real
    boundary of this branch, so the attestations collected for it still apply; the
    cost of serving it is finality latency, and the cost of not serving it was a
    timed-out request per poll.
    """
    service = _service(devnet_chain)
    walker = service.checkpoints

    def never_walks(self: Any) -> Any:
        raise AssertionError("the read path walked")

    monkeypatch.setattr(type(walker), "_walk", never_walks)
    try:
        walker._cached_tip = (
            devnet_chain.tip_hash,
            devnet_chain.state.finalized_height,
        )
        walker._cached = None
        assert service.checkpoints.answer() is None
        assert walker.refresh() is False, "a fresh answer was walked for anyway"
    finally:
        service.close()


def test_the_status_route_answers_off_the_worker_pool(devnet_chain: Any) -> None:
    """The health check must not queue behind the pool's expensive reads.

    A ``def`` route runs on the anyio worker pool, and the pool is where a
    finality walk sits: it reconnects blocks, re-verifies their drand pairings
    and replays their PGNs. The check that decides whether autoheal restarts the
    node is a client of ``GET /v1/status``, so it has to answer while the pool is
    full -- which it can only do from the event loop.
    """
    service = _service(devnet_chain)
    try:
        app = create_app(service)
        route = next(
            route
            for route in app.routes
            if isinstance(route, APIRoute) and route.path == "/v1/status"
        )
        assert inspect.iscoroutinefunction(route.endpoint), (
            "a sync status route waits for a worker, so a burst of finality reads "
            "reports a busy node as a wedged one and autoheal restarts it"
        )
    finally:
        service.close()


def test_a_finality_read_answers_while_a_block_is_ingesting(devnet_chain: Any) -> None:
    """``GET /v1/finality`` must not queue behind ``ingest_block``.

    ``ingest_block`` holds ``write_lock`` for a whole block -- validation, the
    persistence write and the off-chain side-table reconciliation -- which was
    measured at 2-10 s on the 2-vCPU testnet host on 2026-12-24. The finality read
    used to take the same lock to fetch one dict entry, so every miner poll that
    landed in that window waited for a block to finish and the wait was charged to
    the move clock. It is answered from the checkpoint the walk published and a
    tuple that is replaced rather than mutated, so the lock buys nothing there.
    """
    service = _service(devnet_chain)
    answers: list[Any] = []
    try:
        with service.write_lock:  # held for as long as a block takes to ingest
            reader = threading.Thread(target=lambda: answers.append(service.finality_view()))
            reader.start()
            reader.join(timeout=1.0)
            assert not reader.is_alive(), "the finality read waited for write_lock"
        assert len(answers) == 1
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


# -- proof admission (audit S-01) ---------------------------------------------

REPLAY_SECONDS = 1.0
"""How long the stand-in chess replay takes. A real 256 KiB PGN costs the same."""


def _stand_in_proof(
    service: NodeService, *, proof_id: str = "a" * 64, game_hash: str = "b" * 64
) -> Any:
    """A proof-shaped object: admission reads these fields, and the replay is patched.

    ``model_dump`` returns ``{}`` so ``proof_size`` has canonical bytes to measure;
    every consensus field the real checklist would read is replaced by
    ``_check_proof`` below, which is where the expensive half lives.
    """
    return SimpleNamespace(
        proof_id=proof_id,
        game_hash=game_hash,
        network=service.params.network_id,
        model_dump=lambda **_: {},
    )


def test_a_proof_replay_does_not_hold_the_write_lock(
    devnet_chain: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Block ingest must not queue behind a chess replay (audit S-01).

    The claim is the inverse of the audit's reproduction: with an expensive
    admission in flight, ``ingest_block`` reaches the ledger *while* the replay is
    still running. Timing is made deterministic by an event the stand-in replay
    sets when it starts, so the measurement is "ingest while the replay sleeps",
    never "hope two threads interleave".
    """
    service = _service(devnet_chain)
    replaying = threading.Event()
    replay_over = threading.Event()

    def slow_check_proof(self: Mempool, proof: Any, state: Any) -> None:
        replaying.set()
        time.sleep(REPLAY_SECONDS)
        replay_over.set()
        raise MempoolError("stand-in replay verdict")

    monkeypatch.setattr(Mempool, "_check_proof", slow_check_proof)
    refused: list[BaseException] = []

    def submit() -> None:
        try:
            service.announce_proof(_stand_in_proof(service))
        except BaseException as exc:
            refused.append(exc)

    worker = threading.Thread(target=submit, daemon=True)
    worker.start()
    assert replaying.wait(5), "the stand-in replay never started"

    started = time.monotonic()
    # The stand-in block is refused by the ingest path, which is all this needs:
    # what is being measured is how long it waits for ``write_lock``.
    with pytest.raises(AttributeError):
        service.ingest_block(cast("Block", SimpleNamespace()))
    waited = time.monotonic() - started
    assert not replay_over.is_set(), "the ingest outlasted the replay; the test proves nothing"
    assert waited < REPLAY_SECONDS / 2, (
        f"ingest_block waited {waited:.2f}s for a replay that takes {REPLAY_SECONDS:.2f}s: "
        "the proof path is holding write_lock again (audit S-01)"
    )

    worker.join(timeout=5)
    assert not worker.is_alive()
    assert len(refused) == 1 and isinstance(refused[0], MempoolError)


def test_two_admissions_of_one_game_land_once(
    devnet_chain: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The short second lock is what keeps a game out of the pool twice.

    Both threads pass the cheap checks against the same snapshot and both replays
    succeed (the stand-in below accepts everything), so only the re-check under
    ``write_lock`` stands between two copies of one game. A fix that moved the
    insert out of the lock would admit both (audit S-01).
    """
    service = _service(devnet_chain)
    both_replaying = threading.Barrier(2, timeout=5)

    def slow_check_proof(self: Mempool, proof: Any, state: Any) -> None:
        both_replaying.wait()
        time.sleep(0.05)

    monkeypatch.setattr(Mempool, "_check_proof", slow_check_proof)
    accepted: list[str] = []
    refused: list[BaseException] = []

    def submit(proof_id: str) -> None:
        try:
            accepted.append(
                service.announce_proof(_stand_in_proof(service, proof_id=proof_id)).proof_id
            )
        except BaseException as exc:
            refused.append(exc)

    workers = [
        threading.Thread(target=submit, args=(label * 64,), daemon=True) for label in ("a", "b")
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=5)
        assert not worker.is_alive()

    assert len(accepted) == 1, "one game entered the pool twice (audit S-01)"
    assert len(refused) == 1 and isinstance(refused[0], MempoolError)
    assert len(service.mempool.proofs) == 1
