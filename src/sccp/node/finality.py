"""The newest rostered epoch boundary on a branch, and the replays finding it costs.

``latest_finality_checkpoint`` is the one read in the node service that can
*replay* the chain rather than project it: a boundary below the resident state
window has no state in memory, so reading it means replaying from the nearest
snapshot. That is cheap once and ruinous once a second, so the walk and its
memoisation live together here instead of inside the god object.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sccp.chain.block import checkpoint_hash
from sccp.chain.chain import Chain
from sccp.chain.finality import FinalityCheckpoint, checkpoint_height_for_tip, eligible_weights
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

    Two caches keep that from happening, and both are caches of a *pure function
    of the branch*:

    * :attr:`_cached_tip` -- the answer for the tip it was computed at. Only a
      new block or a reorg can change it, and both change ``tip_hash``.
    * :attr:`_rosterless` -- boundaries already judged to have no roster, keyed
      by ``(height, block_hash)``. A later walk skips their replay and judges
      only what is new to it; the block hash makes a reorg a key that was never
      judged, so a replaced block is replayed rather than trusted.
    """

    chain: Chain
    params: NetworkParams
    _cached_tip: tuple[str, int] | None = field(default=None, repr=False, compare=False)
    _cached: FinalityCheckpoint | None = field(default=None, repr=False, compare=False)
    _rosterless: dict[tuple[int, str], bool] = field(
        default_factory=dict, repr=False, compare=False
    )

    def latest(self) -> FinalityCheckpoint | None:
        """The newest checkpoint this node still needs attestations for."""
        key = (self.chain.tip_hash, self.chain.state.finalized_height)
        if self._cached_tip == key:
            return self._cached
        checkpoint = self._walk()
        self._cached_tip = key
        self._cached = checkpoint
        return checkpoint

    def _walk(self) -> FinalityCheckpoint | None:
        """One walk back over the boundaries this node has not judged yet."""
        height = checkpoint_height_for_tip(self.chain.height, self.params)
        while height is not None and height > self.chain.state.finalized_height:
            stored = self.chain.block_at_height(height)
            if stored is not None:
                key = (height, stored.block_hash)
                if key not in self._rosterless:
                    state = self.chain.state_of(stored)
                    if eligible_weights(state, height):
                        return FinalityCheckpoint(
                            height=height,
                            block_hash=checkpoint_hash(stored.header),
                            state=state,
                        )
                    self._remember_rosterless(key)
            height -= self.params.epoch_length
            if height < 0:
                break
        return None

    def _remember_rosterless(self, key: tuple[int, str]) -> None:
        """Note that a boundary has no eligible roster, keeping the note small.

        It is only a cache: dropping it costs one replay and no correctness.
        """
        if len(self._rosterless) >= ROSTERLESS_LIMIT:
            self._rosterless.clear()
        self._rosterless[key] = True


__all__ = ["ROSTERLESS_LIMIT", "CheckpointWalker"]
