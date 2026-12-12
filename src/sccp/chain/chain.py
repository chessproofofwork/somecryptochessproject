"""Fork choice, block storage in memory and reorg handling (PROTOCOL.md sections 12-13).

A stored block keeps the block itself and the cumulative work that makes it a
fork-choice candidate. The state it produces is a *cache*: the chain retains one
for the tip and the last :attr:`Chain.state_window` adopted blocks, and
reconnects anything older from its nearest retained ancestor on demand. Keeping
a full state per block forever costs O(height x accounts) -- ~20 MiB per block at
50,000 accounts on mainnet's ten-minute blocks (audit D-01, appendix A.2) --
while a reconnection is a few hundred milliseconds and happens when a branch is
abandoned, not once per block.

Fork choice sums the work each block *earns*: the seal, plus ``k * WIN_UNIT``
only when the block carries the proofs it owes
(:func:`sccp.chain.difficulty.earned_block_work`). Ties are broken by the lower
block hash so two nodes always agree.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace

from sccp.chain.block import ConnectedBlock, block_hash, checkpoint_hash, connect_block
from sccp.chain.finality import FinalityCheckpoint, checkpoint_height_for_tip
from sccp.chain.genesis import load_genesis
from sccp.chain.state import State
from sccp.chess.openings import OpeningBook
from sccp.config import NetworkParams, get_network
from sccp.errors import ChainError
from sccp.protocol.models import Block, BlockHeader, Transaction, WinProof

MAX_ORPHANS = 64
"""Blocks kept waiting for an unknown parent; the oldest is dropped past this."""

DEFAULT_STATE_WINDOW = 4
"""How many adopted states stay resident, tips included (audit D-01).

Four covers what the request paths ask for without a reconnection: the tip
itself, the parent a reorg compares against, and the two most recent blocks a
client is likely to page through. Anything older is rebuilt from the nearest
retained ancestor.
"""

DEFAULT_BOUNDARY_STATES = 16
"""How many epoch-boundary states stay resident on top of the tip window.

The one read that reaches below :data:`DEFAULT_STATE_WINDOW` is the finality
walk: it asks for the state at an epoch boundary, which is usually older than
four blocks, and rebuilding it means replaying from genesis. A replay is not
cheap -- it re-verifies a drand pairing at every epoch boundary (35ms each) and
replays the PGN of every proof the blocks settled -- and on the 2026-12-11
testnet it was still running after 90 seconds while the node answered
``/v1/status`` in milliseconds.

