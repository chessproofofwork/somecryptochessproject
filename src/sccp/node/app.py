"""The node HTTP API (PROTOCOL.md section 14).

The app is a thin, fully typed wrapper around :class:`sccp.node.service.NodeService`:
every route parses a request, calls one service method and returns a frozen
pydantic model. Errors are translated once, in handlers, so a route never
turns a ledger error into a 500 by accident.

Startup is deliberately loud: :func:`create_app` re-checks the network id and
the pinned genesis hash before accepting traffic, and the lifespan closes the
storage and peer clients on shutdown.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Final

import anyio
from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from sccp.bridge.orders import Cancel, Order, Take
from sccp.errors import (
    FaucetDisabledError,
    NotFoundError,
    OrphanBlockError,
    RateLimitError,
    SccpError,
)
from sccp.node.abuse import MAX_REQUEST_BYTES, client_identity
from sccp.node.models import (
    AccountView,
    BlockList,
    BlockView,
    BridgeView,
    DifficultyView,
    EpochView,
    FaucetRequest,
    FaucetView,
    GameList,
    GamePgn,
    GameView,
    GossipResult,
    HtlcList,
    HtlcView,
    MatchInfo,
    MempoolView,
    MinerRatingDetail,
    NodePolicy,
    NodeStatus,
    OrderAccepted,
    OrderCancelled,
    OrderDetail,
    OrderList,
    PeerView,
    PoolList,
    PoolView,
    ProofAccepted,
    RatingsView,
    TakeAccepted,
    TokenList,
    TokenOverview,
    TokenView,
    TransactionRecord,
    TxAccepted,
)
from sccp.node.p2p import GossipEnvelope
from sccp.node.service import NodeService
from sccp.protocol.models import Beacon, Block, Transaction, Transcript, WinProof
from sccp.version import __version__

WEB_DIST_ENV = "SCCP_WEB_DIST"
"""Environment variable pointing at a built explorer (a directory with ``index.html``)."""

ROUTE_BODY_LIMITS: Final[Mapping[str, int]] = {
    "/v1/tx": 32 * 1024,
    "/v1/faucet": 4 * 1024,
    "/v1/orders": 32 * 1024,
    "/v1/proofs": 384 * 1024,
    "/v1/blocks": MAX_REQUEST_BYTES,
    "/v1/gossip": MAX_REQUEST_BYTES,
}
"""Largest body each write route accepts.

Every cap is above the largest object the route can legitimately carry: a
transaction is bounded by ``NetworkParams.max_tx_bytes`` (far below 32 KiB), a
proof carries a PGN of at most 256 KiB, and a block -- or a block in a gossip
envelope -- is bounded by ``max_block_bytes`` (1 MiB). A request that exceeds its
route's cap is refused with ``413`` before the body is parsed, so the process is
never asked to hold an arbitrarily large document.
"""

ORDER_ACTION_BODY_LIMIT: Final = 32 * 1024
"""Largest body ``POST /v1/orders/{order_id}/takes`` and ``.../cancels`` accept.

Both are one signed protocol object -- a hybrid signature is 3374 bytes and the
body adds a few hundred more -- so the same cap covers either.
"""

PROOF_CONCURRENCY: Final = 2
"""How many proof replays one node runs at a time."""


def body_limit_for(path: str) -> int:
    """The body cap for ``path``: the route's own, or the global maximum."""
    limit = ROUTE_BODY_LIMITS.get(path)
    if limit is not None:
        return limit
    if path.startswith("/v1/orders/") and path.endswith(("/takes", "/cancels")):
        return ORDER_ACTION_BODY_LIMIT
    return MAX_REQUEST_BYTES


