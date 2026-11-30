"""Fetching the pinned drand round an epoch boundary needs.

The beacon is a consensus input (PROTOCOL.md 6), so whichever process assembles
the boundary block must hold the round *before* it can build one. This is the
only place in the codebase that talks to a drand endpoint: it fetches, checks
the signature against the pinned quicknet key, and only then caches or serves
the round. Nothing downstream ever sees an unverified signature, which is why
the miner can treat a cached round as a fact.

Two consumers share one feed:

* the node's settlement miner, which needs the round to build the block that
  opens an epoch, and
* ``GET /v1/drand/{round}``, the same round proxied to anyone who cannot reach
  drand directly -- a testnet miner behind an egress firewall, or an operator
  checking what the boundary actually attested to.

A published round never changes, so a verified round is cached for the life of
the process: re-verifying on every retry would spend a pairing for nothing.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Final

import httpx

from sccp.errors import DrandUnavailableError
from sccp.node.models import DrandRound
from sccp.protocol.beacon import DRAND_SIGNATURE_BYTES
from sccp.protocol.drand import QUICKNET_CHAIN_HASH, QUICKNET_VERIFIER

DEFAULT_DRAND_URL: Final = f"https://api.drand.sh/{QUICKNET_CHAIN_HASH}"
"""quicknet's public HTTP endpoint: the host *and* the chain hash the pinned key
belongs to, so one URL names one chain. ``--drand-url`` overrides it."""


@dataclass(slots=True)
class DrandFeed:
    """A verified-round cache in front of one drand HTTP endpoint."""

    network: str
    base_url: str = DEFAULT_DRAND_URL
    """Either a drand endpoint (``/public/{round}`` is appended) or a URL
    template containing ``{round}``, so a node can point at a peer's
    ``/v1/drand/{round}`` proxy instead of the public API."""
    timeout_seconds: float = 4.0
    attempts: int = 5
    """Tries per fetch; a boundary polls again on the next loop anyway."""
    backoff_seconds: float = 0.5
    client: httpx.Client | None = field(default=None, repr=False)
    _cache: dict[int, DrandRound] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self.base_url = self.base_url.rstrip("/")
        if not self.base_url:
            raise DrandUnavailableError("a drand feed needs a base URL")
        if self.attempts < 1:
            raise DrandUnavailableError("a drand feed needs at least one attempt")

    def round(self, round_number: int) -> DrandRound:
        """The verified round, fetching it once if this process has not seen it."""
        if isinstance(round_number, bool) or not isinstance(round_number, int) or round_number < 1:
            raise DrandUnavailableError(f"{round_number!r} is not a drand round number")
        cached = self._cache.get(round_number)
        if cached is not None:
            return cached
        signature, randomness = self._read(round_number, self._fetch(round_number))
        if not QUICKNET_VERIFIER(round_number, signature):
            # Deliberately no retry: a wrong signature is either a corrupted
            # mirror or a hostile one, and neither gets better by asking again.
            raise DrandUnavailableError(
                f"{self.base_url} served a signature that does not verify for round {round_number}"
            )
        verified = DrandRound(
            network=self.network,
            round=round_number,
            signature=signature,
            randomness=randomness,
        )
        self._cache[round_number] = verified
        return verified

    def attestation(self, round_number: int) -> tuple[int, str]:
        """``(round, signature)``: exactly what the header carries."""
        verified = self.round(round_number)
        return verified.round, verified.signature

    def cached(self, round_number: int) -> DrandRound | None:
        """A round this process has already verified, without any I/O."""
        return self._cache.get(round_number)

    def _read(self, round_number: int, payload: object) -> tuple[str, str]:
        """Pick the signature and randomness out of a drand v2 response."""
        if not isinstance(payload, dict):
            raise DrandUnavailableError(f"{self.base_url} did not return a JSON object")
        served = payload.get("round")
        signature = payload.get("signature")
        randomness = payload.get("randomness")
        if served != round_number:
            raise DrandUnavailableError(
                f"{self.base_url} answered round {round_number} with round {served!r}"
            )
        if not isinstance(signature, str) or len(signature) != DRAND_SIGNATURE_BYTES * 2:
            raise DrandUnavailableError(f"round {round_number} carries no 48-byte signature")
        signature = signature.lower()
        try:
            digest = sha256(bytes.fromhex(signature)).hexdigest()
        except ValueError:
            raise DrandUnavailableError(f"round {round_number} signature is not hex") from None
        if not isinstance(randomness, str) or randomness.lower() != digest:
            # The v2 API always publishes sha256(signature) as `randomness`.
            # Checking it costs nothing and catches a mirror that mixes fields.
            raise DrandUnavailableError(
                f"round {round_number} does not publish randomness = sha256(signature)"
            )
        return signature, digest

    def url_for(self, round_number: int) -> str:
        """The URL one round is fetched from, template or public API.

        drand's HTTP API reserves ``/public`` for the beacon itself and puts the
        round after it: ``{host}/{chain-hash}/public/{round}``, or
        ``{host}/public/{round}`` when the host serves a single chain. There is no
        version segment in the path -- ``/public/2/{round}`` answers 404, which is
        how a boundary that could not fetch its round looked in a deployed stack.
        """
        if "{round}" in self.base_url:
            return self.base_url.format(round=round_number)
        return f"{self.base_url}/public/{round_number}"

    def _fetch(self, round_number: int) -> object:
        """GET one round, retrying transient failures with a small backoff."""
        if self.client is None:
            self.client = httpx.Client(timeout=self.timeout_seconds)
        url = self.url_for(round_number)
        last = ""
        for attempt in range(self.attempts):
            if attempt:
                time.sleep(self.backoff_seconds * (2 ** (attempt - 1)))
            try:
                response = self.client.get(url)
                response.raise_for_status()
                return response.json()
            except (httpx.HTTPError, ValueError) as exc:
                last = str(exc)
        raise DrandUnavailableError(
            f"cannot fetch drand round {round_number} from {self.base_url} "
            f"after {self.attempts} attempt(s): {last}"
        )

    def close(self) -> None:
        """Release the HTTP client this feed created, if it created one."""
        if self.client is not None:
            self.client.close()
            self.client = None


__all__ = ["DEFAULT_DRAND_URL", "DrandFeed"]
