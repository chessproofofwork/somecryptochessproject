"""The newest rostered epoch boundary on a branch, and the replays finding it costs.

``latest_finality_checkpoint`` is the one read in the node service that can
*replay* the chain rather than project it: a boundary below the resident state
window has no state in memory, so reading it means replaying from the nearest
snapshot. That is cheap once and ruinous once a second, so the walk and its
memoisation live together here instead of inside the god object.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

from sccp.chain.block import checkpoint_hash
from sccp.chain.chain import Chain, StoredBlock
from sccp.chain.finality import FinalityCheckpoint, checkpoint_height_for_tip, eligible_weights
from sccp.chain.state import State, epoch_of
from sccp.config import NetworkParams

ROSTERLESS_LIMIT = 4096
"""How many epoch boundaries may be remembered as having no eligible roster.

One row per epoch is nothing next to the chain it describes, but the note exists
to save replays, not to be a second index of the ledger, so it is capped: at the
limit it is dropped and filled again from the boundaries the node actually walks.
"""


@dataclass(slots=True)
class CheckpointWalker:
    """Walks epoch boundaries back from the tip to the newest one with a roster.

    The checkpoint a node needs attestations for is the newest boundary above its
    state's finalised height that a finality roster can actually attest. A boundary
    with no roster cannot reach a quorum, so the walk goes back one epoch at a
    time until it finds one -- and, on a young chain, all the way to genesis.

    Each step reads that boundary's state, and the replay is what makes the walk
    expensive: on testnet (a boundary every 5 blocks, a snapshot every 200) a
    boundary below the state window costs tens of milliseconds, 46 of them at
    height 233 is 5.4 seconds of CPU, and neither number stops growing with the
    chain. The miner asks once a poll and ``GET /v1/finality`` asks once a
    request, so the node spent more CPU than a core had with no traffic at all:
    the event loop starved, the health check timed out, and the supervisor
    restarted a node whose only work was walking the same boundaries again.

    Three caches keep that from happening, and all are caches of a *pure function
    of the branch*:

    * :attr:`_cached_tip` -- the answer for the tip it was computed at. Only a
      new block or a reorg can change it, and both change ``tip_hash``.
    * :attr:`_rosterless` -- boundaries already judged to have no roster, keyed
      by ``(height, block_hash)``. A later walk skips their replay and judges
      only what is new to it; the block hash makes a reorg a key that was never
      judged, so a replaced block is replayed rather than trusted.
    * :attr:`_settled` -- the boundary the walk last settled on, with the
      checkpoint it produced. A tip that moves inside an epoch does not move the
      boundary, so the replay behind the answer is not made again -- see
      :meth:`_settle`.

    Between them the caches answer a walk the node has already made, but none of
    them answers the *first* one: a restart empties them, and that walk still has
    to decide every boundary above the finalized height. It decides them from the
    epoch record instead of from a replay -- see :meth:`_can_have_roster` -- so
    even a cold walk over a stretch of rosterless boundaries costs a dict lookup
    per epoch rather than a replay per epoch. The stretch is the common case, not
    the corner: availability is committed two epochs ahead, so a bootstrap
    window, a fleet that stopped revealing and a chain stalled at a boundary all
    leave the recent boundaries rosterless, and the deeper the walk goes the
    longer each replay takes. A cold walk that eats the health check's budget is
    a restart that empties the caches again.

    And no cache helps a *burst*: every cache here is written after a walk, not
    before it, so callers that arrive together all miss and all walk. That is
    what :attr:`_lock` is for -- not the correctness of the answer, which is a
    function of the branch, but the cost of it arriving at forty threads at once.

    The lock bounds the burst but does not shorten the walk, and the walk got
    longer than the traffic can afford: on the 2026-12-11 testnet a boundary
    below the resident window replayed from genesis, because
    ``DEFAULT_STATE_WINDOW`` keeps four states and the boundary was a hundred
    blocks back. A walk is therefore a *read of the last answer* plus a
    background walk -- :meth:`current` and :meth:`refresh` -- and never a walk on
    a caller's thread. A request that arrives with the caches cold is answered
    with what the last walk produced (possibly a block or two behind, which
    ``finality_lag`` in the same view reports) instead of holding the connection
    until a replay finishes, and the miner's poll is answered the same way so a
    cold walk cannot stop block production either.
    """

    chain: Chain
    params: NetworkParams
    _cached_tip: tuple[str, int] | None = field(default=None, repr=False, compare=False)
    _cached: FinalityCheckpoint | None = field(default=None, repr=False, compare=False)
    _rosterless: dict[tuple[int, str], bool] = field(
        default_factory=dict, repr=False, compare=False
    )
    _settled: tuple[int, str, FinalityCheckpoint] | None = field(
        default=None, repr=False, compare=False
    )
    # One walk at a time. The caches above make a repeated walk free, but they
    # are only written *after* it finishes, so a burst of callers that arrives
    # with the caches cold all walk: they read ``_cached_tip`` as a miss and
    # proceed in parallel. ``GET /v1/finality`` is reachable from the request
    # pool, and the relay, the witnesses and the explorer poll it, so the burst
    # is the normal case after a restart -- which is exactly when the pool is
    # busiest. Under the lock the first caller walks and the rest return the
    # answer; the alternative is one replay per thread, each one re-verifying
    # drand pairings and replaying PGNs, which saturates the host and starves the
    # health check that shares the pool.
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)
    # One background walk at a time, and the mutex that guards the flag. A read
    # that finds the cache stale does not walk: it asks, and asks again next time
    # if this one is still going.
    _refreshing: bool = field(default=False, repr=False, compare=False)
    _refresh_guard: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False
    )

    def current(self) -> FinalityCheckpoint | None:
        """The last checkpoint a walk produced, without walking.

        ``None`` before the first walk finishes, and otherwise the answer to the
        tip that walk saw -- which can be a block or two behind the tip now. The
        view reports the distance as ``finality_lag``, and the checkpoint itself
        is still a real boundary of this branch, so the attestations collected
        for it stay valid: what a slightly old answer costs is a block of
        finality latency, and what walking for a newer one costs is the
        connection that asked for it.
        """
        return self._cached

    def answer(self) -> FinalityCheckpoint | None:
        """The last checkpoint computed, with a walk started in the background if stale.

        The read path and the miner poll both use this, and neither walks: the
        answer is whatever the last complete walk produced, and a stale answer is
        what starts the walk that replaces it. A walk below the resident boundary
        set replays the branch, so waiting for one is a connection the client
        abandons -- and, in the miner, a block nobody produces. The answer may be
        a block or two behind the tip; ``finality_lag`` in the same view says so.
        """
        self.refresh()
        return self.current()

    def refresh(self) -> bool:
        """Start a background walk if the cached answer is behind the tip.

        Returns whether this call started one. Single-flight: a burst of
        requests that all find the cache stale starts one walk between them, and
        the walkers are serialised on :attr:`_lock` besides, so the second
        caller of this method is never a second replay.
        """
        key = (self.chain.tip_hash, self.chain.state.finalized_height)
        if self._cached_tip == key:
            return False
        with self._refresh_guard:
            if self._refreshing:
                return False
            self._refreshing = True
        threading.Thread(target=self._refresh, name="sccp-finality-walk", daemon=True).start()
        return True

    def _refresh(self) -> None:
        """Walk once, for the callers that asked and did not wait."""
        try:
            self.latest()
        finally:
            with self._refresh_guard:
                self._refreshing = False

    def latest(self, *, wait: bool = True) -> FinalityCheckpoint | None:
        """The newest checkpoint this node still needs attestations for.

        Serialised, and the key is read on both sides of the lock: a caller that
        waited on another's walk returns that walk's answer instead of making a
        second one. The answer itself is unchanged -- the walk is a pure function
        of the branch, and every waiter is asking about the same branch.

        ``wait=False`` is for the miner, which can decline to wait: a cold walk
        is minutes on a chain this size, and a miner poll that blocks behind
        one stops producing blocks for that long, which is how the chain stalls
        while the node looks healthy. It gets the checkpoint of the branch it
        already walked, or ``None`` before the first walk finishes; either is a
        real boundary of this branch, and the builder re-verifies the attestation
        set it is given, so a poll that skips is a poll, not a wrong block.
        """
        key = (self.chain.tip_hash, self.chain.state.finalized_height)
        if self._cached_tip == key:
            return self._cached
        if not self._lock.acquire(blocking=wait):
            return self._cached
        try:
            if self._cached_tip == key:
                return self._cached
            checkpoint = self._walk()
            self._cached_tip = key
            self._cached = checkpoint
            return checkpoint
        finally:
            self._lock.release()

    def _walk(self) -> FinalityCheckpoint | None:
        """One walk back over the boundaries this node has not judged yet."""
        state = self.chain.state
        height = checkpoint_height_for_tip(self.chain.height, self.params)
        while height is not None and height > state.finalized_height:
            stored = self.chain.block_at_height(height)
            if stored is not None:
                key = (height, stored.block_hash)
                if key not in self._rosterless:
                    if not self._can_have_roster(state, height):
                        # Proven rosterless by the epoch record alone: the
                        # replay would re-derive the same empty answer.
                        self._remember_rosterless(key)
                    else:
                        checkpoint = self._settle(stored, height)
                        if checkpoint is not None:
                            return checkpoint
                        self._remember_rosterless(key)
            height -= self.params.epoch_length
            if height < 0:
                break
        return None

    def _settle(self, stored: StoredBlock, height: int) -> FinalityCheckpoint | None:
        """The checkpoint at ``stored``, or ``None`` if its roster cannot attest.

        Settling is a replay, because the checkpoint carries the state the
        boundary produced and that state is what weighs the roster. The answer
        changes only when the *boundary* does, and a tip that moves inside an
        epoch leaves the boundary where it was, so the last one is kept: across a
        stretch of rosterless boundaries the walk settles on the same old
        checkpoint every block, and replaying it once per block is a cost that
        grows with the chain exactly like the walk it replaced. A reorg replaces
        the block, and with it the key, so a checkpoint from the branch this node
        used to be on is never served.
        """
        settled = self._settled
        if settled is not None and settled[0] == height and settled[1] == stored.block_hash:
            return settled[2]
        boundary = self.chain.state_of(stored)
        if not eligible_weights(boundary, height):
            return None
        checkpoint = FinalityCheckpoint(
            height=height,
            block_hash=checkpoint_hash(stored.header),
            state=boundary,
        )
        self._settled = (height, stored.block_hash, checkpoint)
        return checkpoint

    def _can_have_roster(self, state: State, height: int) -> bool:
        """Whether the boundary at ``height`` could have a roster, without replaying it.

        :func:`sccp.chain.finality.eligible_weights` starts from the epoch
        record's roster and returns nothing unless that record is *matchable*,
        so a boundary whose epoch record is missing or unmatched is rosterless in
        **every** state that contains it -- including the one a replay would
        build. Both fields are written once, when the epoch opens, and never
        rewritten (``ended_at_height`` is the record's only mutable field), so
        the tip's copy of the record answers for the boundary and saves the
        replay that would have proved it.

        A walk back over a stretch of unmatched epochs -- the bootstrap window
        above all, but also any epoch the fleet left without availability -- then
        costs one dict lookup per epoch instead of one replay per epoch, which is
        what keeps the *first* walk after a restart affordable.

        It is a necessary condition, not the decision: an epoch whose record is
        matchable may still have no eligible seat once its own state is read
        (every seat banned since, or the roster emptied by a reorg), so the
        boundary is replayed and :func:`~sccp.chain.finality.eligible_weights`
        still settles it there.
        """
        record = state.epochs.get(epoch_of(height, self.params))
        return record is not None and record.matchable

    def _remember_rosterless(self, key: tuple[int, str]) -> None:
        """Note that a boundary has no eligible roster, keeping the note small.

        It is only a cache: dropping it costs one replay and no correctness.
        """
        if len(self._rosterless) >= ROSTERLESS_LIMIT:
            self._rosterless.clear()
        self._rosterless[key] = True


__all__ = ["ROSTERLESS_LIMIT", "CheckpointWalker"]
