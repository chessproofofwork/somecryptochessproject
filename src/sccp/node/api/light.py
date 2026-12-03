"""``/v1`` routes a light client reads: headers plus merkle proofs.

A light client trusts one thing, the genesis hash, and verifies everything it is
served from there. These three routes are therefore shaped around what it *can*
check rather than around what a full node computes: a page of headers it will
verify itself, one ledger leaf with the path that commits it, and one
transaction's position in a body. None of them needs a ledger replica, and none
of them asks to be believed.
"""

from __future__ import annotations

from fastapi import FastAPI, Query, Request

from sccp.light.headers import HeaderPage
from sccp.light.proofs import BodyProofView, StateProofView
from sccp.node.abuse import client_identity
from sccp.node.service import NodeService


def register(app: FastAPI, service: NodeService) -> None:
    """Attach these routes to ``app``."""

    @app.get("/v1/headers", response_model=HeaderPage, tags=["light"])
    def headers(
        from_height: int = Query(default=0, ge=0),
        limit: int = Query(default=500, ge=1, le=1_000),
    ) -> HeaderPage:
        """Return a contiguous run of headers, lowest height first.

        This is a sync route, not a trust route: the client checks each header's
        hash, linkage, epoch, timestamp, difficulty and seal against the header
        before it, starting from the network's pinned genesis, so a node that
        serves anything else is caught at the first bad header and keeps nothing
        it was sent before that. ``tip_height`` says when to stop asking; a
        ``from_height`` past the tip is an empty page rather than a ``404``,
        because an empty page is the answer to "am I caught up?".

        This page is a lookup and a slice, so it is deliberately *not* behind the
        read guard: a client syncing a long chain must be able to page without
        spending a budget, and the work per request is bounded by ``limit``.
        """
        return service.headers(from_height=from_height, limit=limit)

    @app.get("/v1/state/proof/{key}", response_model=StateProofView, tags=["light"])
    def state_proof(key: str, http_request: Request) -> StateProofView:
        """Prove one ledger leaf -- or its absence -- against the tip's state root.

        ``key`` is a ledger key as the state tree spells it: an address, or a
        namespaced id such as ``pool:<hex>`` or ``token:<symbol>``. The response
        carries the value *and* the path, both at the tip's own root, so a client
        that verified that header can hash the path itself and compare. An
        absent key is a proof too, not a ``404``: an empty subtree, somebody
        else's leaf or a diverging branch is exactly what makes "not here"
        checkable.

        Walking the trie costs this node real CPU, so the route spends a token
        from the read guard before it starts.
        """
        service.read_guard.take(client_identity(http_request), now=service.clock())
        return service.state_proof(key)

    @app.get("/v1/body/proof/{txid}", response_model=BodyProofView, tags=["light"])
    def body_proof(txid: str, http_request: Request) -> BodyProofView:
        """Prove where a transaction or proof id sits in a block body.

        ``txid`` is a transaction id or a proof id -- both are body items, in the
        order ``[coinbase_txid, txids..., proof_ids...]``. The path is small (one
        digest per level) and is verified against the header's ``merkle_root``,
        so "is this payment in a block?" is answered without sending the block.
        An unknown id is a ``404``; a mempool-only transaction is not in a body
        yet.

        The route hashes one body per request and scans the chain backwards for
        the id, so it spends a token from the read guard before it starts.
        """
        service.read_guard.take(client_identity(http_request), now=service.clock())
        return service.body_proof(txid)
