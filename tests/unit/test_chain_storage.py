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
        restored = restore_chain(DEVNET, chain.genesis_block, chain.genesis_state, storage)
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
    which is what actually protects the chain.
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
            restored = restore_chain(DEVNET, chain.genesis_block, chain.genesis_state, reopened)
    finally:
        reopened.close()
    assert restored.state.state_root() == chain.state.state_root()
    assert restored.height == chain.height
    assert "disagrees with the replayed state" in caplog.text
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
            restored = restore_chain(DEVNET, chain.genesis_block, chain.genesis_state, reopened)
    finally:
        reopened.close()
    assert restored.state.state_root() == chain.state.state_root()
    assert restored.height == chain.height
    assert "ignoring an unusable state snapshot" in caplog.text


def test_a_disagreeing_tip_is_refused(stored: tuple[Chain, Storage], tmp_path: Path) -> None:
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
        with pytest.raises(StorageError, match="not the heaviest block"):
            restore_chain(DEVNET, chain.genesis_block, chain.genesis_state, reopened)
    finally:
        reopened.close()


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
        restored = restore_chain(DEVNET, chain.genesis_block, chain.genesis_state, reopened)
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