Every node has already computed those boundary states once, when it connected
the blocks, and discarded them. Keeping the last sixteen turns the walk's replay
into a dict lookup; at a five-block epoch that is eighty blocks of coverage,
which is more than the lag a healthy chain sees and enough that a restart's
bootstrap walk finds its boundary resident too.
"""


@dataclass(slots=True)
class StoredBlock:
    """A validated block plus the state it produces and its cumulative work.

    ``state`` is set only while the chain retains it: the tip, the last
    :attr:`Chain.state_window` adopted blocks and the last
    :attr:`Chain.boundary_states` epoch boundaries keep one, everything older is
    reconnected on demand by :meth:`Chain.state_of` (audit D-01). A stored block
    with ``state is None`` is still a complete block -- its header and body are
    untouched -- so it can be served, indexed and replayed.
    """

    block: Block
    block_hash: str
    parent_hash: str
    height: int
    chain_work: int
    state: State | None = None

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
    state_window: int = DEFAULT_STATE_WINDOW
    """How many adopted states stay resident, tips included (audit D-01).

    At least one: the tip's state is what the mempool, ``/v1/status`` and the
    next block are all written against. Raising it trades memory for avoiding a
    reconnection on a reorg deeper than the window.
    """
    boundary_states: int = DEFAULT_BOUNDARY_STATES
    """How many epoch-boundary states stay resident on top of the tip window.

    The finality walk reads the state at a boundary, which the tip window does not
    hold; :data:`DEFAULT_BOUNDARY_STATES` says why that is worth sixteen states.
    Zero restores the old behaviour (every boundary read replays), which is what
    the tests that count replays use.
    """
    _retained: set[str] = field(default_factory=set)
    """Hashes whose :attr:`StoredBlock.state` is currently populated.

    A set, not a scan of ``blocks``, so eviction stays O(window) per block
    instead of making adoption O(height).
    """
    _pinned: dict[str, State] = field(default_factory=dict)
    """Reconnected epoch-boundary states, oldest evicted first.

    ``/v1/finality`` and a block's finality set both need the state at an epoch
    boundary, which is older than the window on a running chain. Rebuilding one
    is a replay from the nearest retained ancestor, so the result is kept here
    instead of being thrown away after a single use.
    """

    def __post_init__(self) -> None:
        if self.genesis_state.height != 0:
            raise ChainError("the genesis state must be at height 0")
        if self.state_window < 1:
            raise ChainError(f"state_window must be at least 1, not {self.state_window}")
        committed = self.genesis_block.header.rules_hash
        if committed is not None and committed != self.params.rules_hash:
            # The genesis header is what attests the rule set; a node whose
            # parameters derive a different one is on a different chain from
            # height 0, and this is where that has to fail (audit D-14).
            raise ChainError(
                f"genesis commits rule set {committed}, these parameters are "
                f"{self.params.rules_hash}; this node is on a different chain"
            )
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
        # The genesis state is never evicted: it is the base every reconnection
        # replays from, so evicting it would turn a reorg into an impossible
        # rebuild.
        self._retained.add(root_hash)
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
        state = self.tip.state
        assert state is not None  # the tip is always retained
        return state

    def state_of(self, block: StoredBlock | str) -> State:
        """The state ``block`` produces, reconnecting it when it is not retained.

        The block tree stores every block, but only a window of states (audit
        D-01). An older block is reconnected from its nearest retained ancestor
        -- the genesis state at worst -- by replaying each block on the way
        through the same ``connect_block`` validation that admitted it. Every
        intermediate state is retained up to the next eviction, and the queried
        state is pinned so a request path that asks twice does not replay twice.

        A replay re-derives the state, so it is also a second check: every
        block's header commits to the root of the state it produces, and a
        mismatch raises :class:`sccp.errors.BlockValidationError` here rather
        than being served.
        """
        stored = self.blocks[block] if isinstance(block, str) else block
        if stored.state is not None:
            return stored.state
        pinned = self._pinned.get(stored.block_hash)
        if pinned is not None:
            return pinned
        path: list[StoredBlock] = []
        current = stored
        state: State | None = None
        while state is None:
            if current.state is not None:
                state = current.state
                break
            base = self._pinned.get(current.block_hash)
            if base is not None:
                state = base
                break
            if current.height == 0:
                raise ChainError("the genesis state is not retained")
            path.append(current)
            parent = self.blocks.get(current.parent_hash)
            if parent is None:
                raise ChainError(
                    f"cannot reconnect {stored.block_hash}: parent {current.parent_hash} is "
                    "not stored"
                )
            current = parent
        for pending in reversed(path):
            state = self._connect(pending, parent_state=state).state
            self.blocks[pending.block_hash] = replace(pending, state=state)
            self._retained.add(pending.block_hash)
        self._pin(stored.block_hash, state)
        self._prune_states()
        return state

    def _connect(
        self, stored: StoredBlock, *, parent_state: State, now: int | None = None
    ) -> ConnectedBlock:
        """Run ``connect_block`` for a stored block against ``parent_state``."""
        return connect_block(
            stored.block,
            params=self.params,
            parent_state=parent_state,
            parent_hash=stored.parent_hash,
            now=now,
            book=self.book,
            checkpoint=self._checkpoint_for(stored.block),
        )

    def _pin(self, block_hash_hex: str, state: State) -> None:
        """Keep a reconnected state for repeat reads, evicting the oldest."""
        self._pinned.pop(block_hash_hex, None)
        self._pinned[block_hash_hex] = state
        while len(self._pinned) > self.state_window:
            self._pinned.pop(next(iter(self._pinned)))

    def retained_states(self) -> int:
        """How many states are resident, for tests and ``sccp chain stats``."""
        return len(self._retained | set(self._pinned))

    def _prune_states(self) -> None:
        """Drop every state outside the tip window, the boundary set and the pins (D-01).

        Called after each connection. The window is read from the height index,
        which :meth:`_adopt` has already brought up to date, so this is
        O(window) and not a scan of the block tree.
        """
        keep = {self.genesis_hash}
        keep.update(self._main[-self.state_window :])
        keep.update(self._boundary_hashes())
        keep.update(self._pinned)
        for block_hash_hex in list(self._retained - keep):
            stored = self.blocks.get(block_hash_hex)
            if stored is not None:
                self.blocks[block_hash_hex] = replace(stored, state=None)
            self._retained.discard(block_hash_hex)

    def _boundary_hashes(self) -> set[str]:
        """The most recent epoch-boundary hashes on the adopted branch.

        A boundary is the *last* block of its epoch, which is the height
        :func:`sccp.chain.finality.checkpoint_height_for_tip` names and the state
        :meth:`state_of` is asked for when finality settles a checkpoint. Every
        one of them was computed when its block connected. Keeping the last
        :attr:`boundary_states` is what stops that read from replaying the branch
        from genesis -- see :data:`DEFAULT_BOUNDARY_STATES`.
        """
        if self.boundary_states <= 0:
            return set()
        epoch = self.params.epoch_length
        height = checkpoint_height_for_tip(self.height, self.params)
        hashes: set[str] = set()
        if height is None:
            return hashes
        for _ in range(self.boundary_states):
            if height < 0:
                break
            if height < len(self._main):
                hashes.add(self._main[height])
            height -= epoch
        return hashes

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
                state=self.state_of(stored),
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
                    state=self.state_of(stored),
                )
        return None

    def _crosses_finality(self, candidate: StoredBlock) -> bool:
        """Whether adopting ``candidate`` would replace the finalised checkpoint."""
        tip_state = self.state
        finalized_height = tip_state.finalized_height
        if finalized_height <= 0:
            return False
        finalized_hash = tip_state.finalized_hash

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

        connected: ConnectedBlock = self._connect(
            StoredBlock(
                block=block,
                block_hash=hash_hex,
                parent_hash=parent.block_hash,
                height=block.header.height,
                chain_work=parent.chain_work,
            ),
            parent_state=self.state_of(parent),
            now=now,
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
        self._retained.add(hash_hex)

        pending = self.orphans.pop(hash_hex, [])
        reorg = self._adopt_if_better(stored)
        for child in pending:
            child_reorg = self.add_block(child, now=now)
            if reorg is None and child_reorg is not None:
                reorg = child_reorg
        self._prune_states()
        return reorg

    def seed(self, stored: StoredBlock, *, ancestors: Iterable[StoredBlock] = ()) -> None:
        """Insert a stored block (and its ancestors) without reconnecting them.

        Used by :func:`sccp.chain.storage.restore_chain` to start a replay at a
        snapshot instead of at genesis (audit D-06). The caller supplies the
        snapshot's own block with its state -- the store parsed it -- and the
        blocks below it as metadata only, which is what makes the seed cheap.

        Nothing is trusted: the first block the caller connects afterwards
        commits to the root of the state it produces, so a seeded state that
        disagrees with the chain fails that block's ``state_root`` check.
        """
        for ancestor in ancestors:
            if ancestor.block_hash not in self.blocks:
                self.blocks[ancestor.block_hash] = ancestor
        if stored.state is None:
            raise ChainError("a seed needs the state its block produces")
        missing = self._gap_below(stored)
        if missing is not None:
            # A branch that does not reach genesis cannot be indexed by height,
            # and a snapshot is not a reason to pretend otherwise: refuse the
            # seed so the caller replays from the blocks it does have.
            raise ChainError(
                f"cannot seed from {stored.block_hash}: ancestor {missing} is not stored"
            )
        self.blocks[stored.block_hash] = stored
        self._retained.add(stored.block_hash)
        self._adopt(stored.block_hash)
        self._prune_states()

    def _gap_below(self, stored: StoredBlock) -> str | None:
        """The first ancestor of ``stored`` that is not stored, if any."""
        current = stored
        while current.height > 0:
            parent = self.blocks.get(current.parent_hash)
            if parent is None:
                return current.parent_hash
            current = parent
        return None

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
    "DEFAULT_BOUNDARY_STATES",
    "DEFAULT_STATE_WINDOW",
    "Chain",
    "Reorg",
    "StoredBlock",
    "new_chain_from_document",
]
