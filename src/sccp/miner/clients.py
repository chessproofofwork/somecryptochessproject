"""HTTP clients the miner uses for the relay and node APIs.

Extracted from :mod:`sccp.miner.engine_miner` to keep the daemon module inside
its size budget: retry policy, JSON framing and relay failover are a transport
seam, separate from the match lifecycle. ``engine_miner`` re-exports the public
names so callers keep importing them from one place.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from typing import cast
from urllib.parse import urlencode

import httpx

from sccp.errors import RelayError, RelayNotFound, RelayUnavailable
from sccp.protocol.match import ClockBundle, MatchView
from sccp.protocol.models import FinalityAttestation, Transaction, Transcript, WinProof

RETRY_ATTEMPTS = 3
"""How often a relay or node call is retried on a transport error."""

RETRY_DELAY_SECONDS = 0.5
"""Base delay between retries; doubled each attempt."""


def is_gone(exc: BaseException) -> bool:
    """Whether ``exc`` says the relay has forgotten the resource (HTTP 404).

    :class:`~sccp.errors.RelayNotFound` is what this module raises. The message
    test is kept for relay clients that only raise a plain
    :class:`~sccp.errors.RelayError` -- the tests' stubs do, and so would any
    transport of a miner's own -- exactly as the string check used to work, but
    a real 404 no longer depends on the relay's error text.
    """
    return isinstance(exc, RelayNotFound) or "404" in str(exc)


def _sleep(attempt: int) -> None:
    time.sleep(RETRY_DELAY_SECONDS * (2**attempt))


class _HttpClient:
    """Shared retrying JSON transport for the relay and node clients."""

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.Client | None = None,
        timeout: float = 10.0,
        retries: int = RETRY_ATTEMPTS,
        backoff: Callable[[int], None] = _sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = client if client is not None else httpx.Client(timeout=timeout)
        self._owns_client = client is None
        self._retries = retries
        self._backoff = backoff

    def get(self, path: str) -> object:
        """GET ``path`` and return the decoded JSON body."""
        return self._request("GET", path)

    def post(self, path: str, document: Mapping[str, object]) -> object:
        """POST ``document`` to ``path`` and return the decoded JSON body."""
        return self._request("POST", path, document)

    def _request(
        self,
        method: str,
        path: str,
        document: Mapping[str, object] | None = None,
    ) -> object:
        last_error: Exception | None = None
        for attempt in range(self._retries):
            if attempt:
                self._backoff(attempt)
            try:
                response = self._client.request(method, f"{self.base_url}{path}", json=document)
            except httpx.HTTPError as exc:
                last_error = exc
                continue
            if response.status_code >= 500:
                last_error = RelayError(f"{method} {path} failed with {response.status_code}")
                continue
            if response.status_code == 404:
                raise RelayNotFound(f"{method} {path} -> 404: {response.text}")
            if response.status_code >= 400:
                raise RelayError(f"{method} {path} -> {response.status_code}: {response.text}")
            return response.json()
        raise RelayUnavailable(f"cannot reach {self.base_url}{path}: {last_error}")

    def close(self) -> None:
        """Close the underlying client when this object created it."""
        if self._owns_client:
            self._client.close()


class RelayClient:
    """The relay API a miner needs (PROTOCOL.md sections 8 and 14)."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8646",
        *,
        client: httpx.Client | None = None,
        timeout: float = 10.0,
        retries: int = RETRY_ATTEMPTS,
        backoff: Callable[[int], None] = _sleep,
    ) -> None:
        self._http = _HttpClient(
            base_url,
            client=client,
            timeout=timeout,
            retries=retries,
            backoff=backoff,
        )

    def matches(self, *, status: Sequence[str] | None = None) -> list[MatchView]:
        """Every session, or only those in ``status`` when the relay filters.

        The relay accepts repeated ``status`` parameters and filters before it
        renders a session. Asking for the open matches alone keeps a poll from
        serializing every finished game on the relay.
        """
        path = "/v1/matches"
        if status:
            path = f"{path}?{urlencode([('status', value) for value in status])}"
        document = self._http.get(path)
        if not isinstance(document, list):
            raise RelayError("relay /v1/matches did not return a list")
        return [MatchView.model_validate(item) for item in document]

    def match(self, match_id: str) -> MatchView:
        """One session by match id."""
        return MatchView.model_validate(self._http.get(f"/v1/matches/{match_id}"))

    def join(
        self,
        match_id: str,
        *,
        seat: str,
        public_key: str,
        signature: str,
    ) -> MatchView:
        """Join a seat by presenting the signed certificate."""
        document = self._http.post(
            f"/v1/matches/{match_id}/join",
            {"seat": seat, "public_key": public_key, "signature": signature},
        )
        return MatchView.model_validate(document)

    def move(
        self,
        match_id: str,
        *,
        seat: str,
        san: str,
        network: str | None = None,
        ply: int | None = None,
        clock_ms: int | None = None,
        signature: str | None = None,
    ) -> MatchView:
        """Submit one SAN move.

        Passing ``signature`` sends the clocked body of PROTOCOL.md section 8.4:
        ``{network, match_id, seat, ply, san, clock_ms, signature}``. The relay
        verifies the signature against the registered seat key and recomputes
        ``clock_ms`` from its own monotonic clock.
        """
        body: dict[str, object] = {"seat": seat, "san": san}
        if signature is not None:
            body["signature"] = signature
            body["network"] = network
            body["ply"] = ply
            body["clock_ms"] = clock_ms
        document = self._http.post(f"/v1/matches/{match_id}/move", body)
        return MatchView.model_validate(document)

    def resign(self, match_id: str, *, seat: str) -> MatchView:
        """Resign the match on ``seat``'s turn (``POST /v1/matches/{id}/resign``)."""
        document = self._http.post(f"/v1/matches/{match_id}/resign", {"seat": seat})
        return MatchView.model_validate(document)

    def receipts(self, match_id: str) -> ClockBundle | None:
        """The relay's clock bundle for ``match_id``, or ``None`` if unsupported.

        A relay that predates timed sessions answers 404 here; the miner then
        keeps using its own local receipts instead of failing the tick.
        """
        try:
            document = self._http.get(f"/v1/matches/{match_id}/receipts")
        except RelayError as exc:
            if is_gone(exc):
                return None
            raise
        return ClockBundle.model_validate(document)

    def result(self, match_id: str, *, seat: str, signature: str) -> MatchView:
        """Co-sign the result."""
        document = self._http.post(
            f"/v1/matches/{match_id}/result", {"seat": seat, "signature": signature}
        )
        return MatchView.model_validate(document)

    def transcript(self, match_id: str) -> Transcript:
        """Fetch the final transcript."""
        return Transcript.model_validate(self._http.get(f"/v1/matches/{match_id}/transcript"))

    def close(self) -> None:
        """Close the transport."""
        self._http.close()


