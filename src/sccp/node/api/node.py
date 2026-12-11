"""``/v1`` routes about this node: identity, policy, mempool, peers, gossip."""

from __future__ import annotations

import anyio
from fastapi import FastAPI, Request

from sccp.node.abuse import client_identity
from sccp.node.models import (
    GossipResult,
    MempoolView,
    NodePolicy,
    NodeStatus,
    PeerView,
)
from sccp.node.p2p import GossipEnvelope
from sccp.node.service import NodeService


def register(app: FastAPI, service: NodeService, gossip_limiter: anyio.CapacityLimiter) -> None:
    """Attach these routes to ``app``."""

    @app.get("/v1/status", response_model=NodeStatus, tags=["node"])
    async def status() -> NodeStatus:
        """Return the node's network, height, tip hash and sync state.

        This is the cheapest route for a client or a load balancer to check that
        the node is on the expected network and is following the head of the
        chain. It never reads beyond the service's in-memory tip.

        It is ``async`` on purpose: every other read route is a plain ``def`` and
        so runs on the anyio worker pool, where the expensive ones sit for
        seconds -- a finality walk reconnecting blocks re-verifies drand pairings
        and replays PGNs. A health check queued behind them reports a busy node
        as a wedged one, and a supervisor that restarts it empties the caches
        that made it busy. This body waits on nothing, so it does not need a
        worker thread and cannot be queued behind one.
        """
        return service.status()

    @app.get("/v1/params", tags=["node"])
    def params() -> dict[str, object]:
        """Return the network parameters this node enforces.

        The document is exactly the validated :class:`~sccp.config.NetworkParams`
        for the node's network, so a client can derive fees, bond sizes and
        consensus constants without hard-coding them.
        """
        return service.params.model_dump(mode="json")

    @app.get("/v1/mempool", response_model=MempoolView, tags=["node"])
    def mempool() -> MempoolView:
        """Return the ids of transactions and proofs waiting for the next block.

        The view is ids only -- no bodies, no fee or size figures -- so polling it
        costs the node nothing but a list of digests; `GET /v1/policy` carries the
        pool's bounds and `GET /v1/transactions/{txid}` a confirmed body. It is a
        snapshot of this node's mempool, not a network-wide guarantee.
        """
        return service.mempool_view()

    @app.get("/v1/policy", response_model=NodePolicy, tags=["node"])
    def policy() -> NodePolicy:
        """Return this node's admission policy -- not the network's parameters.

        The mempool byte caps, the per-sender bound, the fee floor and the write
        rate are set by this operator. Two nodes on the same network enforce the
        same consensus rules and may still answer differently here, so a wallet
        reads this route to size a transaction or a proof instead of learning the
        limits from a rejection.
        """
        return service.policy_view()

    @app.post("/v1/gossip", response_model=GossipResult, tags=["node"])
    async def gossip(envelope: GossipEnvelope, http_request: Request) -> GossipResult:
        """Accept one gossip envelope from a peer, from any sender.

        The envelope's network id is always checked, and its signature is
        checked whenever this node knows the sender's public key; for an
        unknown sender the object inside is applied on the strength of its own
        signature and the ledger's or the book's revalidation. The object id is
        derived from the object itself, so a copy that fails its own checks
        cannot stand in for the genuine article. A malformed envelope, or one
        whose object is refused, is a ``400``; the response reports whether the
        object was new (and is now applied) or already seen.

        This route does the same work as the other write routes, so it spends
        one token from the node's write guard and runs behind its own small
        limiter. That limiter is separate from the proof one on purpose: a
        flood of replayed envelopes can then starve neither the proof route nor
        the reads that share the threadpool.
        """
        service.guard.take(client_identity(http_request), now=service.clock())
        return await anyio.to_thread.run_sync(
            service.handle_gossip, envelope, limiter=gossip_limiter
        )

    @app.get("/v1/peers", response_model=list[PeerView], tags=["node"])
    def peers() -> tuple[PeerView, ...]:
        """List known gossip peers with their health and ban state.

        A banned peer stays listed with its failure count and ban expiry so an
        operator can see why the node stopped dialing it.
        """
        return service.peers_view()
