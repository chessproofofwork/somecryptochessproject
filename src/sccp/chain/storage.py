"""SQLite persistence with snapshots (PROTOCOL.md sections 12-13).

The store keeps three things: canonical block JSON, the adopted tip, and periodic
state snapshots. A restart replays blocks from the last snapshot, so it never
trusts the stored state blindly -- the snapshot is only a cache and its
``state_root`` is checked against the replayed state.

WAL mode is enabled so a node can read while a block is being written, and a
schema version is stored in ``meta`` so an incompatible database fails loudly
instead of being misread.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from sccp.chain.chain import Chain, StoredBlock
from sccp.chain.state import State
from sccp.config import NetworkParams
from sccp.errors import StateError, StorageError
from sccp.protocol.models import Block

SCHEMA_VERSION = 1
"""Bumped whenever the on-disk layout changes incompatibly."""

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
    block_json TEXT NOT NULL,
    tip INTEGER NOT NULL DEFAULT 0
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

    Pass ``":memory:"`` for tests. The connection is opened in autocommit mode and
    every write is wrapped in an explicit transaction.
    """

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        try:
            # A node opens the store on its main thread and accepts blocks from
            # FastAPI's sync worker threads. NodeService.write_lock serialises
            # every mutation, so the connection may safely be shared across
            # threads; without this flag SQLite refuses those writes outright.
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

    def _check_version(self) -> None:
        current = self.meta("schema_version")
        if current is None:
            self.set_meta("schema_version", str(SCHEMA_VERSION))
            return
        if current != str(SCHEMA_VERSION):
            raise StorageError(
                f"database {self.path} uses schema {current}, this build expects {SCHEMA_VERSION}"
            )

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
        """Insert one block and optionally mark it as the tip."""
        payload = json.dumps(
            stored.block.model_dump(mode="json", by_alias=True),
            sort_keys=True,
            separators=(",", ":"),
        )
        with self._connection:
            self._connection.execute(
                "INSERT OR REPLACE INTO blocks"
                "(hash, height, parent_hash, chain_work, block_json, tip) "
                "VALUES(?, ?, ?, ?, ?, 0)",
                (
                    stored.block_hash,
                    stored.height,
                    stored.parent_hash,
                    str(stored.chain_work),
                    payload,
                ),
            )
            if tip:
                self._connection.execute("UPDATE blocks SET tip = 0")
                self._connection.execute(
                    "UPDATE blocks SET tip = 1 WHERE hash = ?", (stored.block_hash,)
                )
                self.set_meta("tip", stored.block_hash)
                self.set_meta("height", str(stored.height))

    def save_snapshot(self, stored: StoredBlock) -> None:
        """Persist a state snapshot for ``stored`` (cache only, never trusted)."""
        payload = json.dumps(stored.state.snapshot(), sort_keys=True, separators=(",", ":"))
        self._connection.execute(
            "INSERT OR REPLACE INTO snapshots(height, hash, state_json) VALUES(?, ?, ?)",
            (stored.height, stored.block_hash, payload),
        )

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
        if keep < 1:
            raise StorageError(f"keep at least one snapshot, not {keep}")
        rows = self._connection.execute(
            "SELECT height FROM snapshots ORDER BY height DESC"
        ).fetchall()
        doomed = [int(height) for (height,) in rows[keep:]]
        with self._connection:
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

    def block_count(self) -> int:
        """How many blocks are stored."""
        row = self._connection.execute("SELECT COUNT(*) FROM blocks").fetchone()
        return int(row[0])

    def tip_hash(self) -> str | None:
        """The persisted tip hash, if any."""
        return self.meta("tip")

    def iter_blocks(self) -> Iterator[Block]:
        """Every stored block, lowest height first."""
        cursor = self._connection.execute(
            "SELECT block_json FROM blocks ORDER BY height ASC, hash ASC"
        )
        for (payload,) in cursor:
            try:
                yield Block.model_validate(json.loads(payload))
            except ValueError as exc:
                raise StorageError(f"stored block is corrupt: {exc}") from exc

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
    """
    storage.bind_network(chain.params)
    written = 0
    for stored in chain.main_chain():
        storage.save_block(stored, tip=False)
        if stored.height % chain.params.snapshot_interval == 0:
            storage.save_snapshot(stored)
        written += 1
    target = tip or chain.tip
    storage.save_block(target, tip=True)
    return written


def _cached_state(storage: Storage, params: NetworkParams) -> StoredBlock | None:
    """The latest snapshot, or ``None`` when the cache cannot be used.

    A snapshot is a cache: :func:`restore_chain` re-derives the state from the
    blocks in either case, and every block it replays is checked against its own
    header ``state_root``. So a snapshot that will not load -- a corrupt row, or
    one written by a build whose ledger arithmetic differed, such as the balance
    bug in audit C-01 -- is a cache miss, not a reason to refuse to start. The
    node logs it and replays, which is what an operator needs to be able to do.
    """
    try:
        return storage.latest_snapshot(params)
    except StorageError as exc:
        logger.warning("ignoring an unusable state snapshot: %s", exc)
        return None


def restore_chain(
    params: NetworkParams,
    genesis_block: Block,
    genesis_state: State,
    storage: Storage,
) -> Chain:
    """Rebuild a chain from ``storage`` by replaying blocks through validation.

    The latest snapshot is loaded as a cache and then checked: the replayed
    state's root must match the snapshot's. A mismatch means the cache is stale
    or corrupt, so the snapshot is discarded and logged rather than trusted --
    the replay is authoritative either way, because ``Chain.add_block`` checks
    each header's ``state_root`` against the state that block actually produces.

    The stored tip is *not* a cache. A tip that disagrees with the heaviest block
    the store holds means the block table itself is inconsistent, and that stays
    a hard error.
    """
    storage.bind_network(params)
    chain = Chain(params=params, genesis_block=genesis_block, genesis_state=genesis_state)
    snapshot = _cached_state(storage, params)
    for block in storage.iter_blocks():
        chain.add_block(block)
    if snapshot is not None:
        replayed = chain.get(snapshot.block_hash)
        if replayed is None:
            logger.warning(
                "ignoring a state snapshot at height %d: its block is not on a known branch",
                snapshot.height,
            )
        elif replayed.state.state_root() != snapshot.state.state_root():
            logger.warning(
                "ignoring a state snapshot at height %d: it disagrees with the replayed state "
                "(snapshot %s, replay %s)",
                snapshot.height,
                snapshot.state.state_root(),
                replayed.state.state_root(),
            )
    stored_tip = storage.tip_hash()
    if stored_tip is not None and stored_tip != chain.tip_hash:
        raise StorageError(
            f"stored tip {stored_tip} is not the heaviest block ({chain.tip_hash}); "
            "the database is inconsistent"
        )
    return chain


__all__ = ["SCHEMA_VERSION", "Storage", "StorageStats", "persist_chain", "restore_chain"]