class BodyLimitMiddleware:
    """Refuse an oversized request body before any route parses it.

    This is deliberately a pure ASGI middleware, not a
    ``BaseHTTPMiddleware``: it wraps ``receive`` so a body sent without a
    ``Content-Length`` is counted as it streams, and it never buffers the body
    itself. A declared length over the cap is refused without reading a byte,
    which is what makes ``curl -d @/dev/zero`` cheap to reject.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = body_limit_for(scope.get("path", ""))
        headers = {name.lower(): value for name, value in scope.get("headers", [])}
        declared = headers.get(b"content-length")
        if declared is not None:
            try:
                too_long = int(declared) > limit
            except ValueError:
                too_long = True
            if too_long:
                await self._reject(scope, receive, send, limit)
                return
        received = 0
        refused = False
        answered = False

        async def counting_receive() -> Message:
            nonlocal received, refused
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    # End the body early rather than raising: FastAPI turns any
                    # exception out of body parsing into a 400, which would hide
                    # the real reason. The response is replaced below instead.
                    refused = True
                    return {"type": "http.request", "body": b"", "more_body": False}
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal answered
            if not refused:
                await send(message)
                return
            # The route saw a truncated body and answered something; that answer
            # is discarded in favour of one 413.
            if message["type"] == "http.response.start" and not answered:
                answered = True
                await self._reject(scope, receive, send, limit)

        await self.app(scope, counting_receive, guarded_send)

    async def _reject(self, scope: Scope, receive: Receive, send: Send, limit: int) -> None:
        response = _error_response(
            413, f"request body exceeds the {limit}-byte limit for this route"
        )
        await response(scope, receive, send)


def web_dist_root() -> Path | None:
    """The built explorer's directory, or ``None`` when nothing has been built.

    ``SCCP_WEB_DIST`` is an override, not a hint: an operator (or a container)
    that points it at a directory without an ``index.html`` gets no explorer
    rather than a stale bundle from somewhere else on disk. Without the variable
    the only candidate is ``src/web/dist`` next to a source checkout; an
    installed wheel carries no explorer, so ``None`` is the normal answer there
    and the node simply serves its JSON API alone.
    """
    configured = os.environ.get(WEB_DIST_ENV)
    if configured:
        directory = Path(configured)
        return directory if (directory / "index.html").is_file() else None
    fallback = Path(__file__).resolve().parents[2] / "web" / "dist"
    return fallback if (fallback / "index.html").is_file() else None


def _error_response(status_code: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"detail": message})


CONTRACT_IGNORED_KEYS = frozenset(
    {"description", "examples", "operationId", "summary", "tags", "title"}
)
"""Schema keys that may change without affecting a client.

Prose, generated ids and the Swagger group names organize the page a human
reads; dropping them keeps a documentation edit out of the pinned contract in
``tests/fixtures/openapi.json``, while routes, fields and status codes stay in it.
"""


def _normalise(value: Any) -> Any:
    """Recursively drop prose and generated ids from a JSON document."""
    if isinstance(value, dict):
        return {
            key: _normalise(item)
            for key, item in sorted(value.items())
            if key not in CONTRACT_IGNORED_KEYS
        }
    if isinstance(value, list):
        return [_normalise(item) for item in value]
    return value


def openapi_contract(app: FastAPI) -> dict[str, Any]:
    """The API schema projected onto the parts a client actually depends on.

    Prose, generated operation ids and Swagger group names are dropped so
    documentation edits do not churn the snapshot, and ``info`` is dropped because
    it carries the package version. Routes, parameters, request bodies, response
    codes and model fields all survive, so an accidental breaking change fails
    ``tests/unit/test_api.py`` until ``scripts/make_openapi_fixture.py`` is run
    on purpose.
    """
    schema = _normalise(app.openapi())
    assert isinstance(schema, dict)  # FastAPI always returns a mapping
    schema.pop("info", None)
    return schema


API_DESCRIPTION: Final = """The node's JSON API (PROTOCOL.md section 14.1).

Every response is a frozen pydantic model and every top-level body names its
network, so a wallet can refuse a node on the wrong one. `GET /v1/status` is the
health check. Errors are `{"detail": "..."}`: 400 for a rejected object, 404 for
an unknown id, 413 for a body over the route's limit, 429 for a rate-limited
write or faucet grant and 202 for a block whose parent is unknown.

The write routes are limited per client: `POST /v1/tx`, `/v1/proofs`,
`/v1/blocks`, `/v1/orders`, `/v1/orders/{id}/takes` and
`/v1/orders/{id}/cancels` share a token bucket, and `GET /v1/policy` reports it
along with the node's mempool bounds. Those numbers are this node's policy, not
consensus constants -- `/v1/params` carries the latter.

