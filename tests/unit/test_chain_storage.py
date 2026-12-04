"""SQLite persistence, snapshots and restart replay (PROTOCOL.md sections 12-13)."""

from __future__ import annotations

import json
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from sccp.chain.chain import Chain
from sccp.chain.storage import SCHEMA_VERSION, Storage, persist_chain, restore_chain
from sccp.config import DEVNET, MAINNET
from sccp.errors import StorageError


@pytest.fixture()
def stored(live_chain: Any, tmp_path: Path) -> tuple[Chain, Storage]:
    """A persisted devnet chain in a temporary database file."""
    chain = live_chain.chain
    storage = Storage(tmp_path / "chain.db")
    persist_chain(chain, storage)
    return chain, storage


def test_persist_writes_every_block_and_the_tip(stored: tuple[Chain, Storage]) -> None:
    chain, storage = stored
    try:
        assert storage.block_count() == chain.height + 1
        assert storage.tip_hash() == chain.tip_hash
        assert storage.meta("network") == DEVNET.network_id
        assert storage.meta("schema_version") == str(SCHEMA_VERSION)
        heights = [block.header.height for block in storage.iter_blocks()]
        assert heights == sorted(heights)
        assert heights == list(range(chain.height + 1))
    finally:
        storage.close()


def test_the_genesis_snapshot_is_written(stored: tuple[Chain, Storage]) -> None:
    chain, storage = stored
    try:
        snapshot = storage.latest_snapshot(DEVNET)
        assert snapshot is not None
        assert snapshot.height == 0
        assert snapshot.state.state_root() == chain.genesis_state.state_root()
        assert snapshot.block_hash == chain.genesis_hash
    finally:
        storage.close()


def test_a_tip_snapshot_round_trips(stored: tuple[Chain, Storage]) -> None:
    chain, storage = stored
    try:
        storage.save_snapshot(chain.tip)
        snapshot = storage.latest_snapshot(DEVNET)
        assert snapshot is not None
        assert snapshot.height == chain.height
        assert snapshot.chain_work == chain.tip.chain_work
        assert snapshot.state.state_root() == chain.state.state_root()
    finally:
        storage.close()


def test_restore_replays_the_chain_and_keeps_the_state(stored: tuple[Chain, Storage]) -> None:
    chain, storage = stored
    try:
        assert storage.latest_snapshot(DEVNET) is not None
        restored = restore_chain(chain.params, chain.genesis_block, chain.genesis_state, storage)
    finally:
        storage.close()
    assert restored.height == chain.height
    assert restored.tip_hash == chain.tip_hash
    assert restored.state.state_root() == chain.state.state_root()
    assert restored.state.minted == chain.state.minted