class RelayPool:
    """A miner's relay endpoints: the one the operator named, then fallbacks.

    Every read or write the miner makes goes through this object, so one dead
    relay does not stop a miner that also knows a live one. Failover is
    deliberately narrow: only :class:`RelayUnavailable` (the transport failed or
    every attempt answered 5xx) moves to the next endpoint. A 4xx answer means
    the relay understood the request and rejected it -- a stale session after a
    restart, a move out of turn -- and replaying that request against another
    relay would not help, so it is raised and the poll loop records it.

    The active endpoint sticks once a call succeeds there, so a long outage of
    the first relay costs one probe per miner action rather than one per call.
    """

    def __init__(
        self,
        urls: Sequence[str],
        *,
        client_factory: Callable[[str], RelayClient] = RelayClient,
    ) -> None:
        cleaned = tuple(dict.fromkeys(url.rstrip("/") for url in urls if url))
        if not cleaned:
            raise RelayError("a miner needs at least one relay endpoint")
        self._urls = cleaned
        self._factory = client_factory
        self._clients: dict[str, RelayClient] = {}
        self._active = 0

    @property
    def base_url(self) -> str:
        """The endpoint currently answering."""
        return self._urls[self._active]

    @property
    def urls(self) -> tuple[str, ...]:
        """Every configured endpoint, in preference order."""
        return self._urls

    def _client(self, url: str) -> RelayClient:
        client = self._clients.get(url)
        if client is None:
            client = self._factory(url)
            self._clients[url] = client
        return client

    def _call(self, method: str, *args: object, **kwargs: object) -> object:
        failures: list[str] = []
        for offset in range(len(self._urls)):
            index = (self._active + offset) % len(self._urls)
            url = self._urls[index]
            try:
                result = getattr(self._client(url), method)(*args, **kwargs)
            except RelayUnavailable as exc:
                failures.append(f"{url}: {exc}")
                continue
            self._active = index
            return result
        raise RelayUnavailable("no relay endpoint answered: " + "; ".join(failures))

    def matches(self, *, status: Sequence[str] | None = None) -> list[MatchView]:
        """Every session the active relay knows about, optionally filtered."""
        if status is None:
            return cast("list[MatchView]", self._call("matches"))
        return cast("list[MatchView]", self._call("matches", status=status))

    def match(self, match_id: str) -> MatchView:
        """One session by match id."""
        return cast(MatchView, self._call("match", match_id))

    def join(self, match_id: str, *, seat: str, public_key: str, signature: str) -> MatchView:
        """Join a seat by presenting the signed certificate."""
        return cast(
            MatchView,
            self._call("join", match_id, seat=seat, public_key=public_key, signature=signature),
        )

    def move(
        self,
        match_id: str,
        *,
        seat: str,
        san: str,
        network: str | None = None,
        ply: int | None = None,
        clock_ms: int | None = None,
        signature: str | None = None,
    ) -> MatchView:
        """Submit one move."""
        return cast(
            MatchView,
            self._call(
                "move",
                match_id,
                seat=seat,
                san=san,
                network=network,
                ply=ply,
                clock_ms=clock_ms,
                signature=signature,
            ),
        )

    def resign(self, match_id: str, *, seat: str) -> MatchView:
        """Resign the match on ``seat``'s turn."""
        return cast(MatchView, self._call("resign", match_id, seat=seat))

    def receipts(self, match_id: str) -> ClockBundle | None:
        """The active relay's clock bundle for ``match_id``."""
        return cast("ClockBundle | None", self._call("receipts", match_id))

    def result(self, match_id: str, *, seat: str, signature: str) -> MatchView:
        """Co-sign the result."""
        return cast(MatchView, self._call("result", match_id, seat=seat, signature=signature))

    def transcript(self, match_id: str) -> Transcript:
        """Fetch the final transcript."""
        return cast(Transcript, self._call("transcript", match_id))

    def close(self) -> None:
        """Close every endpoint's transport."""
        for client in self._clients.values():
            client.close()
        self._clients.clear()


