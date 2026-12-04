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
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from sccp.errors import (
    FaucetDisabledError,
    NotFoundError,
    OrphanBlockError,
    RateLimitError,
    SccpError,
)
from sccp.node.abuse import MAX_REQUEST_BYTES
from sccp.node.api.chain import register as register_chain
from sccp.node.api.chess import register as register_chess
from sccp.node.api.defi import register as register_defi
from sccp.node.api.ledger import register as register_ledger
from sccp.node.api.light import register as register_light
from sccp.node.api.node import register as register_node
from sccp.node.service import NodeService
from sccp.telemetry import FASTAPI_TELEMETRY_OFF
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

Every cap is above the largest object the route can legitimately carry: a proof
carries a PGN of at most 256 KiB, and a block -- or a block in a gossip
envelope -- is bounded by ``max_block_bytes`` (1 MiB). A request that exceeds its
route's cap is refused with ``413`` before the body is parsed, so the process is
never asked to hold an arbitrarily large document.

The ``/v1/tx`` entry is a floor, not the final cap. A transaction is bounded by
``NetworkParams.max_tx_bytes`` (128 KiB on the shipped networks), and a
hybrid-signed claim really does run to tens of KiB, so :func:`create_app` raises
this entry to the network's own ``max_tx_bytes`` -- the same bound the mempool
and the block validator enforce. A transport cap below it refuses transactions
consensus accepts, and the node never sees the bytes that would settle a game.
"""

ORDER_ACTION_BODY_LIMIT: Final = 32 * 1024
"""Largest body ``POST /v1/orders/{order_id}/takes`` and ``.../cancels`` accept.

Both are one signed protocol object -- a hybrid signature is 3374 bytes and the
body adds a few hundred more -- so the same cap covers either.
"""

PROOF_CONCURRENCY: Final = 2
"""How many proof replays one node runs at a time."""

GOSSIP_CONCURRENCY: Final = 2
"""How many gossip envelopes one node applies at a time.

A gossiped object costs the same as submitting it directly -- a block is
rebuilt and re-checked, a proof is replayed -- so the route needs its own bound
rather than an unbounded threadpool slot. It is deliberately a *separate*
limiter from :data:`PROOF_CONCURRENCY`: if both shared one, a flood of cheap
envelopes could hold the queue that proof submissions need, and vice versa.
"""


def body_limit_for(path: str, limits: Mapping[str, int] = ROUTE_BODY_LIMITS) -> int:
    """The body cap for ``path``: the route's own, or the global maximum."""
    limit = limits.get(path)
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

    def __init__(self, app: ASGIApp, *, limits: Mapping[str, int] | None = None) -> None:
        self.app = app
        self.limits: Mapping[str, int] = ROUTE_BODY_LIMITS if limits is None else limits

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = body_limit_for(scope.get("path", ""), self.limits)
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

Every response is a frozen pydantic model. Every top-level body names its network
except the raw match transcript, whose network is carried by its signed
certificate, so a wallet can refuse a node on the wrong one. `GET /v1/status` is
the health check. Errors are `{"detail": "..."}`: 400 for a rejected object, 404
for an unknown id, 413 for a body over the route's limit, 429 for a rate-limited
write or faucet grant and 202 for a block whose parent is unknown.

The write routes are limited per client: `POST /v1/tx`, `/v1/proofs`,
`/v1/blocks`, `/v1/gossip`, `/v1/faucet`, `/v1/orders`,
`/v1/orders/{order_id}/takes` and `/v1/orders/{order_id}/cancels` share a token
bucket, and `GET /v1/policy` reports it
along with the node's mempool bounds. Those numbers are this node's policy, not
consensus constants -- `/v1/params` carries the latter. The two replay-heavy
writes, `/v1/proofs` and `/v1/gossip`, also run behind their own small
concurrency limits, so a flood on one cannot starve the other or the reads.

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
    {
        "name": "light",
        "description": "Headers and merkle proofs a client verifies without a ledger.",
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
        # No OpenTelemetry: sccp logs to stdout and /v1/status (see sccp.telemetry).
        telemetry=FASTAPI_TELEMETRY_OFF,
    )
    app.state.service = service
    # A transaction may be as large as the network's own ``max_tx_bytes``; the
    # route's 32 KiB entry is only a floor for a caller that never reaches the
    # mempool (see ``ROUTE_BODY_LIMITS``).
    limits = dict(ROUTE_BODY_LIMITS)
    limits["/v1/tx"] = max(limits["/v1/tx"], service.params.max_tx_bytes)
    app.add_middleware(BodyLimitMiddleware, limits=limits)
    # Replaying a certified game is the most expensive thing a request can ask
    # for and it holds the GIL-free but CPU-bound chess verifier. Two at a time
    # keeps the node responsive under a proof flood; the write guard above it
    # bounds how fast they can be submitted.
    proof_limiter = anyio.CapacityLimiter(PROOF_CONCURRENCY)
    # Gossip applies whole objects -- blocks, proofs, transactions -- on the same
    # threadpool, so it gets its own bound for the same reason and one more:
    # /v1/gossip is reachable by anyone, and without a limit a burst of replays
    # there would queue behind (or ahead of) every other write and read.
    gossip_limiter = anyio.CapacityLimiter(GOSSIP_CONCURRENCY)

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

    register_node(app, service, gossip_limiter)
    register_chain(app, service)
    register_ledger(app, service, proof_limiter)
    register_chess(app, service)
    register_defi(app, service)
    register_light(app, service)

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
