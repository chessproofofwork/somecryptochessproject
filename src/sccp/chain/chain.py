"""Fork choice, block storage in memory and reorg handling (PROTOCOL.md sections 12-13).

Every stored block keeps the state it produces. States are pure functions of the
ancestor chain, so a side branch is validated exactly like the main chain and a
reorg is just "adopt the other branch's tip". At prototype scale the memory cost
of that cache is irrelevant; :mod:`sccp.chain.storage` keeps the durable copy and
periodic snapshots for restarts.

Fork choice sums the work each block *earns*: the seal, plus ``k * WIN_UNIT``
only when the block carries the proofs it owes
(:func:`sccp.chain.difficulty.earned_block_work`). Ties are broken by the lower
block hash so two nodes always agree.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sccp.chain.block import ConnectedBlock, block_hash, checkpoint_hash, connect_block
from sccp.chain.finality import FinalityCheckpoint
from sccp.chain.genesis import load_genesis
from sccp.chain.state import State
from sccp.chess.openings import OpeningBook
from sccp.config import NetworkParams, get_network
from sccp.errors import ChainError
from sccp.protocol.models import Block, BlockHeader, Transaction, WinProof

MAX_ORPHANS = 64
"""Blocks kept waiting for an unknown parent; the oldest is dropped past this."""


@dataclass(slots=True)
class StoredBlock:
    """A validated block plus the state it produces and its cumulative work."""

    block: Block
    block_hash: str
    parent_hash: str
    height: int
    chain_work: int
    state: State

    @property
    def header(self) -> BlockHeader:
        """The block header."""
        return self.block.header


@dataclass(frozen=True, slots=True)
class Reorg:
    """A fork-choice change: which blocks left the main chain and which joined."""

    old_tip: str
    new_tip: str
    orphaned: tuple[Block, ...]
    adopted: tuple[Block, ...]

    @property
    def orphaned_transactions(self) -> tuple[Transaction, ...]:
        """Transactions from the discarded branch, ready for rebroadcast."""
        return tuple(tx for block in self.orphaned for tx in block.transactions)

    @property
    def orphaned_proofs(self) -> tuple[WinProof, ...]:
        """Proofs from the discarded branch, ready for rebroadcast."""
        return tuple(proof for block in self.orphaned for proof in block.proofs)


@dataclass(slots=True)
class Chain:
    """An in-memory block tree rooted at a pinned genesis block."""

    params: NetworkParams
    genesis_block: Block
    genesis_state: State
    blocks: dict[str, StoredBlock] = field(default_factory=dict)
    orphans: dict[str, list[Block]] = field(default_factory=dict)
    max_orphans: int = MAX_ORPHANS
    """How many blocks may wait for an unknown parent before the oldest goes."""
    book: OpeningBook | None = None
    _tip: str = ""
    _main: list[str] = field(default_factory=list)
    """``_main[height] -> hash`` for the adopted branch.

    Every block lookup used to walk parents: ``block_at_height`` materialised the
    whole branch per call and ``is_main_chain`` walked every ancestor per call, on
    request paths that call them per item (audit D-07). The index is rebuilt only
    when the tip moves -- which never happens more often than once per block --
    so a lookup is O(1) and the rebuild is paid once instead of per reader.
    """

    def __post_init__(self) -> None:
        if self.genesis_state.height != 0:
            raise ChainError("the genesis state must be at height 0")
        root_hash = block_hash(self.genesis_block.header)
        if self.genesis_block.header.height != 0:
            raise ChainError("the genesis block must be at height 0")
        self.blocks[root_hash] = StoredBlock(
            block=self.genesis_block,
            block_hash=root_hash,
            parent_hash=self.genesis_block.header.prev_hash,
            height=0,
            chain_work=self.genesis_state.difficulty.work if self.genesis_state.difficulty else 0,
            state=self.genesis_state,
        )
        self._adopt(root_hash)

    @classmethod
    def from_genesis_file(
        cls,
        network: str | NetworkParams,
        path: str,
        *,
        params: NetworkParams | None = None,
    ) -> Chain:
        """Build a chain whose height-0 block comes from a genesis document."""
        resolved = params or get_network(network)
        block, state = load_genesis(path, resolved)
        return cls(params=resolved, genesis_block=block, genesis_state=state)

    # -- accessors ----------------------------------------------------------

    @property
    def genesis_hash(self) -> str:
        """The hash of the height-0 block."""
        return next(iter(self.blocks))

    @property
    def tip_hash(self) -> str:
        """The hash of the current best block."""
        return self._tip

    @property
    def tip(self) -> StoredBlock:
        """The current best block."""
        return self.blocks[self._tip]

    @property
    def height(self) -> int:
        """The height of the current best block."""
        return self.tip.height

    @property
    def state(self) -> State:
        """The state after applying the current best block."""
        return self.tip.state

    def get(self, block_hash_hex: str) -> StoredBlock | None:
        """The stored block with this hash, if any."""
        return self.blocks.get(block_hash_hex)

    def has(self, block_hash_hex: str) -> bool:
        """Whether this hash is stored."""
        return block_hash_hex in self.blocks

    def ancestors(self, block_hash_hex: str) -> list[StoredBlock]:
        """The block and all its ancestors, newest first."""
        path: list[StoredBlock] = []
        current = self.blocks.get(block_hash_hex)
        while current is not None:
            path.append(current)
            if current.height == 0:
                break
            current = self.blocks.get(current.parent_hash)
        return path

    def main_chain(self) -> list[StoredBlock]:
        """The adopted branch, genesis first."""
        return [self.blocks[hash_hex] for hash_hex in self._main]

    def block_at_height(self, height: int) -> StoredBlock | None:
        """The adopted block at ``height``, if it exists."""
        if height < 0 or height >= len(self._main):
            return None
        return self.blocks[self._main[height]]

    def is_main_chain(self, block_hash_hex: str) -> bool:
        """Whether ``block_hash_hex`` is on the adopted branch."""
        stored = self.blocks.get(block_hash_hex)
        if stored is None:
            return False
        if stored.height >= len(self._main):
            return False
        return self._main[stored.height] == block_hash_hex

    def _adopt(self, block_hash_hex: str) -> None:
        """Make ``block_hash_hex`` the tip and rebuild the height index.

        The only writer of ``_tip`` and ``_main``: keeping them in one function is
        what makes the index impossible to leave stale. Rebuilding walks the new
        tip's ancestors once, which is the same walk every reader used to do.

        The branch is published *before* the tip. Request threads read
        ``tip_hash`` first and then walk (a cache key, then the data it keys), so
        this order means such a reader can only ever pair an old key with data
        at least as new -- a dead cache entry -- and never a new tip with a stale
        branch, which would be served forever (audit D-10).
        """
        branch = self.ancestors(block_hash_hex)
        self._main = [stored.block_hash for stored in reversed(branch)]
        self._tip = block_hash_hex

    def finality_checkpoint_at(self, height: int, block_hash_hex: str) -> FinalityCheckpoint | None:
        """The stored checkpoint a finality set names, if it is on this tip's branch.

        ``block_hash_hex`` is a :func:`sccp.chain.block.checkpoint_hash`, which
        excludes the checkpoint header's own finality set. A caller cannot use
        this to point at a side branch: only the adopted tip's ancestors are
        searched.
        """
        stored = self.block_at_height(height)
        if stored is not None and checkpoint_hash(stored.header) == block_hash_hex:
            return FinalityCheckpoint(
                height=stored.height,
                block_hash=block_hash_hex,
                state=stored.state,
            )
        return None

    def _checkpoint_for(self, block: Block) -> FinalityCheckpoint | None:
        """Resolve the checkpoint named by ``block``'s finality set, if any."""
        requested = block.header.finality
        if requested is None:
            return None
        parent = self.blocks.get(block.header.prev_hash)
        if parent is None:
            return None
        for stored in self.ancestors(parent.block_hash):
            if stored.height != requested.height:
                continue
            if checkpoint_hash(stored.header) == requested.block_hash:
                return FinalityCheckpoint(
                    height=stored.height,
                    block_hash=requested.block_hash,
                    state=stored.state,
                )
        return None

    def _crosses_finality(self, candidate: StoredBlock) -> bool:
        """Whether adopting ``candidate`` would replace the finalised checkpoint."""
        current = self.blocks[self._tip]
        finalized_height = current.state.finalized_height
        if finalized_height <= 0:
            return False
        finalized_hash = current.state.finalized_hash
        for stored in self.ancestors(candidate.block_hash):
            if stored.height != finalized_height:
                continue
            return checkpoint_hash(stored.header) != finalized_hash
        return True

    # -- append and fork choice ---------------------------------------------

    def add_block(self, block: Block, *, now: int | None = None) -> Reorg | None:
        """Validate and store ``block``; return a :class:`Reorg` if the tip moves.

        A block whose parent is unknown is kept as an orphan and replayed when
        the parent arrives. Re-adding a known block is a no-op, which makes
        gossip and retries idempotent.
        """
        hash_hex = block_hash(block.header)
        if hash_hex in self.blocks:
            return None
        parent = self.blocks.get(block.header.prev_hash)
        if parent is None:
            self._remember_orphan(block)
            return None

        connected: ConnectedBlock = connect_block(
            block,
            params=self.params,
            parent_state=parent.state,
            parent_hash=parent.block_hash,
            now=now,
            book=self.book,
            checkpoint=self._checkpoint_for(block),
        )
        stored = StoredBlock(
            block=block,
            block_hash=hash_hex,
            parent_hash=parent.block_hash,
            height=block.header.height,
            chain_work=parent.chain_work + connected.work,
            state=connected.state,
        )
        self.blocks[hash_hex] = stored

        pending = self.orphans.pop(hash_hex, [])
        reorg = self._adopt_if_better(stored)
        for child in pending:
            child_reorg = self.add_block(child, now=now)
            if reorg is None and child_reorg is not None:
                reorg = child_reorg
        return reorg

    def add_blocks(
        self, blocks: list[Block] | tuple[Block, ...], *, now: int | None = None
    ) -> list[Reorg]:
        """Add several blocks in order and return the reorgs they caused."""
        reorgs: list[Reorg] = []
        for block in blocks:
            reorg = self.add_block(block, now=now)
            if reorg is not None:
                reorgs.append(reorg)
        return reorgs

    def pending_orphans(self) -> int:
        """How many blocks are waiting for an unknown parent."""
        return sum(len(items) for items in self.orphans.values())

    def _remember_orphan(self, block: Block) -> None:
        """Keep ``block`` for a parent that may still arrive, within bounds.

        The orphan pool is attacker-reachable through gossip: a peer can send
        blocks whose parent never exists. It is therefore bounded -- by total
        size, with the oldest parent's blocks dropped first, and by repetition,
        since the same block retransmitted is already pending.
        """
        digest = block_hash(block.header)
        bucket = self.orphans.setdefault(block.header.prev_hash, [])
        if any(block_hash(pending.header) == digest for pending in bucket):
            return
        bucket.append(block)
        if self.max_orphans < 0:  # unbounded, for tests that want the pool to grow
            return
        while self.pending_orphans() > self.max_orphans:
            oldest = next(iter(self.orphans))
            dropped = self.orphans[oldest]
            dropped.pop(0)
            if not dropped:
                del self.orphans[oldest]

    def _adopt_if_better(self, candidate: StoredBlock) -> Reorg | None:
        current = self.blocks[self._tip]
        if not self._better(candidate, current):
            return None
        if self._crosses_finality(candidate):
            # The block is valid on its own branch, but this node has already
            # finalised a different block at that height and will not reorg it.
            return None
        old_tip = self._tip
        fork = self._fork_point(candidate, current)
        orphaned = tuple(
            stored.block
            for stored in reversed(self.ancestors(old_tip))
            if stored.height > fork.height
        )
        adopted = tuple(
            stored.block
            for stored in reversed(self.ancestors(candidate.block_hash))
            if stored.height > fork.height
        )
        self._adopt(candidate.block_hash)
        return Reorg(
            old_tip=old_tip,
            new_tip=self._tip,
            orphaned=orphaned,
            adopted=adopted,
        )

    def _fork_point(self, a: StoredBlock, b: StoredBlock) -> StoredBlock:
        """The highest block both branches have in common."""
        b_ancestors = {stored.block_hash for stored in self.ancestors(b.block_hash)}
        for stored in self.ancestors(a.block_hash):
            if stored.block_hash in b_ancestors:
                return stored
        raise ChainError("stored blocks do not share the genesis block")

    @staticmethod
    def _better(a: StoredBlock, b: StoredBlock) -> bool:
        """Heaviest cumulative work wins; ties break on the lower block hash."""
        return (a.chain_work, -int(a.block_hash, 16)) > (b.chain_work, -int(b.block_hash, 16))


def new_chain_from_document(
    network: str | NetworkParams,
    document: dict[str, object],
) -> Chain:
    """Build a chain directly from an in-memory genesis document."""
    from sccp.chain.genesis import parse_genesis_document

    params = get_network(network)
    block, state = parse_genesis_document(params, document)
    return Chain(params=params, genesis_block=block, genesis_state=state)


__all__ = [
    "Chain",
    "Reorg",
    "StoredBlock",
    "new_chain_from_document",
]