class NodeClient:
    """The subset of the node API a miner uses: tx, proof and status."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8645",
        *,
        client: httpx.Client | None = None,
        timeout: float = 10.0,
        retries: int = RETRY_ATTEMPTS,
        backoff: Callable[[int], None] = _sleep,
    ) -> None:
        self._http = _HttpClient(
            base_url,
            client=client,
            timeout=timeout,
            retries=retries,
            backoff=backoff,
        )

    def status(self) -> Mapping[str, object]:
        """The node's status document."""
        document = self._http.get("/v1/status")
        if not isinstance(document, Mapping):
            raise RelayError("node /v1/status did not return an object")
        return document

    def account(self, address: str) -> Mapping[str, object]:
        """The node's view of ``address``: balance, nonce and registration."""
        document = self._http.get(f"/v1/accounts/{address}")
        if not isinstance(document, Mapping):
            raise RelayError("node /v1/accounts did not return an object")
        return document

    def epoch(self, epoch: int) -> Mapping[str, object]:
        """The node's view of one epoch: beacon, roster and quotas."""
        document = self._http.get(f"/v1/epochs/{epoch}")
        if not isinstance(document, Mapping):
            raise RelayError("node /v1/epochs did not return an object")
        return document

    def tokens(self) -> Mapping[str, object]:
        """The node's list of chain-registered variant tokens."""
        document = self._http.get("/v1/tokens")
        if not isinstance(document, Mapping):
            raise RelayError("node /v1/tokens did not return an object")
        return document

    def submit_transaction(self, tx: Transaction) -> Mapping[str, object]:
        """Announce a signed transaction."""
        document = self._http.post("/v1/tx", tx.model_dump(mode="json", by_alias=True))
        if not isinstance(document, Mapping):
            raise RelayError("node /v1/tx did not return an object")
        return document

    def transaction(self, digest: str) -> Mapping[str, object]:
        """The node's record for a transaction: ``height`` or ``in_mempool``."""
        document = self._http.get(f"/v1/transactions/{digest}")
        if not isinstance(document, Mapping):
            raise RelayError("node /v1/transactions did not return an object")
        return document

    def announce_proof(self, proof: WinProof) -> Mapping[str, object]:
        """Announce a win proof."""
        document = self._http.post("/v1/proofs", proof.model_dump(mode="json", by_alias=True))
        if not isinstance(document, Mapping):
            raise RelayError("node /v1/proofs did not return an object")
        return document

    def finality(self) -> Mapping[str, object]:
        """The node's finalised height and pending checkpoint."""
        document = self._http.get("/v1/finality")
        if not isinstance(document, Mapping):
            raise RelayError("node /v1/finality did not return an object")
        return document

    def submit_finality_attestation(self, attestation: FinalityAttestation) -> Mapping[str, object]:
        """Submit one signed checkpoint attestation."""
        document = self._http.post(
            "/v1/finality/attestations",
            attestation.model_dump(mode="json", by_alias=True),
        )
        if not isinstance(document, Mapping):
            raise RelayError("node /v1/finality/attestations did not return an object")
        return document

    def close(self) -> None:
        """Close the transport."""
        self._http.close()