The wire formats behind these routes -- transaction payloads, the epoch beacon,
the block checklist -- are in the protocol document; this page documents the
routes, their parameters and their response models.
"""
"""What the Swagger UI landing page says about itself."""

OPENAPI_TAGS: Final[tuple[dict[str, str], ...]] = (
    {"name": "node", "description": "This node: identity, parameters, mempool and peers."},
    {
        "name": "chain",
        "description": "Blocks, epochs, beacons, difficulty and confirmed transactions.",
    },
    {"name": "ledger", "description": "Accounts, signed submissions and the testnet faucet."},
    {
        "name": "chess",
        "description": "Games, matches, transcripts and the derived miner ratings.",
    },
    {
        "name": "defi",
        "description": "Liquidity pools, the HTLC bridge and the off-consensus order book.",
    },
)
"""Sections of the Swagger UI, in display order. Prose only: not in the contract."""


def create_app(service: NodeService, *, web_root: Path | None = None) -> FastAPI:
    """Build the FastAPI app for one node service.

    ``web_root`` mounts a built explorer (``src/web/dist``) at ``/`` so the JSON
    API and the HTML client share an origin; without it the app serves the API
    alone and nothing about the contract changes.
    """
    service.check_startup()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            service.close()

    app = FastAPI(
        title=f"sccp node ({service.params.network_id})",
        version=__version__,
        description=API_DESCRIPTION,
        openapi_tags=list(OPENAPI_TAGS),
        lifespan=lifespan,
    )
    app.state.service = service
    app.add_middleware(BodyLimitMiddleware)
    # Replaying a certified game is the most expensive thing a request can ask
    # for and it holds the GIL-free but CPU-bound chess verifier. Two at a time
    # keeps the node responsive under a proof flood; the write guard above it
    # bounds how fast they can be submitted.
    proof_limiter = anyio.CapacityLimiter(PROOF_CONCURRENCY)

    @app.exception_handler(NotFoundError)
    async def _not_found(_: Request, exc: NotFoundError) -> JSONResponse:
        return _error_response(404, str(exc))

    @app.exception_handler(RateLimitError)
    async def _rate_limited(_: Request, exc: RateLimitError) -> JSONResponse:
        response = _error_response(429, str(exc))
        response.headers["Retry-After"] = str(exc.retry_after)
        return response

    @app.exception_handler(OrphanBlockError)
    async def _orphan(_: Request, exc: OrphanBlockError) -> JSONResponse:
        return _error_response(202, str(exc))

    @app.exception_handler(FaucetDisabledError)
    async def _faucet_disabled(_: Request, exc: FaucetDisabledError) -> JSONResponse:
        return _error_response(404, str(exc))

    @app.exception_handler(SccpError)
    async def _bad_request(_: Request, exc: SccpError) -> JSONResponse:
        return _error_response(400, str(exc))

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

    @app.get("/v1/bridge", response_model=BridgeView, tags=["defi"])
    def bridge() -> BridgeView:
        """Return the bridge's Ethereum environment and confirmation policy.

        The view names the network, the configured RPC endpoint and HTLC contract
        (when an operator supplied them) and the confirmation count a claim
        waits for. A node without a configured bridge still answers, with those
        fields unset, instead of pretending the bridge exists.
        """
        return service.bridge_view()

    @app.get("/v1/orders", response_model=OrderList, tags=["defi"])
    def orders(
        maker_sccp: str | None = Query(default=None),
        give_asset: str | None = Query(default=None),
        want_asset: str | None = Query(default=None),
    ) -> OrderList:
        """List open off-consensus orders, optionally filtered by maker or asset.

        An empty string or omitted asset means native ZQWX. The list is a view
        of the node's current order book snapshot; it is not consensus data.
        """
        return service.order_list(
            maker_sccp=maker_sccp, give_asset=give_asset, want_asset=want_asset
        )

    @app.get("/v1/orders/{order_id}", response_model=OrderDetail, tags=["defi"])
    def order(order_id: str) -> OrderDetail:
        """Return one order by its 32-byte lowercase hex id.

        The detail includes the maker, the two sides, the remaining amount and
        the takes already recorded against it. An unknown or expired order is a
        ``404`` with the shared error envelope.
        """
        return service.order_detail(order_id)

    @app.post("/v1/orders", response_model=OrderAccepted, tags=["defi"])
    def submit_order(order: Order, http_request: Request) -> OrderAccepted:
        """Admit a signed order to the off-consensus book.

        The order carries its maker's signature over the canonical body; the
        node re-verifies it, checks the maker can cover the give side and returns
        the stored order id. Nothing here touches the chain.
        """
        service.guard.take(client_identity(http_request), now=service.clock())
        return service.submit_order(order)

    @app.post("/v1/orders/{order_id}/takes", response_model=TakeAccepted, tags=["defi"])
    def submit_take(order_id: str, take: Take, http_request: Request) -> TakeAccepted:
        """Admit a signed take against the order named by the route.

        The take must name the same order id as the route and be signed by the
        taker. The node rejects a missing order with ``404`` and a mismatched or
        unfunded take as a validation error; a take whose ETH leg is more than a
        week away is refused, because the SCCP leg is derived from it.
        """
        service.guard.take(client_identity(http_request), now=service.clock())
        return service.submit_take(order_id, take)

    @app.post("/v1/orders/{order_id}/cancels", response_model=OrderCancelled, tags=["defi"])
    def cancel_order(order_id: str, cancel: Cancel, http_request: Request) -> OrderCancelled:
        """Withdraw an open order with the maker's signature.

        Only the maker's hybrid key can produce a cancel for the maker's order,
        and only an untaken order can be withdrawn: once a take names the order
        the taker's ETH is already locked, so the order stays readable until the
        swap is claimed or refunded. A cancel for an order this node does not
        hold is a success with ``removed: false``, which keeps retries and
        gossip relays idempotent.
        """
        service.guard.take(client_identity(http_request), now=service.clock())
        return service.cancel_order(order_id, cancel)

    @app.get("/v1/htlcs", response_model=HtlcList, tags=["defi"])
    def htlcs(
        address: str | None = Query(default=None),
        hashlock: str | None = Query(default=None, pattern=r"^[0-9a-f]{64}$"),
    ) -> HtlcList:
        """List HTLCs, optionally filtered by participant or hashlock.

        ``address`` matches either side of the lock and ``hashlock`` must be the
        full 64-character lowercase hex digest. The filters combine with AND; no
        filter returns every HTLC the chain knows.
        """
        return service.htlcs(address=address, hashlock=hashlock)

    @app.get("/v1/htlcs/{htlc_id}", response_model=HtlcView, tags=["defi"])
    def htlc(htlc_id: str) -> HtlcView:
        """Return one HTLC by its 32-byte lowercase hex id.

        The view carries the lock, both parties, the hashlock, the timelock and
        whether the lock is still open, claimed or refunded. Unknown ids are a
        ``404``.
        """
        return service.htlc(htlc_id)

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

    @app.get("/v1/accounts/{address}", response_model=AccountView, tags=["ledger"])
    def account(address: str) -> AccountView:
        """Return one account's spendable, immature and bonded balances.

        The response includes the next ledger nonce, assets, the registered
        public key and the miner's registration and bond status. A malformed or
        foreign-network address is a ``400``; an address the chain has never seen
        is a zero-valued account rather than a ``404``.
        """
        return service.account(address)

    @app.get("/v1/pools", response_model=PoolList, tags=["defi"])
    def pools() -> PoolList:
        """List every AMM pool with its reserves, fee and LP shares.

        ``asset_a`` of ``null`` means native ZQWX. The values are the canonical
        pool state the DEX transactions act on, so a client can quote a swap
        from this response alone.
        """
        return service.pools()

    @app.get("/v1/pools/{pool_id}", response_model=PoolView, tags=["defi"])
    def pool(pool_id: str) -> PoolView:
        """Return one AMM pool by its 32-byte lowercase hex id.

        The view carries both reserves, the total LP supply, every holder's
        shares and the fee in basis points. An unknown pool id is a ``404``.
        """
        return service.pool(pool_id)

    @app.get("/v1/tokens", response_model=TokenList, tags=["defi"])
    def tokens() -> TokenList:
        """List every variant token registered on this chain.

        Registration is permissionless and immutable: each row carries the
        asset id, ruleset, issuance schedule and clock the token's
        ``register_token`` transaction fixed, plus the total ever minted. A
        client can open a pool or read a balance from this response alone.
        """
        return service.tokens()

    @app.get("/v1/tokens/{reference}", response_model=TokenView, tags=["defi"])
    def token(reference: str) -> TokenView:
        """Return one registered token by ticket, token id, internal name, name or ticker.

        The registration ticket and the network-assigned token id are unique, so
        either is safe for a wallet's manual lookup. A display name or ticker is
        metadata and may be shared, so it resolves only when exactly one token
        uses it; an unknown or ambiguous reference is a ``404``.
        """
        return service.token(reference)

    @app.get("/v1/tokens/{reference}/overview", response_model=TokenOverview, tags=["defi"])
    def token_overview(
        reference: str,
        transaction_limit: int = Query(default=50, ge=1, le=200),
    ) -> TokenOverview:
        """Return one token's chain overview.

        The response carries the immutable token record, its top ten holders by
        current balance (including immature coinbase value), the newest
        transactions that created, moved, traded or locked the token, and the
        miners whose blocks carried the most proofs for its variant. Bodies are
        read from the adopted branch; a node that no longer holds an old block
        cannot list that block's transactions, so ``transaction_total`` is what
        this node can still prove.
        """
        return service.token_overview(reference, transaction_limit=transaction_limit)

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

    @app.get("/v1/difficulty", response_model=DifficultyView, tags=["chain"])
    def difficulty() -> DifficultyView:
        """Return the current difficulty target and the retarget history.

        The history is what the consensus retarget reads, so a miner can check
        that its local target matches the node's before submitting a block.
        """
        return service.difficulty()

    @app.get("/v1/ratings", response_model=RatingsView, tags=["chess"])
    def ratings(limit: int = Query(default=100, ge=1, le=1000)) -> RatingsView:
        """List miner ratings, strongest first, capped by ``limit``.

        Ratings are derived from proven games on the adopted chain, not from
        relay claims, so the list is deterministic for a given tip.
        """
        return service.ratings(limit=limit)

    @app.get("/v1/ratings/{address}", response_model=MinerRatingDetail, tags=["chess"])
    def miner_rating(address: str) -> MinerRatingDetail:
        """Return one miner's rating, games played and per-opponent record.

        An address that has never proven a game is a ``404``: an unrated miner
        has no rating to report. A malformed or foreign-network address is a
        ``400`` before any lookup.
        """
        return service.miner_rating(address)

    @app.get("/v1/games", response_model=GameList, tags=["chess"])
    def games(
        limit: int = Query(default=25, ge=1, le=200),
        before_height: int | None = Query(default=None, ge=0),
        before_game_hash: str | None = Query(default=None, min_length=1),
    ) -> GameList:
        """List proven games newest first with a paging cursor.

        ``before_height`` and ``before_game_hash`` page through games at the same
        block tied on height, so an explorer never skips or repeats a game at a
        boundary. Settled games carry an on-chain proof and pooled proofs appear
        first on the first page. ``total`` and ``pending`` describe every game
        this node knows, not just the rows returned by this call.
        """
        return service.games(
            limit=limit,
            before_height=before_height,
            before_game_hash=before_game_hash,
        )

    @app.get("/v1/games/{game_hash}", response_model=GameView, tags=["chess"])
    def game(game_hash: str) -> GameView:
        """Return one proven game by its 32-byte lowercase hex hash.

        The view names both miners, the result, the block that carries the proof
        and the transcript digest. Unknown hashes are a ``404``.
        """
        return service.game(game_hash)

    @app.get("/v1/games/{game_hash}/pgn", response_model=GamePgn, tags=["chess"])
    def game_pgn(game_hash: str) -> GamePgn:
        """Return one proven game as a PGN document.

        The PGN is rebuilt from the certified transcript, so it is the same
        record the proofs cover rather than a client-supplied string. Unknown
        hashes are a ``404``.
        """
        return service.game_pgn(game_hash)

    @app.get("/v1/matches/{match_id}", response_model=MatchInfo, tags=["chess"])
    def match(match_id: str) -> MatchInfo:
        """Return a relay match visible to this node, by match id.

        The node keeps matches it was told about through gossip or its own
        sessions; an id it has never seen is a ``404``. This is not consensus
        data and may lag the relay.
        """
        return service.match(match_id)

    @app.get("/v1/matches/{match_id}/transcript", response_model=Transcript, tags=["chess"])
    def transcript(match_id: str) -> Transcript:
        """Return the certified transcript for one match id.

        The transcript is the co-signed move record a proof is built from; a
        match without one is a ``404``. Unknown fields are omitted by the model,
        so the response is exactly the wire transcript.
        """
        return service.transcript(match_id)

    @app.get("/v1/faucet", tags=["ledger"])
    def faucet_status() -> dict[str, object]:
        """Return the faucet's grant amount, cooldown and remaining budget.

        A node started without a faucet answers ``404`` rather than inventing an
        empty status, so a client can tell "disabled" from "out of coins".
        """
        if service.faucet is None:
            raise FaucetDisabledError("the faucet is disabled")
        return service.faucet.status()

    @app.post("/v1/faucet", response_model=FaucetView, tags=["ledger"])
    def faucet(request: FaucetRequest, http_request: Request) -> FaucetView:
        """Grant testnet coins to an address, subject to the faucet policy.

        One grant per address per cooldown window; a repeat is a ``429`` with a
        ``Retry-After`` header. A disabled faucet is a ``404`` and an unfunded or
        malformed request a ``400``.
        """
        service.guard.take(client_identity(http_request), now=service.clock())
        return service.faucet_request(
            request.address, client=client_identity(http_request), amount=request.amount
        )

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

    @app.get("/v1/transactions/{txid}", response_model=TransactionRecord, tags=["chain"])
    def transaction(txid: str) -> TransactionRecord:
        """Return one confirmed transaction by its 32-byte hex id.

        The record includes the block that carries it and the canonical body, so
        a wallet can reconcile its history against the chain. Unknown ids are a
        ``404``; a mempool-only transaction is not found here.
        """
        return service.transaction(txid)

    @app.post("/v1/tx", response_model=TxAccepted, tags=["ledger"])
    def submit_tx(tx: Transaction, http_request: Request) -> TxAccepted:
        """Validate a signed transaction and admit it to the mempool.

        The node checks the signature, nonce, balance and ledger rules before
        returning the txid. A consensus-invalid transaction is a ``400``; one
        that is valid but not yet mined stays in the mempool. The pool is
        bounded and the routes are rate limited, so a ``400`` may also mean
        "this node will not hold that" (its fee floor, its byte cap or a full
        bag of proofs) -- ``GET /v1/policy`` reports the numbers.
        """
        service.guard.take(client_identity(http_request), now=service.clock())
        return service.submit_transaction(tx)

    @app.post("/v1/proofs", response_model=ProofAccepted, tags=["ledger"])
    async def submit_proof(proof: WinProof, http_request: Request) -> ProofAccepted:
        """Validate a game proof and admit it to the mempool.

        A proof is accepted only when the certified transcript replays to the
        claimed result and both seats signed it; otherwise the failure is a
        ``400`` with the reason. Replaying a game is the most expensive work a
        write route can ask for, so this route runs on the worker threadpool
        behind a small limiter: two replays at a time, whatever the request
        rate, and the rest of the API keeps answering.
        """
        service.guard.take(client_identity(http_request), now=service.clock())
        return await anyio.to_thread.run_sync(service.announce_proof, proof, limiter=proof_limiter)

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

    if web_root is not None:
        # Mounted last: Starlette matches routes in declaration order, so the
        # JSON API keeps winning every path it owns.
        app.mount("/", StaticFiles(directory=web_root, html=True), name="web")

    return app


__all__ = [
    "CONTRACT_IGNORED_KEYS",
    "WEB_DIST_ENV",
    "create_app",
    "openapi_contract",
    "web_dist_root",
]
