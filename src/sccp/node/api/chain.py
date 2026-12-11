"""``/v1`` routes that read the chain: blocks, epochs, difficulty, transactions."""

from __future__ import annotations

from fastapi import FastAPI, Query, Request

from sccp.errors import (
    NotFoundError,
    OrphanBlockError,
)
from sccp.node.abuse import client_identity
from sccp.node.models import (
    BlockBodyList,
    BlockList,
    BlockView,
    DifficultyView,
    DrandRound,
    EpochView,
    FinalityAttestationAccepted,
    FinalityView,
    TransactionRecord,
)
from sccp.node.service import NodeService
from sccp.protocol.models import Beacon, Block, FinalityAttestation


def register(app: FastAPI, service: NodeService) -> None:
    """Attach these routes to ``app``."""

    @app.get("/v1/blocks", response_model=BlockList, tags=["chain"])
    def blocks(
        limit: int = Query(default=25, ge=1, le=200),
        before_height: int | None = Query(default=None, ge=0),
    ) -> BlockList:
        """List adopted blocks newest first, with a height cursor for paging.

        ``before_height`` returns only blocks strictly older than it, which is
        how the explorer walks the chain without loading it all. The response
        also reports the current tip height so a caller knows when it is done.
        """
        return service.blocks(limit=limit, before_height=before_height)

    @app.get("/v1/blocks/bodies", response_model=BlockBodyList, tags=["chain"])
    def block_bodies(
        limit: int = Query(default=25, ge=1, le=200),
        before_height: int | None = Query(default=None, ge=0),
    ) -> BlockBodyList:
        """Whole blocks newest first, for pull-sync.

        Registered before ``/v1/blocks/{reference}`` so the literal path wins.
        A syncing peer fetches this instead of one block per request; see
        ``node/p2p.py: fetch_blocks``.
        """
        return service.block_bodies(limit=limit, before_height=before_height)

    @app.get("/v1/blocks/{reference}", response_model=BlockView, tags=["chain"])
    def block(reference: str) -> BlockView:
        """Return one block by height or by 32-byte lowercase hex hash.

        A numeric path segment is a height; anything else is treated as a hash.
        Unknown references are a ``404``. ``main_chain`` says whether the block
        is on the adopted branch, so an orphan or stale block is still readable.
        """
        return service.block(reference)

    @app.post("/v1/blocks", response_model=BlockView, tags=["chain"])
    def submit_block(block: Block, http_request: Request) -> BlockView:
        """Validate and admit a signed block, returning the stored view.

        The node rebuilds the block from its transactions, checks the parent,
        proofs and state transition, then commits it. A block whose parent is not
        known yet is accepted into the orphan pool and answered with ``202``
        rather than treated as invalid.
        """
        service.guard.take(client_identity(http_request), now=service.clock())
        ingested = service.ingest_block(block)
        if not ingested.accepted:
            raise OrphanBlockError("block is an orphan; parent unknown")
        return service.block(ingested.hash)

    @app.get("/v1/epochs/{epoch}", response_model=EpochView, tags=["chain"])
    def epoch(epoch: int) -> EpochView:
        """Return one epoch's availability commitments, reveals and roster.

        ``matchable`` says whether the epoch has a complete roster the relay can
        pair from. An epoch the chain has not opened is a ``404``.
        """
        return service.epoch(epoch)

    @app.get("/v1/epochs/{epoch}/beacon", response_model=Beacon, tags=["chain"])
    def epoch_beacon(epoch: int) -> Beacon:
        """Return the signed random beacon that seeds one epoch's pairings.

        The beacon is the chain's committed randomness for the epoch, not a
        freshly generated value; an epoch without a beacon is a ``404``.
        """
        return service.beacon(epoch)

    @app.get("/v1/drand/{round_number}", response_model=DrandRound, tags=["chain"])
    def drand(round_number: int) -> DrandRound:
        """Return one quicknet round, signature already verified against the pin.

        A miner needs this to build the block that opens an epoch: the beacon is
        ``SHA256(digest || signature)``, so the round is a consensus input, not a
        convenience. Answering from a verified cache is what lets a miner with no
        egress still attest correctly, and a node with no feed answers ``404``
        rather than pretending the round exists.
        """
        if round_number < 1:
            raise NotFoundError(f"{round_number} is not a drand round number")
        return service.drand_round(round_number)

    @app.get("/v1/difficulty", response_model=DifficultyView, tags=["chain"])
    def difficulty() -> DifficultyView:
        """Return the current difficulty target and the retarget history.

        The history is what the consensus retarget reads, so a miner can check
        that its local target matches the node's before submitting a block.
        """
        return service.difficulty()

    @app.get("/v1/finality", response_model=FinalityView, tags=["chain"])
    def finality() -> FinalityView:
        """Return the finalised checkpoint and the attestation set being collected.

        ``finalized_height`` is advanced only by a block whose header carries
        2/3 of the eligible finality weight. ``checkpoint`` is the newest boundary
        still short of that quorum; its ``attestations`` are signatures this node
        has verified and will put in the next block it builds. It is the last
        boundary the node's background walk settled on, so answering does not
        replay the chain -- it can be a block behind the tip, which the lag in
        this same view reports, and it is absent until that walk finishes.
        """
        return service.finality_view()

    @app.post(
        "/v1/finality/attestations",
        response_model=FinalityAttestationAccepted,
        tags=["chain"],
    )
    def submit_finality_attestation(
        attestation: FinalityAttestation, http_request: Request
    ) -> FinalityAttestationAccepted:
        """Collect one roster seat's checkpoint signature.

        The signature is verified against the checkpoint's own eligible roster,
        not against the current one. A duplicate is idempotent; a different
        signature by the same seat for the same height is refused, because that
        contradiction is what ``slash_equivocation`` exists to punish.
        """
        service.guard.take(client_identity(http_request), now=service.clock())
        return service.submit_finality_attestation(attestation)

    @app.get("/v1/transactions/{txid}", response_model=TransactionRecord, tags=["chain"])
    def transaction(txid: str) -> TransactionRecord:
        """Return one transaction by its 32-byte hex id.

        The record says where the transaction is -- ``in_mempool``, or the
        ``height`` and ``block_hash`` of the block that carries it -- and
        includes its decoded ``body``, so a wallet can reconcile its history
        against the chain without a second request. A transaction the pool still
        holds is answered from the pool; unknown ids are a ``404``.
        """
        return service.transaction(txid)