def test_a_tampered_snapshot_is_ignored(
    stored: tuple[Chain, Storage], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A snapshot is a cache, so a bad one is dropped and replay decides state.

    Refusing to start would turn a disposable file into a second source of truth:
    an operator who loses or corrupts it could not boot a node whose blocks are
    all still intact. Every header's ``state_root`` is re-checked during replay,
    which is what actually protects the chain -- and the tamper is caught even
    earlier now that the snapshot is compared with its own block header before
    the replay starts (audit D-06).
    """
    chain, storage = stored
    path = tmp_path / "chain.db"
    storage.close()
    connection = sqlite3.connect(path)
    try:
        row = connection.execute("SELECT height, state_json FROM snapshots LIMIT 1").fetchone()
        assert row is not None
        height, payload = row
        document = json.loads(payload)
        for entry in document["accounts"].values():
            entry["balance"] = int(entry["balance"]) + 1
        connection.execute(
            "UPDATE snapshots SET state_json = ? WHERE height = ?",
            (json.dumps(document), height),
        )
        connection.commit()
    finally:
        connection.close()
    reopened = Storage(path)
    try:
        with caplog.at_level(logging.WARNING, logger="sccp.chain.storage"):
            restored = restore_chain(
                chain.params, chain.genesis_block, chain.genesis_state, reopened
            )
    finally:
        reopened.close()
    assert restored.state.state_root() == chain.state.state_root()
    assert restored.height == chain.height
    assert "does not match its own block header" in caplog.text
    assert "ignoring a state snapshot" in caplog.text


def test_a_snapshot_holding_a_debt_is_dropped_and_the_blocks_still_load(
    stored: tuple[Chain, Storage], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The snapshot audit C-01 could write must not be fatal a second time (C-01).

    A build that debited an uncovered fee left a negative balance in the ledger,
    and ``Account`` refuses to load one -- so the node that wrote the snapshot
    could not read it back and could not start. The blocks it wrote are still
    fine, and replay re-derives the same state from them, so the snapshot is a
    cache miss: log it and replay. This is the case the height-gated
    ``repair_negative_balances`` upgrade then fixes on chain, rather than a clamp
    here that would let two nodes derive two roots from one history.
    """
    chain, storage = stored
    path = tmp_path / "chain.db"
    storage.close()
    connection = sqlite3.connect(path)
    try:
        row = connection.execute("SELECT height, state_json FROM snapshots LIMIT 1").fetchone()
        assert row is not None
        height, payload = row
        document = json.loads(payload)
        debtor = next(iter(document["accounts"].values()))
        debtor["balance"] = -DEVNET.min_fee
        connection.execute(
            "UPDATE snapshots SET state_json = ? WHERE height = ?",
            (json.dumps(document), height),
        )
        connection.commit()
    finally:
        connection.close()
    reopened = Storage(path)
    try:
        # ``latest_snapshot`` is what the node asks for, and it says the row is
        # unusable rather than handing back a state nothing can construct.
        with pytest.raises(StorageError, match="is corrupt"):
            reopened.latest_snapshot(DEVNET)
        with caplog.at_level(logging.WARNING, logger="sccp.chain.storage"):
            restored = restore_chain(
                chain.params, chain.genesis_block, chain.genesis_state, reopened
            )
    finally:
        reopened.close()
    assert restored.state.state_root() == chain.state.state_root()
    assert restored.height == chain.height
    assert "ignoring an unusable state snapshot" in caplog.text


def test_a_disagreeing_tip_that_names_no_block_is_refused(
    stored: tuple[Chain, Storage], tmp_path: Path
) -> None:
    """A tip pointing at nothing cannot be repaired, so it stays fatal."""
    chain, storage = stored
    storage.close()
    path = tmp_path / "chain.db"
    connection = sqlite3.connect(path)
    try:
        connection.execute("UPDATE meta SET value = ? WHERE key = 'tip'", ("ab" * 32,))
        connection.commit()
    finally:
        connection.close()
    reopened = Storage(path)
    try:
        with pytest.raises(StorageError, match="not a stored block"):
            restore_chain(chain.params, chain.genesis_block, chain.genesis_state, reopened)
    finally:
        reopened.close()


def test_a_torn_tip_write_is_repaired_in_place(
    stored: tuple[Chain, Storage], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The block committed but its tip row did not: repair, do not refuse (D-02).

    This is the shape a crash between the block write and the ``meta`` write
    leaves behind. The heaviest block the store holds *is* the tip by the
    fork-choice rule replay has just applied, so refusing to start would be
    refusing over a value the node can re-derive exactly.
    """
    chain, storage = stored
    storage.close()
    path = tmp_path / "chain.db"
    behind = chain.block_at_height(1)
    assert behind is not None
    connection = sqlite3.connect(path)
    try:
        connection.execute("UPDATE meta SET value = ? WHERE key = 'tip'", (behind.block_hash,))
        connection.commit()
    finally:
        connection.close()
    reopened = Storage(path)
    try:
        with caplog.at_level(logging.WARNING, logger="sccp.chain.storage"):
            restored = restore_chain(
                chain.params, chain.genesis_block, chain.genesis_state, reopened
            )
        assert "repairing a torn tip write" in caplog.text
    finally:
        reopened.close()
    assert restored.tip_hash == chain.tip_hash
    with Storage(path) as check:
        assert check.tip_hash() == chain.tip_hash  # the repair was persisted


def test_a_corrupt_block_is_reported(stored: tuple[Chain, Storage], tmp_path: Path) -> None:
    _, storage = stored
    storage.close()
    path = tmp_path / "chain.db"
    connection = sqlite3.connect(path)
    try:
        connection.execute("UPDATE blocks SET block_json = '{}'")
        connection.commit()
    finally:
        connection.close()
    reopened = Storage(path)
    try:
        with pytest.raises(StorageError, match="corrupt"):
            list(reopened.iter_blocks())
    finally:
        reopened.close()


def test_one_database_cannot_hold_two_networks(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "bound.db")
    try:
        storage.bind_network(DEVNET)
        storage.bind_network(DEVNET)
        with pytest.raises(StorageError, match="holds devnet, not mainnet"):
            storage.bind_network(MAINNET)
    finally:
        storage.close()


def test_an_incompatible_schema_fails_loudly(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    storage = Storage(path)
    storage.set_meta("schema_version", str(SCHEMA_VERSION + 1))
    storage.close()
    with pytest.raises(StorageError, match="expects"):
        Storage(path)


def test_saving_a_block_does_not_rewrite_the_block_table(
    stored: tuple[Chain, Storage],
) -> None:
    """The tip is two ``meta`` rows, not a column every stored block must clear (D-15).

    A table-wide ``UPDATE blocks SET tip = 0`` made every block rewrite the whole
    chain through the write-ahead log: O(chain) bytes and, at a thousand blocks,
    tens of milliseconds per block. The assertion is on the SQL trace because the
    cost is invisible in a five-block database.
    """
    chain, storage = stored
    statements: list[str] = []
    storage._connection.set_trace_callback(statements.append)  # type: ignore[attr-defined]
    try:
        storage.save_block(chain.tip, tip=True)
    finally:
        storage._connection.set_trace_callback(None)  # type: ignore[attr-defined]
    lowered = " ".join(statements).lower()
    assert "update blocks" not in lowered
    assert lowered.count("insert or replace into blocks") == 1
    assert storage.tip_hash() == chain.tip_hash


def test_the_block_row_and_its_tip_commit_together(
    stored: tuple[Chain, Storage], tmp_path: Path
) -> None:
    """A failure between the row and the ``meta`` rows leaves neither (D-02)."""
    chain, _ = stored
    path = tmp_path / "atomic.db"
    block = chain.main_chain()[-1]
    with Storage(path) as fresh:
        original = fresh._set_tip  # type: ignore[attr-defined]
        fresh._set_tip = lambda *args, **kwargs: (_ for _ in ()).throw(  # type: ignore[method-assign]
            RuntimeError("power cut")
        )
        try:
            with pytest.raises(RuntimeError, match="power cut"):
                fresh.save_block(block, tip=True)
        finally:
            fresh._set_tip = original  # type: ignore[method-assign]
        assert fresh.block_count() == 0
        assert fresh.tip_hash() is None
        assert fresh.meta("height") is None


def test_restore_starts_at_the_snapshot(
    stored: tuple[Chain, Storage], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restart connects only the blocks above the snapshot (audit D-06).

    The snapshot used to be parsed and then ignored: ``restore_chain`` replayed
    every block from genesis and compared the two states afterwards, so the
    cache made startup strictly more expensive. The replay now starts at the
    snapshot, and the first block after it is what attests the seeded state --
    its header commits to the root of the whole ledger that block produces.
    """
    chain, storage = stored
    snapshot_block = chain.block_at_height(2)
    assert snapshot_block is not None
    storage.save_snapshot(snapshot_block, state=chain.state_of(snapshot_block))
    seen: list[int] = []
    original = Chain.add_block

    def recording(self: Chain, block: Any, *, now: int | None = None) -> Any:
        seen.append(block.header.height)
        return original(self, block, now=now)

    monkeypatch.setattr(Chain, "add_block", recording)
    try:
        restored = restore_chain(chain.params, chain.genesis_block, chain.genesis_state, storage)
    finally:
        storage.close()
    assert seen == [3]
    assert restored.height == chain.height
    assert restored.tip_hash == chain.tip_hash
    assert restored.state.state_root() == chain.state.state_root()


def test_restore_from_scratch_replays_every_block(
    stored: tuple[Chain, Storage], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``from_scratch`` is the operator's paranoid path: no snapshot at all."""
    chain, storage = stored
    snapshot_block = chain.block_at_height(2)
    assert snapshot_block is not None
    storage.save_snapshot(snapshot_block, state=chain.state_of(snapshot_block))
    seen: list[int] = []
    original = Chain.add_block

    def recording(self: Chain, block: Any, *, now: int | None = None) -> Any:
        seen.append(block.header.height)
        return original(self, block, now=now)

    monkeypatch.setattr(Chain, "add_block", recording)
    try:
        restored = restore_chain(
            chain.params,
            chain.genesis_block,
            chain.genesis_state,
            storage,
            from_scratch=True,
        )
    finally:
        storage.close()
    assert seen == [0, 1, 2, 3]  # genesis is a stored row too, and a no-op to add
    assert restored.state.state_root() == chain.state.state_root()


def test_a_snapshot_that_fails_its_successor_falls_back_to_genesis(
    stored: tuple[Chain, Storage],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A cache that cannot produce the next block is dropped, not trusted.

    A snapshot the node cannot use must not stop it from starting. The seeded
    chain holds genesis plus blocks 1 and 2, so a failure while connecting
    block 3 is exactly the situation the fallback exists for: log it, rebuild
    from genesis, and serve the same chain.
    """
    from sccp.chain.block import BlockFailure
    from sccp.errors import BlockValidationError

    chain, storage = stored
    snapshot_block = chain.block_at_height(2)
    assert snapshot_block is not None
    storage.save_snapshot(snapshot_block, state=chain.state_of(snapshot_block))
    original = Chain.add_block
    seen: list[int] = []

    def failing(self: Chain, block: Any, *, now: int | None = None) -> Any:
        seen.append(block.header.height)
        if block.header.height == 3 and seen.count(3) == 1:  # only the seeded attempt
            raise BlockValidationError(BlockFailure.STATE_ROOT, "state root mismatch")
        return original(self, block, now=now)

    monkeypatch.setattr(Chain, "add_block", failing)
    with caplog.at_level(logging.WARNING, logger="sccp.chain.storage"):
        try:
            restored = restore_chain(
                chain.params, chain.genesis_block, chain.genesis_state, storage
            )
        finally:
            storage.close()
    assert restored.height == chain.height
    assert restored.tip_hash == chain.tip_hash
    assert restored.state.state_root() == chain.state.state_root()
    assert "restarting the replay from genesis" in caplog.text


def test_a_kept_snapshot_prunes_the_older_ones(stored: tuple[Chain, Storage]) -> None:
    """Retention is bounded at write time, not by an operator's cron (D-06)."""
    chain, storage = stored
    try:
        for height in (1, 2, 3):
            block = chain.block_at_height(height)
            assert block is not None
            storage.save_snapshot(block, state=chain.state_of(block), keep=2)
        assert storage.snapshot_heights() == [3, 2]
    finally:
        storage.close()


def test_persist_chain_is_one_transaction(stored: tuple[Chain, Storage], tmp_path: Path) -> None:
    """A failure halfway through a sync leaves the store where it started (D-02).

    Five hundred blocks are adopted as one fact or not at all: a store holding
    blocks past its own tip is the shape ``restore_chain`` used to refuse.
    """
    chain, _ = stored
    path = tmp_path / "sync.db"
    with Storage(path) as fresh:
        original = fresh.save_block
        calls: list[int] = []

        def flaky(stored_block: Any, *, tip: bool) -> None:
            calls.append(stored_block.height)
            if len(calls) == 3:
                raise RuntimeError("power cut")
            original(stored_block, tip=tip)

        fresh.save_block = flaky  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="power cut"):
            persist_chain(chain, fresh)
        assert len(calls) >= 3
        assert fresh.block_count() == 0
        assert fresh.tip_hash() is None


def test_a_version_one_database_migrates_and_keeps_its_tip(tmp_path: Path) -> None:
    """The ``blocks.tip`` column is dropped on open; ``meta.tip`` is untouched (D-15)."""
    path = tmp_path / "v1.db"
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE blocks (
                hash TEXT PRIMARY KEY,
                height INTEGER NOT NULL,
                parent_hash TEXT NOT NULL,
                chain_work TEXT NOT NULL,
                block_json TEXT NOT NULL,
                tip INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE snapshots (
                height INTEGER PRIMARY KEY,
                hash TEXT NOT NULL,
                state_json TEXT NOT NULL
            );
            """
        )
        tip = "aa" * 32
        connection.execute("INSERT INTO blocks VALUES(?, 0, ?, '1', '{}', 1)", (tip, "00" * 32))
        connection.executemany(
            "INSERT INTO meta(key, value) VALUES(?, ?)",
            [
                ("schema_version", "1"),
                ("network", DEVNET.network_id),
                ("tip", tip),
                ("height", "0"),
            ],
        )
        connection.commit()
    finally:
        connection.close()
    with Storage(path) as migrated:
        assert migrated.meta("schema_version") == str(SCHEMA_VERSION)
        assert migrated.tip_hash() == "aa" * 32
        assert migrated.meta("height") == "0"
        columns = {str(row[1]) for row in migrated._connection.execute("PRAGMA table_info(blocks)")}
    assert "tip" not in columns


def test_a_node_worker_thread_can_persist_a_block(stored: tuple[Chain, Storage]) -> None:
    """FastAPI runs sync endpoints on worker threads, so the store must accept them."""
    chain, storage = stored
    block = chain.main_chain()[-1]
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(storage.save_block, block, tip=True).result()
        assert storage.tip_hash() == block.block_hash
    finally:
        storage.close()


def _snapshot_every_block(chain: Chain, storage: Storage) -> None:
    for stored in chain.main_chain():
        storage.save_snapshot(stored)


def test_pruning_keeps_the_newest_snapshots_and_every_block(stored: tuple[Chain, Storage]) -> None:
    chain, storage = stored
    try:
        _snapshot_every_block(chain, storage)
        height = chain.height + 1
        assert len(storage.snapshot_heights()) == height
        removed = storage.prune_snapshots(keep=1)
        assert removed == height - 1
        assert storage.snapshot_heights() == [chain.height]
        assert storage.block_count() == height  # bodies are archival
        latest = storage.latest_snapshot(DEVNET)
        assert latest is not None and latest.height == chain.height
    finally:
        storage.close()


def test_pruning_needs_at_least_one_snapshot(stored: tuple[Chain, Storage]) -> None:
    _, storage = stored
    try:
        with pytest.raises(StorageError, match="at least one snapshot"):
            storage.prune_snapshots(keep=0)
    finally:
        storage.close()


def test_a_pruned_snapshot_still_restores_from_blocks(
    stored: tuple[Chain, Storage], tmp_path: Path
) -> None:
    chain, storage = stored
    try:
        _snapshot_every_block(chain, storage)
        storage.prune_snapshots(keep=1)
        assert storage.snapshot_heights() == [chain.height]
    finally:
        storage.close()
    reopened = Storage(tmp_path / "chain.db")
    try:
        restored = restore_chain(chain.params, chain.genesis_block, chain.genesis_state, reopened)
        assert restored.tip_hash == chain.tip_hash
        assert restored.state.state_root() == chain.state.state_root()
    finally:
        reopened.close()


def test_stats_describe_the_database(stored: tuple[Chain, Storage]) -> None:
    chain, storage = stored
    try:
        stats = storage.stats()
        assert stats.blocks == chain.height + 1
        assert stats.block_bytes > 0
        assert stats.bytes > 0
        assert stats.snapshots >= 1
        assert stats.newest_snapshot is not None
        assert stats.oldest_snapshot is not None
        assert stats.oldest_snapshot <= stats.newest_snapshot
    finally:
        storage.close()


class _FakeProof:
    def __init__(self, proof_id: str, pgn: str) -> None:
        self.proof_id = proof_id
        self.pgn = pgn


class _FakeBlock:
    def __init__(self, height: int, proofs: list[_FakeProof]) -> None:
        self.header = type("Header", (), {"height": height})()
        self.proofs = proofs


def test_export_pgn_writes_one_file_per_proof_and_is_idempotent(
    stored: tuple[Chain, Storage], tmp_path: Path
) -> None:
    _, storage = stored
    blocks = [
        _FakeBlock(
            7, [_FakeProof("a" * 64, '[Event "a"]\n'), _FakeProof("b" * 64, '[Event "b"]\n')]
        ),
        _FakeBlock(9, [_FakeProof("c" * 64, '[Event "c"]\n')]),
    ]
    original = storage.iter_blocks
    storage.iter_blocks = lambda: iter(blocks)  # type: ignore[method-assign]
    out = tmp_path / "pgn"
    try:
        assert storage.export_pgn(out) == 3
        assert sorted(path.name for path in out.iterdir()) == [
            "00000007-aaaaaaaaaaaa.pgn",
            "00000007-bbbbbbbbbbbb.pgn",
            "00000009-cccccccccccc.pgn",
        ]
        assert (out / "00000009-cccccccccccc.pgn").read_text(encoding="utf-8") == '[Event "c"]\n'
        # A second run rewrites nothing.
        assert storage.export_pgn(out) == 0
        assert storage.export_pgn(out, start_height=8) == 0
    finally:
        storage.iter_blocks = original  # type: ignore[method-assign]
        storage.close()
