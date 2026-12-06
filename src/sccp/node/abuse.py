"""Per-client request limits for the node's expensive routes.

Every write route runs real work before it can say no: a transaction signature
check, a block replay, a proof's chess replay. The faucet already limits grants
per client, but nothing limited ``POST /v1/tx`` or ``POST /v1/proofs``, so one
caller could queue an unbounded number of them. A :class:`RequestGuard` is a
token bucket per client in front of those routes, and ``client_identity`` decides
what "per client" means: the peer address, or the address a trusted reverse
proxy appends to ``X-Forwarded-For``.

The same bucket shape limits the light-client proof reads. They are ``GET``s but
not cheap: a state proof walks the radix trie and a body proof hashes a block
body, so a caller that is not made to wait can pin a CPU. A node keeps two
buckets per client -- :attr:`~sccp.node.service.NodeService.guard` for writes and
:attr:`~sccp.node.service.NodeService.read_guard` for proofs -- because a client
streaming headers should never be starved by its own writes, and vice versa.

Neither is consensus. A node behind a proxy must opt in with
``SCCP_TRUST_PROXY=1`` (``sccp node run --trust-proxy``), because the header is
otherwise caller-controlled: the leftmost entry is whatever the client wrote and
the rightmost is the one the proxy appended, which is why only the rightmost is
read.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from typing import Final

from fastapi import Request

from sccp.errors import RateLimitError

TRUST_PROXY_ENV = "SCCP_TRUST_PROXY"
"""Environment variable that lets this node believe ``X-Forwarded-For``."""

FORWARDED_ALLOW_IPS_ENV = "SCCP_FORWARDED_ALLOW_IPS"
"""Comma-separated proxy addresses whose ``X-Forwarded-For`` is believed."""

DEFAULT_TRUSTED_PROXIES: Final[tuple[str, ...]] = ("127.0.0.1", "::1")
"""Proxies trusted by default: the loopback terminator the deploy stack puts in front."""

DEFAULT_WRITE_RATE = 20.0
"""Sustained writes per second, per client."""

DEFAULT_WRITE_BURST = 100
"""How many writes one client may make back-to-back before the rate applies."""

DEFAULT_READ_RATE = 50.0
"""Sustained proof reads per second, per client."""

DEFAULT_READ_BURST = 200
"""How many proof reads one client may make back-to-back before the rate applies.

Generous for the reason the routes exist: a syncing client pages headers and then
asks for proofs in a loop, so a limit tight enough to be felt by an honest wallet
would simply break it. It still bounds a caller that would otherwise hash block
bodies as fast as the node can answer.
"""

MAX_TRACKED_CLIENTS = 4_096
"""How many client buckets are kept; the least recently seen are dropped."""

MAX_REQUEST_BYTES = 2 * 1024 * 1024
"""Largest request body any route accepts.

A block's canonical body is capped at ``NetworkParams.max_block_bytes`` (1 MiB),
and a gossiped block wraps one in an envelope, so 2 MiB is twice the largest
object the protocol can carry. Routes that take a smaller object get a smaller
cap; see ``sccp.node.app.ROUTE_BODY_LIMITS``.
"""


def trust_proxy_enabled() -> bool:
    """Whether ``X-Forwarded-For`` from the fronting proxy is believed."""
    return os.environ.get(TRUST_PROXY_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def forwarded_allow_ips() -> tuple[str, ...]:
    """The addresses whose forwarded header is believed: ``SCCP_FORWARDED_ALLOW_IPS``.

    Defaults to loopback, which is where the deploy stack's terminator sits. The
    same value is handed to uvicorn, so the address uvicorn rewrites and the
    address :func:`client_identity` reads can never disagree.
    """
    raw = os.environ.get(FORWARDED_ALLOW_IPS_ENV, "")
    if not raw.strip():
        return DEFAULT_TRUSTED_PROXIES
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def client_identity(request: Request) -> str:
    """The client a limit should be keyed on.

    Without ``SCCP_TRUST_PROXY`` this is the socket's peer address, which a
    caller cannot forge. With it, the rightmost ``X-Forwarded-For`` entry is
    used -- the proxy appends the address it saw, so the leftmost entries are
    client-supplied and only the last one is evidence -- and only when the
    socket's own peer is one of ``forwarded_allow_ips()``. A caller who reaches
    the port directly, with any header they like, is still keyed on its socket
    address.
    """
    peer = request.client.host if request.client is not None else None
    if trust_proxy_enabled() and peer is not None and peer in forwarded_allow_ips():
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            candidate = forwarded.split(",")[-1].strip()
            if candidate:
                return candidate
    return peer if peer is not None else "unknown"


@dataclass(slots=True)
class RequestGuard:
    """A token bucket per client for the routes that cost real CPU."""

    rate: float = DEFAULT_WRITE_RATE
    burst: int = DEFAULT_WRITE_BURST
    max_clients: int = MAX_TRACKED_CLIENTS
    buckets: dict[str, tuple[float, float]] = field(default_factory=dict)
    """``client -> (tokens, last update)``, in seconds."""
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)
    """Serialises :meth:`take`. FastAPI runs these sync routes on its threadpool."""

    def take(self, client: str, *, now: int) -> None:
        """Spend one token for ``client`` or raise :class:`RateLimitError`.

        ``now`` is integer seconds from the service clock: the guard shares the
        node's clock so a test can advance it without sleeping.
        """
        if self.burst <= 0 or self.rate <= 0:
            return
        with self._lock:
            tokens, updated = self.buckets.get(client, (float(self.burst), float(now)))
            replenished = min(float(self.burst), tokens + max(0.0, now - updated) * self.rate)
            if replenished < 1.0:
                wait = max(1, int((1.0 - replenished) / self.rate) + 1)
                raise RateLimitError(
                    f"too many requests from {client}; this node accepts "
                    f"{self.rate:g} per second, try again in {wait} seconds",
                    retry_after=wait,
                )
            self.buckets[client] = (replenished - 1.0, float(now))
            self._prune(now=now)

    def _prune(self, *, now: int) -> None:
        """Keep the bucket table bounded on a node with many distinct clients."""
        if len(self.buckets) <= self.max_clients:
            return
        full_and_stale = [
            client
            for client, (tokens, updated) in self.buckets.items()
            if tokens >= self.burst and now - updated > 60
        ]
        for client in full_and_stale:
            del self.buckets[client]
        while len(self.buckets) > self.max_clients:
            oldest = min(self.buckets.items(), key=lambda item: item[1][1])[0]
            del self.buckets[oldest]


def default_read_guard() -> RequestGuard:
    """The guard in front of the light-client proof routes.

    A separate instance from the write guard so a wallet syncing headers and then
    asking for proofs cannot spend its own write budget on reads.
    """
    return RequestGuard(rate=DEFAULT_READ_RATE, burst=DEFAULT_READ_BURST)


__all__ = [
    "DEFAULT_READ_BURST",
    "DEFAULT_READ_RATE",
    "DEFAULT_TRUSTED_PROXIES",
    "DEFAULT_WRITE_BURST",
    "DEFAULT_WRITE_RATE",
    "FORWARDED_ALLOW_IPS_ENV",
    "MAX_REQUEST_BYTES",
    "MAX_TRACKED_CLIENTS",
    "TRUST_PROXY_ENV",
    "RequestGuard",
    "client_identity",
    "default_read_guard",
    "forwarded_allow_ips",
    "trust_proxy_enabled",
]
