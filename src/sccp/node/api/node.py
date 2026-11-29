"""``/v1`` routes about this node: identity, policy, mempool, peers, gossip."""

from __future__ import annotations

from fastapi import FastAPI

from sccp.node.models import (
    GossipResult,
    MempoolView,
    NodePolicy,
    NodeStatus,
    PeerView,
)
from sccp.node.p2p import GossipEnvelope
from sccp.node.service import NodeService


def register(app: FastAPI, service: NodeService) -> None:
    """Attach these routes to ``app``."""

    @app.get("/v1/status", response_model=NodeStatus, tags=["node"])
    def status() -> NodeStatus:
        """Return the node's network, height, tip hash and sync state.

        This is the cheapest route for a client or a load balancer to check that
        the node is on the expected network and is following the head of the
        chain. It never reads beyond the service's in-memory tip.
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
    def gossip(envelope: GossipEnvelope) -> GossipResult:
        """Accept one signed gossip envelope from a peer.

        The node verifies the envelope's signature and content id, deduplicates
        it and fans it out to a subset of peers. A malformed envelope is a
        ``400``; the response reports whether it was new or already seen.
        """
        return service.handle_gossip(envelope)

    @app.get("/v1/peers", response_model=list[PeerView], tags=["node"])
    def peers() -> tuple[PeerView, ...]:
        """List known gossip peers with their health and ban state.

        A banned peer stays listed with its failure count and ban expiry so an
        operator can see why the node stopped dialing it.
        """
        return service.peers_view()
