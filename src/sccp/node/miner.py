"""The node's optional settlement miner.

A full node does not need a key: it validates blocks and proofs for everyone.
For a small testnet it is still useful for the node to be able to assemble a
block around a proof a miner already announced, so a two-miner deployment can
keep making progress even when neither miner chooses to publish a block itself.

This miner deliberately does **not** search for games, own a bond, or invent
proofs. It only picks a proof already in the mempool, checks it is eligible at
the next height using the same :class:`~sccp.miner.block_builder.BlockBuilder`
the miner uses, and submits the resulting block to its own node.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass

from sccp.chain.block import bootstrap_end_height, expected_drand_round
from sccp.chain.state import first_matchable_epoch
from sccp.config import NetworkParams
from sccp.errors import ChainError, DrandUnavailableError, SccpError
from sccp.miner.block_builder import BlockBuilder, DrandAttestation
from sccp.node.drand import DrandFeed
from sccp.node.service import NodeService, unix_now
from sccp.protocol.models import Block

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class NodeMiner:
    """Mines one block at a time around proofs the node already holds."""

    service: NodeService
    address: str
    clock: Callable[[], int] = unix_now
    mine_bootstrap: bool = True
    """Whether to extend the empty bootstrap window on its own.

    A deployment that feeds a pre-built bootstrap chain to the node sets this
    to ``False`` so the background miner cannot race the bootstrap blocks.
    """
    min_interval_seconds: int = 0
    """Minimum wall-clock spacing between the blocks this miner builds.

    A block's timestamp is the wall clock and the difficulty retarget reads
    those timestamps: a miner that builds a block on every poll makes the chain
    look far faster than ``params.target_block_seconds``, and the schedule
    answers by raising ``wins_required``. On a small roster that is fatal -- one
    block then needs several wins by the same miner at the same height, more
    than an epoch can supply -- so a deployment paces its miner at the target
    spacing instead. ``0`` mines as fast as the pool allows (the default; the
    retarget stays neutral because blocks are then limited by the chess).
    """
    drand: DrandFeed | None = None
    """The verified round cache the boundary block draws its attestation from.

    The node usually passes the same object its ``/v1/drand`` route serves, so a
    round fetched for a peer is a round this miner already holds.
    """
    last_error: str | None = None
    """Why the last attempt built nothing, kept for operator logs."""

    @property
    def params(self) -> NetworkParams:
        return self.service.params

    def _drand(self, height: int) -> DrandAttestation | None:
        """The attestation the block at ``height`` must carry, if it needs one.

        Only a drand network's epoch-opening block carries one, and only once
        the epoch has a beacon at all. Fetching here rather than inside the
        builder keeps the builder free of I/O: it mixes in a round it is given
        and never decides which round that is.
        """
        params = self.params
        if not params.drand_required or height % params.epoch_length != 0:
            return None
        epoch = height // params.epoch_length
        if epoch < first_matchable_epoch(params):
            return None
        expected = expected_drand_round(params, self.service.chain.state)
        if expected is None:
            return None
        feed = self.drand
        if feed is None:
            raise DrandUnavailableError(
                f"epoch {epoch} opens with a drand beacon and this node has no feed: "
                "pass --drand-url, or --drand-url '' to accept that boundaries stall"
            )
        round_number, signature = feed.attestation(expected)
        return DrandAttestation(round=round_number, signature=signature)

    def _paced(self) -> bool:
        """Whether the tip is old enough for another block at this pace."""
        if self.min_interval_seconds <= 0:
            return True
        timestamps = self.service.chain.state.timestamps
        if not timestamps:
            return True
        return self.clock() - timestamps[-1] >= self.min_interval_seconds

    def _timestamp(self) -> int:
        tip_time = self.service.chain.state.timestamps[-1]
        return max(self.clock(), tip_time + 1)

    def _candidates(self, height: int) -> tuple[str, ...]:
        """The addresses to try as the block's miner, in order.

        Past the bootstrap window a block may only carry proofs won by its own
        miner (``check_proof``), so every announced winner is tried -- but the
        winners with the most settleable weighed proofs first. :meth:`mine_once`
        stops at the first block the node adopts, and a winner whose only
        pending proofs are custom tokens' can build nothing but a *heartbeat*,
        which is always buildable while the pool holds a transaction. Sort by
        address alone and that seat pre-empts every block the pool's weighed
        proofs could have filled: on the 2026-12-28 testnet one standard seat
        settled its own wins and a Chess960 seat, whose address sorted between
        the two standard ones, spent every other poll on heartbeats while the
        other seat's wins climbed past thirty proofs, the oldest of them due to
        expire at height 177.

        Ordering by the count rather than by "can fill the quota" keeps this
        free of ``wins_required``: a winner with all ``k`` proofs is strictly
        ahead of one with fewer, ties (heartbeats, custom tokens' wins) keep
        their address order, and the node's own address comes last so a
        heartbeat still advances the chain when no weighed proof is pending.
        """
        if height > bootstrap_end_height(self.params):
            pool = self.service.mempool
            winners = tuple(dict.fromkeys(sorted(proof.winner for proof in pool.proofs.values())))
            # No winner can settle more proofs than the pool holds, and the
            # sort is stable, so equal counts keep the address order above.
            room = len(pool.proofs)
            ordered = tuple(
                sorted(
                    winners,
                    key=lambda winner: -len(pool.select_proofs(winner, room, height=height)),
                )
            )
            return (*ordered, self.address)
        if not self.mine_bootstrap:
            return ()
        return (self.address,)

    def mine_once(self) -> Block | None:
        """Build, ingest and return one block, or ``None`` if none is possible.

        Only the ingest runs under ``write_lock``; the build does not. Building
        one block is not cheap and not bounded: the finality set for a boundary
        below the resident state window replays the chain from the nearest
        snapshot (tens of seconds on a chain whose snapshots are sparse, and a
        full replay from genesis when ``snapshot_interval`` is longer than the
        chain), and a boundary block fetches a drand round over the network.
        Holding the write lock across that stalled every write route -- and any
        reader that needs the lock -- for as long as it took, once per poll,
        which on a small host is indistinguishable from a hung node. The ingest
        still validates the block it is given against the tip it is given it at,
        so a block built against a stale height is rejected there, not accepted.
        """
        if not self._paced():
            return None
        height = self.service.height + 1
        try:
            drand = self._drand(height)
        except DrandUnavailableError as exc:
            # The boundary block cannot be built without its round, and
            # building one anyway would be a beacon nothing attested to
            # (PROTOCOL.md 6). The next poll retries the fetch.
            self._note(str(exc))
            return None
        candidates = self._candidates(height)
        if not candidates:
            self._note(self._why_no_candidate(height))
            return None
        raised = False
        for winner in candidates:
            try:
                block = BlockBuilder(
                    params=self.params,
                    chain=self.service.chain,
                    mempool=self.service.mempool,
                    miner_address=winner,
                    finality=self.service.finality_set_for_next_block(height),
                ).build(timestamp=self._timestamp(), drand=drand)
                if block is None:
                    continue
                ingested = self.service.ingest_block(block)
            except (ChainError, SccpError, ValueError) as exc:
                # A candidate this node cannot build OR cannot ingest must not
                # end the poll: the next candidate may be a heartbeat block that
                # carries one transaction and keeps the chain moving. Before this
                # guard an oversized proof block raised out of ``mine_once`` and
                # was swallowed by ``run``, so the same failing candidate was
                # retried forever (testnet stalled at height 573 on 2026-12-18).
                self._note(str(exc))
                raised = True
                continue
            if ingested.accepted:
                self.last_error = None
                return block
            self._note(
                f"block {ingested.height}: the node did not adopt the block built "
                f"for {winner} ({ingested.hash})"
            )
            raised = True
        if not raised:
            # Every candidate declined without an error, which means the pool had
            # nothing to put in a block. A raised failure is already the better
            # answer, so it is not overwritten here.
            self._note(self._why_no_block(height))
        return None

    def _why_no_candidate(self, height: int) -> str:
        """Why no address may build ``height`` -- only the bootstrap rule can.

        :meth:`_candidates` names the node's own address inside the bootstrap
        window unless the deployment opted out of extending it, so this is the
        pre-built-chain case: the bootstrap blocks are fed in by a script and the
        background miner has to wait for them rather than race them.
        """
        return (
            f"block {height}: it is inside the bootstrap window and this node does not "
            "extend it (--no-mine-bootstrap), so it waits for the bootstrap chain"
        )

    def _why_no_block(self, height: int) -> str:
        """Why every candidate declined to build ``height``.

        :meth:`BlockBuilder.build` returns ``None`` in one situation only: past
        the bootstrap window, no proof this node may settle is pending *and* the
        pool holds no transaction for a heartbeat block. That is the shape a
        frozen chain has -- on 2026-12-04 the testnet sat at its last block with
        an empty pool, nothing in the log, and no way to tell a deliberate pause
        from a stall -- so the reason is what the operator is handed.
        """
        return (
            f"block {height}: no proof this node may settle is pending and a heartbeat "
            "block carries exactly one pending transaction, so there is nothing to "
            "build; the chain advances when a transaction arrives"
        )

    def _note(self, reason: str) -> None:
        """Record why nothing was built, logging the reason when it changes.

        The miner polls once a second, so a reason that keeps repeating (an
        expired roster, a beacon that is not published yet) would fill the log;
        an operator still has to see the first one and every change, because
        that line is the answer to "why is the chain not advancing".
        """
        if reason != self.last_error:
            logger.warning("miner: %s", reason)
        self.last_error = reason

    def run(
        self,
        stop: threading.Event,
        *,
        poll_seconds: float = 1.0,
        on_block: Callable[[Block], None] | None = None,
    ) -> None:
        """Mine until ``stop`` is set, sleeping between attempts."""
        while not stop.wait(poll_seconds):
            try:
                block = self.mine_once()
                if block is not None and on_block is not None:
                    on_block(block)
            except Exception as exc:  # pragma: no cover - a background thread must survive
                # A transient validation failure (for example a peer tip change)
                # must not kill the loop; the next poll starts from the new tip.
                # Record it too: a silently swallowed failure is a stalled chain
                # with no line in the log to explain it.
                self._note(str(exc) or type(exc).__name__)
                continue


def proof_summary(block: Block) -> str:
    """A short log line for a settled block."""
    ids = ", ".join(proof.proof_id for proof in block.proofs)
    return f"height {block.header.height}: {len(block.proofs)} proof(s) {ids}"


__all__ = ["NodeMiner", "proof_summary"]
