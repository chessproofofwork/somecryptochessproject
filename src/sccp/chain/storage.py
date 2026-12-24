"""SQLite persistence with snapshots (PROTOCOL.md sections 12-13).

The store keeps three things: canonical block JSON, the adopted tip, and periodic
state snapshots. A restart seeds the chain from the newest snapshot and replays
only the blocks above it, so the cache shortens startup instead of adding a parse
to a full replay. The snapshot is still never trusted: it is checked against its
own block header, and the first block after it commits to the root of the whole
state it produces, so a bad cache fails a block rather than being believed.

WAL mode is enabled so a node can read while a block is being written, and a
schema version is stored in ``meta`` so an incompatible database fails loudly
instead of being misread.

Every logical write is one explicit transaction (``BEGIN IMMEDIATE`` ...
``COMMIT``). The connection is opened with ``isolation_level=None`` so that it
can be shared across FastAPI's worker threads, and in that mode the ``sqlite3``
module never opens a transaction on its own -- ``with connection:`` commits only
a transaction that is already open, so it is not a transaction at all. The lock
below is therefore what makes a write atomic: it serialises writers, and the
explicit ``BEGIN IMMEDIATE`` is what makes a crash land on a boundary.

The adopted tip is ``meta.tip`` plus ``meta.height``, one row each. It used to be
mirrored in a ``blocks.tip`` column as well, which cost a table-wide ``UPDATE``
on every block -- the whole table is rewritten through the write-ahead log for a
value only two ``meta`` rows have to carry.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path

from sccp.chain.chain import Chain, StoredBlock
from sccp.chain.state import State
from sccp.config import NetworkParams
from sccp.errors import BlockValidationError, ChainError, StateError, StorageError
from sccp.protocol.models import Block

SCHEMA_VERSION = 2
"""Bumped whenever the on-disk layout changes incompatibly.

Version 1 kept a ``blocks.tip`` column beside ``meta.tip``; version 2 drops it
(the block table is now written once per block instead of once per block *and*
once for every block ever stored).
"""

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class StorageStats:
    """What one database holds, and how much of the disk it takes.

    ``block_bytes`` and ``snapshot_bytes`` are the canonical JSON payloads as
    SQLite stores them, which is what grows with the chain; ``bytes`` is the
    whole database file (plus its WAL), which is what an operator's disk sees.
    """

    path: str
    bytes: int
    blocks: int
    block_bytes: int
    snapshots: int
    snapshot_bytes: int
    oldest_snapshot: int | None
    newest_snapshot: int | None


def _database_bytes(path: str) -> int:
    """Size of a SQLite database and its write-ahead log, in bytes."""
    if path == ":memory:":
        return 0
    total = 0
    for suffix in ("", "-wal", "-shm"):
        try:
            total += Path(path + suffix).stat().st_size
        except OSError:
            continue
    return total


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS blocks (
    hash TEXT PRIMARY KEY,
    height INTEGER NOT NULL,
    parent_hash TEXT NOT NULL,
    chain_work TEXT NOT NULL,
    block_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS blocks_height ON blocks(height);
CREATE TABLE IF NOT EXISTS snapshots (
    height INTEGER PRIMARY KEY,
    hash TEXT NOT NULL,
    state_json TEXT NOT NULL
);
"""


class Storage:
    """A thin, explicit wrapper around one SQLite database file.

    Pass ``":memory:"`` for tests. The connection is opened in autocommit mode
    (``isolation_level=None``) so FastAPI's worker threads can share it, and every
    logical write is wrapped in an explicit ``BEGIN IMMEDIATE`` ... ``COMMIT``
    transaction guarded by ``self._lock``. Autocommit plus ``with connection:``
    would not be a transaction at all: nothing would issue the ``BEGIN``.
    """

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        self._lock = threading.RLock()
        self._depth = 0
        """How many :meth:`write` blocks are open, so nesting commits once."""
        try:
            # A node opens the store on its main thread and accepts blocks from
            # FastAPI's sync worker threads. The lock below serialises every
            # mutation, so the connection may safely be shared across threads;
            # without this flag SQLite refuses those writes outright.
            self._connection = sqlite3.connect(
                self.path, isolation_level=None, check_same_thread=False
            )
        except sqlite3.Error as exc:  # pragma: no cover - platform dependent
            raise StorageError(f"cannot open {self.path}: {exc}") from exc
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA synchronous=NORMAL")
        self._connection.executescript(_SCHEMA)
        self._check_version()

    # -- lifecycle ----------------------------------------------------------

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """Run the enclosed statements as one durable transaction.

        ``BEGIN IMMEDIATE`` takes SQLite's write lock before the first statement,
        so two writers cannot interleave and a reader never sees half a block.
        The outermost block commits; an exception in any block rolls the whole
        thing back, including a partial nested block, because the caller's work
        is a single fact or it is nothing.

        ``BaseException`` (not ``Exception``) is caught on purpose: a
        ``KeyboardInterrupt`` or a ``SystemExit`` between two statements is
        exactly the torn write this exists to prevent.
        """
        with self._lock:
            outermost = self._depth == 0
            if outermost:
                self._connection.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield self._connection
            except BaseException:
                self._depth -= 1
                if self._depth == 0:
                    self._connection.execute("ROLLBACK")
                raise
            self._depth -= 1
            if self._depth == 0:
                self._connection.execute("COMMIT")

    def write(self) -> AbstractContextManager[sqlite3.Connection]:
        """One durable transaction around several writes; nests inside an outer one.

        Exposed so a caller that writes more than one row group -- a synced
        branch *and* the tip it is adopted at -- can make them one commit.
        """
        return self._write()

    def _check_version(self) -> None:
        current = self.meta("schema_version")
        if current is None:
            self.set_meta("schema_version", str(SCHEMA_VERSION))
            return
        if current == str(SCHEMA_VERSION):
            return
        if current == "1":
            self._migrate_from_one()
            return
        raise StorageError(
            f"database {self.path} uses schema {current}, this build expects {SCHEMA_VERSION}"
        )

    def _migrate_from_one(self) -> None:
        """Drop the ``blocks.tip`` column a version-1 database carries.

        Nothing reads it any more -- ``meta.tip`` was always written beside it and
        is the value :func:`restore_chain` checks -- so a database that cannot be
        migrated (SQLite before 3.35 has no ``ALTER TABLE ... DROP COLUMN``) keeps
        an inert column instead of failing to open. Losing a mirror of the tip is
        not a reason to refuse to start; losing the tip is, and that row is
        untouched.
        """
        columns = {str(row[1]) for row in self._connection.execute("PRAGMA table_info(blocks)")}
        if "tip" in columns:
            with self._write():
                try:
                    self._connection.execute("ALTER TABLE blocks DROP COLUMN tip")
                except sqlite3.Error as exc:  # pragma: no cover - old SQLite
                    logger.warning("leaving the inert blocks.tip column in place: %s", exc)
        self.set_meta("schema_version", str(SCHEMA_VERSION))
        logger.info("migrated %s from schema 1 to %s", self.path, SCHEMA_VERSION)

    def close(self) -> None:
        """Close the database handle."""
        self._connection.close()

    def __enter__(self) -> Storage:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # -- metadata -----------------------------------------------------------

    def meta(self, key: str) -> str | None:
        """Read one metadata value."""
        row = self._connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row[0])

    def set_meta(self, key: str, value: str) -> None:
        """Write one metadata value."""
        with self._write():
            self._connection.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def bind_network(self, params: NetworkParams) -> None:
        """Refuse to reuse one database for two networks."""
        stored = self.meta("network")
        if stored is None:
            self.set_meta("network", params.network_id)
            return
        if stored != params.network_id:
            raise StorageError(f"database {self.path} holds {stored}, not {params.network_id}")

    # -- writes -------------------------------------------------------------

    def save_block(self, stored: StoredBlock, *, tip: bool) -> None:
        """Insert one block and optionally make it the adopted tip.

        One row, and -- when ``tip`` -- two ``meta`` rows, in one transaction, so
        the block and the fact that it is the tip commit together or not at all.
        Nothing here touches another block's row: the tip is ``meta``'s answer,
        not a column every block has to be rewritten to disagree with.
        """
        payload = json.dumps(
            stored.block.model_dump(mode="json", by_alias=True),
            sort_keys=True,
            separators=(",", ":"),
        )
        with self._write():
            self._connection.execute(
                "INSERT OR REPLACE INTO blocks"
                "(hash, height, parent_hash, chain_work, block_json) "
                "VALUES(?, ?, ?, ?, ?)",
                (
                    stored.block_hash,
                    stored.height,
                    stored.parent_hash,
                    str(stored.chain_work),
                    payload,
                ),
            )
            if tip:
                self._set_tip(stored.block_hash, stored.height)

    def _set_tip(self, block_hash: str, height: int) -> None:
        """Point ``meta`` at ``block_hash``; the caller owns the transaction."""
        self._connection.execute(
            "INSERT INTO meta(key, value) VALUES('tip', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (block_hash,),
        )
        self._connection.execute(
            "INSERT INTO meta(key, value) VALUES('height', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(height),),
        )

    def mark_tip(self, stored: StoredBlock) -> None:
        """Repair ``meta.tip`` to ``stored`` without rewriting the block table."""
        with self._write():
            self._set_tip(stored.block_hash, stored.height)

    def save_snapshot(
        self, stored: StoredBlock, *, state: State | None = None, keep: int | None = None
    ) -> None:
        """Persist a state snapshot for ``stored`` (cache only, never trusted).

        ``state`` overrides ``stored.state`` for a block whose state the caller
        has already reconnected (audit D-01: only a window of states is
        resident). ``keep`` prunes older snapshots in the same transaction, so a
        long-running node keeps a bounded number of full-state caches instead of
        one per ``snapshot_interval`` blocks forever (audit D-06).
        """
        resolved = state if state is not None else stored.state
        if resolved is None:
            raise StorageError(f"no state to snapshot for block {stored.block_hash}")
        payload = json.dumps(resolved.snapshot(), sort_keys=True, separators=(",", ":"))
        with self._write():
            self._connection.execute(
                "INSERT OR REPLACE INTO snapshots(height, hash, state_json) VALUES(?, ?, ?)",
                (stored.height, stored.block_hash, payload),
            )
            if keep is not None:
                self._prune_snapshots_locked(keep)

    def prune_snapshots(self, *, keep: int) -> int:
        """Delete all but the newest ``keep`` state snapshots; return the count.

        Only snapshots are pruned. Block bodies and the PGNs inside their
        proofs are archival: a pruned block body cannot be re-served to a peer,
        re-indexed by an explorer or replayed to verify the chain, and the node
        has no way to fetch it back. A snapshot, by contrast, is a cache that
        :func:`restore_chain` re-derives from the blocks and checks against the
        replayed state root, so keeping a bounded number of them changes how
        long a restart takes, never what the node believes.
        """
        with self._write():
            return self._prune_snapshots_locked(keep)

    def _prune_snapshots_locked(self, keep: int) -> int:
        """``prune_snapshots`` body; the caller owns the transaction."""
        if keep < 1:
            raise StorageError(f"keep at least one snapshot, not {keep}")
        rows = self._connection.execute(
            "SELECT height FROM snapshots ORDER BY height DESC"
        ).fetchall()
        doomed = [int(height) for (height,) in rows[keep:]]
        for height in doomed:
            self._connection.execute("DELETE FROM snapshots WHERE height = ?", (height,))
        return len(doomed)

    def snapshot_heights(self) -> list[int]:
        """Every stored snapshot height, newest first."""
        rows = self._connection.execute(
            "SELECT height FROM snapshots ORDER BY height DESC"
        ).fetchall()
        return [int(height) for (height,) in rows]

    def stats(self) -> StorageStats:
        """Sizes and counts an operator needs to watch growth."""
        block_rows = self._connection.execute(
            "SELECT COUNT(*), COALESCE(SUM(LENGTH(block_json)), 0) FROM blocks"
        ).fetchone()
        snapshot_rows = self._connection.execute(
            "SELECT COUNT(*), COALESCE(SUM(LENGTH(state_json)), 0), MIN(height), MAX(height) "
            "FROM snapshots"
        ).fetchone()
        assert block_rows is not None and snapshot_rows is not None
        return StorageStats(
            path=self.path,
            bytes=_database_bytes(self.path),
            blocks=int(block_rows[0]),
            block_bytes=int(block_rows[1]),
            snapshots=int(snapshot_rows[0]),
            snapshot_bytes=int(snapshot_rows[1]),
            oldest_snapshot=None if snapshot_rows[2] is None else int(snapshot_rows[2]),
            newest_snapshot=None if snapshot_rows[3] is None else int(snapshot_rows[3]),
        )

    def export_pgn(
        self, directory: Path, *, start_height: int = 0, end_height: int | None = None
    ) -> int:
        """Write every stored proof's PGN to ``directory``; return the count.

        One file per game, named ``<height>-<proof_id[:12]>.pgn``, so a
        directory listing is also a height index. An existing file is not
        rewritten, which makes a repeated export cheap and safe to schedule.
        """
        directory.mkdir(parents=True, exist_ok=True)
        written = 0
        for block in self.iter_blocks():
            if block.header.height < start_height:
                continue
            if end_height is not None and block.header.height > end_height:
                continue
            for proof in block.proofs:
                target = directory / f"{block.header.height:08d}-{proof.proof_id[:12]}.pgn"
                if target.exists():
                    continue
                target.write_text(proof.pgn, encoding="utf-8")
                written += 1
        return written

    # -- reads --------------------------------------------------------------

    def has_block(self, block_hash: str) -> bool:
        """Whether ``block_hash`` is stored: one primary-key lookup.

        Used by ``NodeService`` to tell a block this node already wrote from
        one it connected only in memory -- a block reached through the orphan
        pool is connected by its parent's ingest and never persisted itself, so
        the chain's own ``has`` is not the answer.
        """
        row = self._connection.execute(
            "SELECT 1 FROM blocks WHERE hash = ?", (block_hash,)
        ).fetchone()
        return row is not None

    def block_count(self) -> int:
        """How many blocks are stored."""
        row = self._connection.execute("SELECT COUNT(*) FROM blocks").fetchone()
        return int(row[0])

    def tip_hash(self) -> str | None:
        """The persisted tip hash, if any."""
        return self.meta("tip")

    def iter_blocks(self, *, from_height: int = 0) -> Iterator[Block]:
        """Every stored block at or above ``from_height``, lowest height first."""
        cursor = self._connection.execute(
            "SELECT block_json FROM blocks WHERE height >= ? ORDER BY height ASC, hash ASC",
            (from_height,),
        )
        for (payload,) in cursor:
            try:
                yield Block.model_validate(json.loads(payload))
            except ValueError as exc:
                raise StorageError(f"stored block is corrupt: {exc}") from exc

    def iter_stored_blocks(self, *, to_height: int | None = None) -> Iterator[StoredBlock]:
        """Stored blocks as metadata-only :class:`StoredBlock`s, lowest first.

        No state is attached: this is the ancestor chain a snapshot replay needs
        to insert so height lookups and fork choice work below the seed. The
        state is exactly what the replay deliberately does not re-derive for
        those blocks (audit D-06).
        """
        query = (
            "SELECT hash, height, parent_hash, chain_work, block_json FROM blocks "
            "WHERE height <= ? ORDER BY height ASC, hash ASC"
            if to_height is not None
            else "SELECT hash, height, parent_hash, chain_work, block_json FROM blocks "
            "ORDER BY height ASC, hash ASC"
        )
        parameters: tuple[object, ...] = () if to_height is None else (to_height,)
        for block_hash, height, parent_hash, chain_work, payload in self._connection.execute(
            query, parameters
        ):
            try:
                block = Block.model_validate(json.loads(payload))
            except ValueError as exc:
                raise StorageError(f"stored block is corrupt: {exc}") from exc
            yield StoredBlock(
                block=block,
                block_hash=str(block_hash),
                parent_hash=str(parent_hash),
                height=int(height),
                chain_work=int(chain_work),
            )

    def latest_snapshot(self, params: NetworkParams) -> StoredBlock | None:
        """The highest stored snapshot, rebuilt as a partial :class:`StoredBlock`."""
        row = self._connection.execute(
            "SELECT height, hash, state_json FROM snapshots ORDER BY height DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        height, block_hash, state_json = row
        try:
            document = json.loads(state_json)
            state = State.from_snapshot(params, document)
        except (ValueError, KeyError, StateError) as exc:
            raise StorageError(f"stored snapshot at height {height} is corrupt: {exc}") from exc
        block_row = self._connection.execute(
            "SELECT block_json, parent_hash, chain_work FROM blocks WHERE hash = ?",
            (block_hash,),
        ).fetchone()
        if block_row is None:
            raise StorageError(f"snapshot names an unknown block {block_hash}")
        block = Block.model_validate(json.loads(block_row[0]))
        return StoredBlock(
            block=block,
            block_hash=block_hash,
            parent_hash=block_row[1],
            height=height,
            chain_work=int(block_row[2]),
            state=state,
        )


def persist_chain(chain: Chain, storage: Storage, *, tip: StoredBlock | None = None) -> int:
    """Write the adopted branch (and optionally the tip) to ``storage``.

    Returns the number of blocks written. Snapshots are taken every
    ``snapshot_interval`` blocks.

    A snapshot needs a state, and the chain retains only a window of them
    (audit D-01), so one is reconnected here for each snapshot height. That is a
    batch cost paid once per call: the normal node path writes each block as it
    is accepted, where the state is still in hand.

    The whole branch is one transaction: "these blocks arrived and this one is the
    tip" is a single fact, and a crash halfway through a 512-block sync must leave
    the store at the height it started from rather than at a height whose tip
    row was never written. It is also one fsync instead of one per block.
    """
    storage.bind_network(chain.params)
    written = 0
    target = tip or chain.tip
    with storage.write():
        for stored in chain.main_chain():
            storage.save_block(stored, tip=False)
            if stored.height % chain.params.snapshot_interval == 0:
                storage.save_snapshot(stored, state=chain.state_of(stored))
            written += 1
        storage.save_block(target, tip=True)
    return written


def _cached_state(storage: Storage, params: NetworkParams) -> StoredBlock | None:
    """The latest snapshot, or ``None`` when the cache cannot be used.

    A snapshot is a cache, and its own block header is what makes it checkable
    *before* anything is replayed: the header commits to the root of the state
    that block produces, so comparing the parsed state's root to
    ``header.state_root`` (and its height to the header's) rejects a truncated,
    tampered or stale row without touching the block table. A snapshot that
    fails -- a corrupt row, or one written by a build whose ledger arithmetic
    differed, such as the balance bug in audit C-01 -- is a cache miss, not a
    reason to refuse to start.
    """
    try:
        snapshot = storage.latest_snapshot(params)
    except StorageError as exc:
        logger.warning("ignoring an unusable state snapshot: %s", exc)
        return None
    if snapshot is None or snapshot.state is None:
        return None
    if snapshot.state.height != snapshot.height:
        logger.warning(
            "ignoring a state snapshot at height %d: it holds a height-%d state",
            snapshot.height,
            snapshot.state.height,
        )
        return None
    if snapshot.state.state_root() != snapshot.block.header.state_root:
        logger.warning(
            "ignoring a state snapshot at height %d: it does not match its own block header "
            "(snapshot %s, header %s)",
            snapshot.height,
            snapshot.state.state_root(),
            snapshot.block.header.state_root,
        )
        return None
    return snapshot


def _seed_chain(chain: Chain, storage: Storage, snapshot: StoredBlock) -> None:
    """Insert the snapshot's branch up to its block and adopt it (audit D-06).

    The blocks below the snapshot are inserted as metadata only: fork choice
    needs their hashes, heights and cumulative work, and their states are
    precisely what the snapshot replaces.
    """
    ancestors = list(storage.iter_stored_blocks(to_height=snapshot.height - 1))
    chain.seed(snapshot, ancestors=ancestors)


def _replay(
    storage: Storage,
    params: NetworkParams,
    genesis_block: Block,
    genesis_state: State,
    *,
    snapshot: StoredBlock | None = None,
) -> Chain:
    """Connect the stored blocks, from ``snapshot`` when one is usable."""
    chain = Chain(params=params, genesis_block=genesis_block, genesis_state=genesis_state)
    start = 0
    if snapshot is not None:
        _seed_chain(chain, storage, snapshot)
        start = snapshot.height + 1
    for block in storage.iter_blocks(from_height=start):
        chain.add_block(block)
    return chain


def restore_chain(
    params: NetworkParams,
    genesis_block: Block,
    genesis_state: State,
    storage: Storage,
    *,
    from_scratch: bool = False,
    snapshot_keep: int | None = None,
) -> Chain:
    """Rebuild a chain from ``storage``, starting at the latest snapshot.

    A snapshot is a cache that can now actually shorten startup (audit D-06):
    the blocks it covers are inserted, never connected, and the replay runs from
    ``snapshot.height + 1``. Trust does not move to the disk. The snapshot is
    checked against its own block header before it is used, and the **first block
    after it** commits to the root of the entire state it produces -- a header
    whose ``state_root`` differs is rejected by :mod:`sccp.chain.block` -- so a
    wrong balance, a missing account or a stale registry in the cache fails that
    block and the replay is retried from genesis. ``from_scratch`` skips the
    cache entirely, for an operator who wants the paranoid path.

    The stored tip is *not* a cache, but it is repairable. A tip that names a
    block the store holds but is not the heaviest block is exactly the shape a
    torn write leaves behind -- the block committed, its tip row did not. The
    heaviest block *is* the tip by the fork-choice rule the replayed chain just
    applied, so the store is repaired in place and logged instead of refused.
    A tip that names no stored block at all is still a hard error: there is
    nothing to repair it from, and guessing would hide a real database swap.
    """
    storage.bind_network(params)
    snapshot = None if from_scratch else _cached_state(storage, params)
    if snapshot is None:
        chain = _replay(storage, params, genesis_block, genesis_state)
    else:
        try:
            chain = _replay(storage, params, genesis_block, genesis_state, snapshot=snapshot)
        except (ChainError, BlockValidationError) as exc:
            logger.warning(
                "ignoring a state snapshot at height %d: connecting its successor failed "
                "(%s); restarting the replay from genesis",
                snapshot.height,
                exc,
            )
            chain = _replay(storage, params, genesis_block, genesis_state)
    if snapshot_keep is not None:
        storage.prune_snapshots(keep=snapshot_keep)
    stored_tip = storage.tip_hash()
    if stored_tip is not None and stored_tip != chain.tip_hash:
        if chain.get(stored_tip) is None:
            raise StorageError(
                f"stored tip {stored_tip} is not a stored block ({chain.tip_hash} is the "
                "heaviest); the database is inconsistent"
            )
        logger.warning(
            "repairing a torn tip write: meta.tip named %s, the heaviest block is %s; "
            "rewriting the tip row",
            stored_tip,
            chain.tip_hash,
        )
        storage.mark_tip(chain.tip)
    return chain


__all__ = ["SCHEMA_VERSION", "Storage", "StorageStats", "persist_chain", "restore_chain"]
