"""The unattended miner daemon.

``EngineMiner`` is a library, not a process: it polls a relay through
:class:`RelayClient`, plays the moves it is assigned, signs them with its own
verified clock, co-signs results it can reproduce, submits timeout claims
only when its evidence verifies, and announces the resulting win proof to a node.
The CLI and the devnet drive the same object, which is what makes the whole loop
testable in-process over ASGI transports.

Safety rules the code enforces, not just documents:

- a match is played only when the miner's address is one of its two seats;
- a certificate is pinned per match id; a relay that changes it is refused;
- a result is signed only when the SAN list, ply count and termination can be
  replayed locally from the certificate's opening prefix;
- a clock-derived claim is signed only when ``verify_clock_evidence`` accepts
  the bundle, which requires a witness quorum;
- duplicate matches and relay restarts are idempotent: state is keyed by match
  id and nothing is signed twice.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import cast
from urllib.parse import urlencode

import chess
import httpx

from sccp.chain.finality import sign_attestation
from sccp.chain.state import State
from sccp.chess.engines import Engine
from sccp.chess.pgn import validate_pgn
from sccp.chess.variants import board_for_variant
from sccp.config import NetworkParams, VariantParams, get_network
from sccp.crypto.address import encode_address
from sccp.crypto.pq import HybridKeypair, hybrid_sign_domain, require_pq
from sccp.errors import (
    ClockError,
    ConfigError,
    EpochPipelineError,
    MinerError,
    RelayError,
    RelayUnavailable,
    SccpError,
)
from sccp.miner.epoch_pipeline import EpochPipeline, PipelineAction, TimeoutClaimAction
from sccp.protocol.clocks import (
    MatchClock,
    build_clock_evidence,
    clock_window,
    flag_result,
    sign_move,
    sign_receipt,
    time_control_for,
    verify_clock_evidence,
)
from sccp.protocol.match import ClockBundle, MatchView
from sccp.protocol.models import (
    ClockEvidence,
    Color,
    FinalityAttestation,
    FlagReceipt,
    MatchCertificate,
    MoveMessage,
    MoveReceipt,
    ResultValue,
    SignedMove,
    TimeoutClaim,
    Transaction,
    Transcript,
    WinProof,
)
from sccp.protocol.transcript import (
    build_win_proof,
    certificate_payload,
    create_result,
    expected_from_certificate,
    proof_from_transcript,
    render_transcript_pgn,
    sign_result,
)
from sccp.serialization import Domain
from sccp.wallet.service import WalletService

logger = logging.getLogger(__name__)
"""The miner's log: a refusal is the answer to "why is this seat not playing"."""

RETRY_ATTEMPTS = 3
"""How often a relay or node call is retried on a transport error."""

RETRY_DELAY_SECONDS = 0.5
"""Base delay between retries; doubled each attempt."""

EMPTY_SIGNATURE = "0" * 128
"""Placeholder for a :class:`SignedMove` before it is signed."""

OPEN_MATCH_STATUSES: tuple[str, ...] = ("pending", "active")
"""The session states a miner polls for; finished games are fetched by id."""


def monotonic_ms() -> int:
    """A monotonic millisecond clock; injected in tests."""
    return int(time.monotonic() * 1000)


def _sleep(attempt: int) -> None:
    time.sleep(RETRY_DELAY_SECONDS * (2**attempt))


@dataclass(frozen=True, slots=True)
class MinerConfig:
    """Everything a miner needs that is not the engine or the transports."""

    params: NetworkParams
    keypair: HybridKeypair
    relay_url: str = "http://127.0.0.1:8646"
    relay_fallbacks: tuple[str, ...] = ()
    """Further relay endpoints to try when :attr:`relay_url` stops answering.

    Order matters: the first endpoint is the operator's choice and is probed
    first. A 4xx answer never moves to a fallback (the request itself was
    rejected); only a dead or 5xx relay does.
    """
    node_url: str | None = None
    nodes_per_move: int = 200_000
    depth: int | None = None
    max_games_per_epoch: int = 1
    variant: str = "standard"
    """The variant this miner registered for; it refuses other matches."""
    variants: Mapping[str, VariantParams] | None = None
    """Chain-registered tokens this miner may play, keyed by variant name.

    ``None`` means only the network's built-in variants. A miner that registered
    for a token must be given its :class:`~sccp.config.VariantParams`, because
    the token's ruleset, minimum plies and clock live in chain state, not in the
    static network config.
    """
    nonce_secret: str | None = None
    """The 32-byte hex nonce that availability commitments are built from.

    When set, the miner submits its own availability and reveal transactions
    every epoch (:class:`~sccp.miner.epoch_pipeline.EpochPipeline`), so it stays
    on the roster without an operator running ``sccp wallet availability`` by
    hand. When ``None`` the operator drives those transactions.
    """

    resign_after_plies: int | None = None
    """Resign, on our turn, once an active game reaches this many plies.

    Off by default. Two engines of comparable strength shuffle into a draw, and
    a draw has no winner, so it yields no proof and the epoch pipeline's
    availability/reveal transactions are the only work left. Resigning is a
    consensus-valid decisive result (``Termination.RESIGNATION``) that both
    seats can co-sign and the winner can prove, so an operator can bound game
    length instead of waiting for the board to become decisive. The testnet
    stack sets it to 60 plies, mirroring the devnet's own policy.
    """

    witness_keys: tuple[tuple[str, str], ...] = ()
    """Trusted clock witnesses as ``(address, public_key_hex)`` pairs.

    The miner uses them to verify the relay's receipts before it builds a
    timeout claim. With no ``witness_keys`` the relay's attestations cannot be
    checked locally and the claim is refused rather than guessed at.
    """

    witness_urls: tuple[str, ...] = ()
    """Independent clock witnesses to fall back on for a claim's evidence.

    Each entry is the base URL of a ``sccp witness run`` service. When the
    relay has no checkpoint for a flagged match -- it restarted without a store,
    or it never had a witness key -- the miner asks these witnesses for their
    own signed bundle instead of giving up the claim. The bundle is verified
    against ``witness_keys`` exactly like the relay's, so a witness can only
    help by producing evidence the protocol accepts.
    """

    move_delay_seconds: float = 0.0
    """Seconds to wait before searching on our turn.

    Zero is the honest miner. A positive value is a deployment role: a seat that
    spends its own clock slowly enough to be flagged, which is the only way to
    produce the flag receipts a ``timeout_claim`` needs. The relay is
    authoritative for time, so the delay cannot buy the seat anything.
    """

    submit_timeout_claims: bool = True
    """Submit a ``timeout_claim`` when this miner wins on time.

    On by default. The claim still needs ``node_url`` (the node that receives
    the transaction) and at least one trusted :attr:`witness_keys` entry, because
    a claim whose flag receipt cannot be verified locally is never built. Set
    this to ``False`` for an observation-only miner that should keep claims in
    memory instead of spending its bond.
    """

    @classmethod
    def for_network(
        cls,
        network: str | NetworkParams,
        keypair: HybridKeypair,
        *,
        relay_url: str = "http://127.0.0.1:8646",
        relay_fallbacks: Sequence[str] = (),
        node_url: str | None = None,
        nodes_per_move: int = 200_000,
        depth: int | None = None,
        max_games_per_epoch: int = 1,
        nonce_secret: str | None = None,
        witness_keys: Sequence[tuple[str, str]] = (),
        witness_urls: Sequence[str] = (),
        resign_after_plies: int | None = None,
        variant: str = "standard",
        variants: Mapping[str, VariantParams] | None = None,
        move_delay_seconds: float = 0.0,
        submit_timeout_claims: bool = True,
    ) -> MinerConfig:
        """Build a config from a network id and a wallet keypair."""
        params = get_network(network)
        if variants is None or variant not in variants:
            params.variant(variant)
        return cls(
            params=params,
            keypair=keypair,
            relay_url=relay_url,
            relay_fallbacks=tuple(relay_fallbacks),
            node_url=node_url,
            nodes_per_move=nodes_per_move,
            depth=depth,
            max_games_per_epoch=max_games_per_epoch,
            variant=variant,
            variants=variants,
            nonce_secret=nonce_secret,
            resign_after_plies=resign_after_plies,
            witness_keys=tuple(witness_keys),
            witness_urls=tuple(witness_urls),
            move_delay_seconds=move_delay_seconds,
            submit_timeout_claims=submit_timeout_claims,
        )

    @property
    def network(self) -> str:
        """The network id this miner plays on."""
        return self.params.network_id

    @property
    def address(self) -> str:
        """The miner's address (its identity towards the relay)."""
        return encode_address(self.keypair.public_key_bytes, self.params)

    @property
    def witness_key_map(self) -> dict[str, str]:
        """Trusted witness public keys, keyed by address."""
        return dict(self.witness_keys)

    @property
    def limit(self) -> chess.engine.Limit:
        """The search limit handed to the engine."""
        if self.depth is not None:
            return chess.engine.Limit(depth=self.depth)
        return chess.engine.Limit(nodes=self.nodes_per_move)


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
            if "404" in str(exc):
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


@dataclass(slots=True)
class MatchState:
    """Everything the miner knows about one live match."""

    match_id: str
    seat: Color
    certificate: MatchCertificate
    board: chess.Board
    san_moves: list[str]
    clock: MatchClock | None = None
    signed_moves: list[MoveMessage] = field(default_factory=list)
    receipts: list[MoveReceipt] = field(default_factory=list)
    relay_flag: FlagReceipt | None = None
    result_signed: bool = False
    finished: bool = False
    refused: bool = False

    @property
    def opponent_seat(self) -> Color:
        """The other seat's colour."""
        return "black" if self.seat == "white" else "white"

    @property
    def opponent(self) -> str:
        """The other seat's address."""
        return self.certificate.black if self.seat == "white" else self.certificate.white

    @property
    def opening_plies(self) -> int:
        """How many SAN entries are the certified opening prefix."""
        return len(self.certificate.opening.moves)


@dataclass(frozen=True, slots=True)
class MinerTick:
    """What one polling round of the miner did."""

    observed: int = 0
    joined: tuple[str, ...] = ()
    moves: tuple[str, ...] = ()
    results: tuple[str, ...] = ()
    proofs: tuple[str, ...] = ()
    claims: tuple[str, ...] = ()
    claim_submissions: tuple[TimeoutClaimAction, ...] = ()
    """Timeout claims newly submitted or confirmed on chain this tick."""
    resignations: tuple[str, ...] = ()
    refusals: tuple[str, ...] = ()
    pipeline: tuple[PipelineAction, ...] = ()
    """Availability/reveal transactions the miner submitted this tick."""


@dataclass(slots=True)
class ReceiptBook:
    """Witness-signed clock receipts, one per post-opening ply."""

    receipts: dict[int, MoveReceipt] = field(default_factory=dict)

    def add(self, receipt: MoveReceipt) -> None:
        """Record one receipt, rejecting a conflicting duplicate."""
        existing = self.receipts.get(receipt.ply)
        if existing is not None and existing != receipt:
            raise MinerError(f"two different receipts for ply {receipt.ply}")
        self.receipts[receipt.ply] = receipt

    def ordered(self) -> tuple[MoveReceipt, ...]:
        """Receipts in ply order."""
        return tuple(self.receipts[ply] for ply in sorted(self.receipts))


class EngineMiner:
    """A miner that plays assigned matches, signs what it can prove, and stops.

    The object is deliberately synchronous and single-threaded: one call to
    :meth:`run_once` performs at most one relay-visible action per match, so a
    caller (the CLI loop, the devnet, or a test) controls pacing and can inject
    a fake clock.
    """

    def __init__(
        self,
        config: MinerConfig,
        *,
        engine: Engine,
        relay: RelayClient | RelayPool | None = None,
        node: NodeClient | None = None,
        clock_ms: Callable[[], int] = monotonic_ms,
        pipeline: EpochPipeline | None = None,
    ) -> None:
        require_pq()
        self.config = config
        self.engine = engine
        self.relay: RelayClient | RelayPool = (
            relay if relay is not None else RelayPool((config.relay_url, *config.relay_fallbacks))
        )
        if node is not None:
            self.node: NodeClient | None = node
        elif config.node_url is not None:
            self.node = NodeClient(config.node_url)
        else:
            self.node = None
        if pipeline is not None:
            self.pipeline: EpochPipeline | None = pipeline
        elif self.node is not None:
            self.pipeline = EpochPipeline(
                config.params,
                config.keypair,
                self.node,
                nonce_secret=config.nonce_secret,
                max_games=config.max_games_per_epoch,
            )
        else:
            self.pipeline = None
        self.clock_ms = clock_ms
        self.variants: dict[str, VariantParams] = {
            item.name: item for item in config.params.variants
        }
        if config.variants is not None:
            self.variants.update(config.variants)
        self.matches: dict[str, MatchState] = {}
        self.transcripts: dict[str, Transcript] = {}
        self.proofs: dict[str, WinProof] = {}
        self.pending_proofs: dict[str, WinProof] = {}
        self.claims: dict[str, TimeoutClaim] = {}
        self.pending_claims: dict[str, TimeoutClaim] = {}
        """Claims waiting for inclusion; the pipeline re-checks them every tick."""
        self.claim_ids: dict[str, str] = {}
        """``match_id -> txid`` for the claim this process last submitted."""
        self.books: dict[str, ReceiptBook] = {}
        self._witness_clients: dict[str, RelayClient] = {}
        self.refusals: list[str] = []
        self._last_finality_attestation: tuple[int, str] | None = None
        """The checkpoint this process last signed, so one poll does not resign it."""

    # -- identity and wallet plans -----------------------------------------

    @property
    def address(self) -> str:
        """The miner's address on its network."""
        return self.config.address

    def plan_register(
        self,
        state: State,
        *,
        engine: str | None = None,
    ) -> Transaction:
        """A signed registration transaction for ``state``'s next nonce."""
        service = WalletService(self.config.params, state)
        return service.build_register(
            self.config.keypair,
            engine=engine or self.engine.fingerprint,
        )

    def plan_availability(
        self,
        state: State,
        *,
        nonce_secret: str,
        max_games: int | None = None,
    ) -> Transaction:
        """A signed availability commitment for the target epoch."""
        service = WalletService(self.config.params, state)
        return service.build_availability(
            self.config.keypair,
            nonce_secret=nonce_secret,
            max_games=max_games or self.config.max_games_per_epoch,
        )

    def plan_reveal(self, state: State, *, nonce_secret: str) -> Transaction:
        """A signed reveal matching the availability commitment."""
        service = WalletService(self.config.params, state)
        return service.build_reveal(self.config.keypair, nonce_secret)

    # -- receipt bookkeeping ------------------------------------------------

    def record_receipt(self, receipt: MoveReceipt) -> None:
        """Store a receipt the miner received from a witness."""
        book = self.books.setdefault(receipt.match_id, ReceiptBook())
        book.add(receipt)

    def receipts_for(self, match_id: str) -> tuple[MoveReceipt, ...]:
        """The witness receipts stored for ``match_id``."""
        book = self.books.get(match_id)
        return () if book is None else book.ordered()

    def _witness_bundle(self, match_id: str) -> ClockBundle | None:
        """Ask each configured witness for its own signed evidence bundle.

        A witness serves the relay's own path (``/v1/matches/{id}/receipts``)
        with receipts and a checkpoint it signed itself, so the miner can settle
        a timeout even when the relay cannot produce one. Nothing here is
        trusted: :meth:`build_timeout_claim` verifies the bundle against
        ``witness_keys`` before the claim is signed.
        """
        for url in self.config.witness_urls:
            client = self._witness_clients.get(url)
            if client is None:
                client = RelayClient(url)
                self._witness_clients[url] = client
            try:
                bundle = client.receipts(match_id)
            except RelayError as exc:
                self._refuse(f"{match_id}: witness {url} did not answer: {exc}")
                continue
            if bundle is not None and bundle.flag is not None and bundle.checkpoint is not None:
                return bundle
            self._refuse(f"{match_id}: witness {url} has no complete bundle yet")
        return None

    def _refuse(self, reason: str) -> None:
        """Record why the miner declined to act, logging the first of each reason.

        The miner polls once a second, so a reason that keeps repeating would
        fill the log; the first of each distinct reason is still the answer to
        "why is this seat not playing". That line is what this loop was missing:
        a refused availability submission froze the testnet while every miner
        looked healthy, because a refusal was recorded and never surfaced.
        """
        if reason not in self.refusals:
            self.refusals.append(reason)
            logger.warning("miner refused: %s", reason)

    def _attest_finality(self) -> None:
        """Sign and submit the node's pending epoch-boundary checkpoint.

        The node decides which checkpoint is current and verifies the signature
        against the roster that existed there. This loop only has to notice a
        new ``(height, block_hash)`` and sign it once; a duplicate submission is
        idempotent, but avoiding one saves a 3.3 KiB hybrid signature every poll.
        """
        if self.node is None:
            return
        finality_query = getattr(self.node, "finality", None)
        submit = getattr(self.node, "submit_finality_attestation", None)
        if finality_query is None or submit is None:
            return
        try:
            document = finality_query()
        except RelayError as exc:
            self._refuse(f"finality: {exc}")
            return
        checkpoint = document.get("checkpoint")
        if not isinstance(checkpoint, Mapping):
            return
        height = checkpoint.get("height")
        block_hash = checkpoint.get("block_hash")
        if not isinstance(height, int) or isinstance(height, bool):
            return
        if not isinstance(block_hash, str):
            return
        marker = (height, block_hash)
        if marker == self._last_finality_attestation:
            return
        try:
            attestation = sign_attestation(
                self.config.keypair,
                network=self.config.network,
                height=height,
                block_hash=block_hash,
                signer=self.address,
            )
            submit(attestation)
        except RelayError as exc:
            self._refuse(f"finality: {exc}")
            return
        self._last_finality_attestation = marker

    # -- the polling loop ---------------------------------------------------

    def _poll_matches(self) -> list[MatchView]:
        """The relay's open matches, plus known matches that have just closed.

        Polling only ``pending`` and ``active`` keeps a relay with thousands of
        finished games from serializing all of them on every miner tick. A match
        this miner already knows is followed up by id once it leaves that list,
        so its result is still co-signed and its timeout claim still built.
        """
        try:
            listed = self.relay.matches(status=OPEN_MATCH_STATUSES)
        except TypeError as exc:
            # A third-party relay client predating the status filter.
            if "status" not in str(exc):
                raise
            listed = self.relay.matches()
        views = list(listed)
        seen = {view.matchup.match_id for view in views}
        for match_id, state in self.matches.items():
            if match_id in seen or state.finished or state.refused:
                continue
            try:
                follow_up = self.relay.match(match_id)
            except RelayError as exc:
                if "404" in str(exc):
                    self._refuse(f"{match_id}: {exc}")
                    state.refused = True
                continue
            if follow_up.status == "abandoned":
                state.refused = True
                continue
            views.append(follow_up)
        return views

    def run_once(self) -> MinerTick:
        """Poll the relay once and act on every match this miner owns."""
        before = len(self.refusals)
        self._attest_finality()
        submitted: list[PipelineAction] = []
        if self.pipeline is not None:
            try:
                submitted = list(self.pipeline.step())
            except (EpochPipelineError, RelayError) as exc:
                self._refuse(f"epoch pipeline: {exc}")
        try:
            views = self._poll_matches()
        except RelayError as exc:
            self._refuse(f"relay unavailable: {exc}")
            return MinerTick(
                refusals=tuple(self.refusals[before:]),
                pipeline=tuple(submitted),
            )
        observed = 0
        joined: list[str] = []
        moves: list[str] = []
        results: list[str] = []
        proofs: list[str] = []
        claims: list[str] = []
        claim_submissions: list[TimeoutClaimAction] = []
        resignations: list[str] = []
        for view in views:
            matchup = view.matchup
            if self.address not in (matchup.white, matchup.black):
                continue  # never play a match we were not assigned to
            if matchup.network != self.config.network:
                self._refuse(f"{matchup.match_id}: match is on {matchup.network!r}")
                continue
            observed += 1
            try:
                processed = self._process(view)
            except (MinerError, RelayError) as exc:
                self._refuse(f"{matchup.match_id}: {exc}")
                continue
            joined += processed[0]
            moves += processed[1]
            results += processed[2]
            proofs += processed[3]
            claims += processed[4]
            resignations += processed[5]
            claim_submissions += processed[6]
        flushed_claims, flushed_proofs = self._flush_claims()
        claim_submissions += flushed_claims
        proofs += flushed_proofs
        proofs += self._flush_proofs()
        return MinerTick(
            observed=observed,
            joined=tuple(joined),
            moves=tuple(moves),
            results=tuple(results),
            proofs=tuple(proofs),
            claims=tuple(claims),
            claim_submissions=tuple(claim_submissions),
            resignations=tuple(resignations),
            refusals=tuple(self.refusals[before:]),
            pipeline=tuple(submitted),
        )

    def _process(
        self, view: MatchView
    ) -> tuple[
        list[str], list[str], list[str], list[str], list[str], list[str], list[TimeoutClaimAction]
    ]:
        matchup = view.matchup
        seat: Color = "white" if self.address == matchup.white else "black"
        state = self.matches.get(matchup.match_id)
        if state is None:
            state = self._open_match(view, seat)
        else:
            self._check_pinned(state, view)
        joined: list[str] = []
        moves = self._sync_moves(state, view)
        if view.status in ("active", "finished"):
            self._sync_receipts(state)
        if view.status == "pending" and seat not in view.certificate.start_signatures:
            self._join(state)
            joined.append(state.match_id)
            view = self.relay.match(state.match_id)
            moves += self._sync_moves(state, view)
        if state.finished or state.refused:
            return joined, moves, [], [], [], [], []
        if view.status == "abandoned":
            state.refused = True
            return joined, moves, [], [], [], [], []
        results: list[str] = []
        proofs: list[str] = []
        claims: list[str] = []
        claim_submissions: list[TimeoutClaimAction] = []
        resignations: list[str] = []
        if view.status == "finished":
            results, proofs, claims, claim_submissions = self._finish(view, state)
        elif self._resign_if_stalled(view, state):
            resignations.append(state.match_id)
        elif view.status == "active":
            moves += self._play(state)
        return joined, moves, results, proofs, claims, resignations, claim_submissions

    def _resign_if_stalled(self, view: MatchView, state: MatchState) -> bool:
        """Resign on our turn once the game passed ``resign_after_plies``.

        Only the side to move may resign, so the check is done against the
        board this miner replayed from the certificate; a game we are not to
        move in is left to the opponent. Resigning produces the resignation
        result both seats co-sign, which is what keeps a run of drawn games
        from starving the chain of proofs.
        """
        limit = self.config.resign_after_plies
        if limit is None or view.status != "active" or len(view.san_moves) < limit:
            return False
        if self._to_move(state) != state.seat:
            return False
        self.relay.resign(state.match_id, seat=self.address)
        return True

    def _ruleset_name(self, variant: str) -> str:
        """The registered ruleset that plays ``variant``.

        A built-in variant is its own ruleset. A chain-registered token names one
        (usually ``standard`` or ``chess960``), because consensus validates its
        games with that ruleset rather than with code from a transaction.
        """
        registered = self.variants.get(variant)
        if registered is None:
            return variant
        return registered.ruleset or registered.name

    def _certificate_board(self, certificate: MatchCertificate) -> chess.Board:
        """A board at the certificate's start position, before the opening."""
        registered = self.variants.get(certificate.variant)
        try:
            return board_for_variant(
                self._ruleset_name(certificate.variant),
                certificate.opening.start_fen,
                token_start_fen=registered.start_fen if registered is not None else None,
            )
        except ConfigError as exc:
            raise MinerError(f"certificate has an invalid start position: {exc}") from exc

    def _open_match(self, view: MatchView, seat: Color) -> MatchState:
        certificate = view.certificate
        if certificate.network != self.config.network:
            raise MinerError(
                f"certificate is on {certificate.network!r}, "
                f"this miner is on {self.config.network!r}"
            )
        if certificate.match_id != view.matchup.match_id:
            raise MinerError("certificate names a different match")
        if (certificate.white, certificate.black) != (
            view.matchup.white,
            view.matchup.black,
        ):
            raise MinerError("certificate seats disagree with the matchup")
        if self.address not in (certificate.white, certificate.black):
            raise MinerError(f"{self.address} is not a seat of this match")
        if certificate.variant != self.config.variant:
            raise MinerError(
                f"certificate is for {certificate.variant!r}, "
                f"this miner plays {self.config.variant!r}"
            )
        if certificate.opening.variant != certificate.variant:
            raise MinerError("certificate opening is for another variant")
        board = self._certificate_board(certificate)
        opening = list(certificate.opening.moves)
        for san in opening:
            try:
                board.push_san(san)
            except ValueError as exc:
                raise MinerError(f"certified opening {san!r} is illegal: {exc}") from exc
        if list(view.san_moves[: len(opening)]) != opening:
            raise MinerError("match does not start with the certified opening")
        state = MatchState(
            match_id=certificate.match_id,
            seat=seat,
            certificate=certificate,
            board=board,
            san_moves=list(opening),
        )
        self.matches[certificate.match_id] = state
        return state

    @staticmethod
    def _certificate_body(certificate: MatchCertificate) -> dict[str, object]:
        """The immutable certificate content, without join signatures."""
        return certificate.model_dump(mode="json", exclude={"start_signatures"})

    @classmethod
    def _check_pinned(cls, state: MatchState, view: MatchView) -> None:
        if cls._certificate_body(state.certificate) != cls._certificate_body(view.certificate):
            state.refused = True
            raise MinerError("relay changed the certificate of an open match")
        # The relay fills in the other seat's join signature after this miner
        # joined. Keep the pinned copy current so a timeout claim carries both
        # start signatures, which is what the chain verifies.
        state.certificate = view.certificate

    def _sync_moves(self, state: MatchState, view: MatchView) -> list[str]:
        opening = list(state.certificate.opening.moves)
        moves = list(view.san_moves)
        if moves[: len(opening)] != opening:
            raise MinerError("relay changed the certified opening")
        if len(moves) < len(state.san_moves):
            if state.san_moves[: len(moves)] != moves:
                raise MinerError("relay rewrote moves this miner already played")
            # The relay's list is a strict prefix of ours: it forgot the tail,
            # which is what a restart with a wiped store looks like. A restarted
            # relay re-opens the deterministic schedule as a fresh session, and
            # the relay is authoritative for both the SAN list and the clock, so
            # re-base instead of refusing a match that can still be played. The
            # replay starts from the certified opening; nothing already played
            # is signed twice, because the relay no longer holds those plies.
            self._rebase(state, moves)
            return []
        if moves[: len(state.san_moves)] != state.san_moves:
            raise MinerError("relay rewrote moves this miner already played")
        actions: list[str] = []
        for san in moves[len(state.san_moves) :]:
            self._apply_remote(state, san)
            actions.append(f"{state.match_id}:{san}")
        return actions

    def _rebase(self, state: MatchState, moves: list[str]) -> None:
        """Replay ``moves`` from the certified opening after a relay reset.

        The local clock mirror and the receipts belong to the session the relay
        forgot, so they are dropped: the next :meth:`_play` starts a fresh clock
        from the certificate exactly as it would for a newly opened match.
        """
        board = self._certificate_board(state.certificate)
        for san in moves:
            try:
                board.push_san(san)
            except ValueError as exc:
                raise MinerError(f"relay move {san!r} is illegal: {exc}") from exc
        state.board = board
        state.san_moves = list(moves)
        state.clock = None
        state.signed_moves = []
        state.receipts = []
        state.relay_flag = None
        self.books.pop(state.match_id, None)

    def _sync_receipts(self, state: MatchState) -> None:
        """Pull the relay's signed receipts into the local receipt book.

        A relay that does not run timed sessions has no receipts endpoint and
        returns ``None``; the miner then keeps its own local records. A relay
        that changes a receipt it already published for the same ply is
        equivocating, and the conflict is fatal for the match.
        """
        bundle = self.relay.receipts(state.match_id)
        if bundle is None:
            return
        if bundle.match_id != state.match_id:
            raise MinerError("relay returned a clock bundle for another match")
        for receipt in bundle.receipts:
            if receipt.ply < state.opening_plies:
                raise MinerError(f"relay receipt covers opening ply {receipt.ply}")
            self.record_receipt(receipt)
        if bundle.flag is not None:
            state.relay_flag = bundle.flag

    def _join(self, state: MatchState) -> None:
        signature = hybrid_sign_domain(
            self.config.keypair,
            Domain.CERTIFICATE,
            certificate_payload(state.certificate),
        ).hex()
        view = self.relay.join(
            state.match_id,
            seat=self.address,
            public_key=self.config.keypair.public_key_hex,
            signature=signature,
        )
        if self._certificate_body(view.certificate) == self._certificate_body(state.certificate):
            # The relay fills in join signatures; keep the pinned copy current
            # so the immutability check keeps comparing like with like.
            state.certificate = view.certificate

    # -- clock and board bookkeeping ---------------------------------------

    @staticmethod
    def _to_move(state: MatchState) -> Color:
        return "white" if state.board.turn == chess.WHITE else "black"

    def _start_clock(self, state: MatchState) -> None:
        clock = MatchClock.start(
            state.certificate.time_control,
            now_ms=self.clock_ms(),
            lag_grace_ms=self.config.params.lag_grace_ms,
            ply=len(state.san_moves),
        )
        clock.turn = self._to_move(state)
        state.clock = clock

    def _apply_remote(self, state: MatchState, san: str) -> None:
        """Replay one move the relay reports as played by either seat."""
        now = self.clock_ms()
        if state.clock is None:
            self._start_clock(state)
        assert state.clock is not None
        if state.clock.turn != self._to_move(state):
            raise MinerError(
                f"clock says {state.clock.turn} is to move, the board says {self._to_move(state)}"
            )
        try:
            state.clock.apply_move(now)
        except ClockError as exc:
            raise MinerError(f"relay accepted a late move: {exc}") from exc
        try:
            state.board.push_san(san)
        except ValueError as exc:
            raise MinerError(f"relay reported an illegal SAN {san!r}: {exc}") from exc
        state.san_moves.append(san)
        state.receipts.append(self._local_receipt(state, san, now))

    def _apply_local(self, state: MatchState, san: str, now: int) -> None:
        """Record a move this miner just sent successfully."""
        assert state.clock is not None
        try:
            state.clock.apply_move(now)
        except ClockError as exc:  # pragma: no cover - guarded by _play
            raise MinerError(f"own move overstepped the clock: {exc}") from exc
        state.board.push_san(san)
        state.san_moves.append(san)
        state.receipts.append(self._local_receipt(state, san, now))

    def _local_receipt(self, state: MatchState, san: str, now: int) -> MoveReceipt:
        assert state.clock is not None
        snapshot = state.clock.snapshot(now)
        return MoveReceipt(
            match_id=state.match_id,
            ply=len(state.san_moves) - 1,
            seat=self._mover_address(state),
            san=san,
            received_at_ms=now,
            white_ms=snapshot["white"],
            black_ms=snapshot["black"],
        )

    @staticmethod
    def _mover_address(state: MatchState) -> str:
        mover: Color = "white" if state.board.turn == chess.BLACK else "black"
        return state.certificate.white if mover == "white" else state.certificate.black

    # -- playing and finishing ---------------------------------------------

    def _play(self, state: MatchState) -> list[str]:
        if state.clock is None:
            self._start_clock(state)
        assert state.clock is not None
        now = self.clock_ms()
        if state.clock.flag(now) is not None:
            self._refuse(f"{state.match_id}: clock reached zero; a clock claim is required")
            return []
        if self._to_move(state) != state.seat:
            return []
        if state.board.is_game_over():
            self._refuse(f"{state.match_id}: board is over but the relay has no result")
            return []
        if self.config.move_delay_seconds > 0:
            # A deployment role, not a shortcut: the relay owns the clock and
            # has already charged this seat for the wait. See
            # ``MinerConfig.move_delay_seconds``.
            time.sleep(self.config.move_delay_seconds)
            now = self.clock_ms()
            if state.clock.flag(now) is not None:
                self._refuse(f"{state.match_id}: the delay used up our clock")
                return []
        move = self.engine.choose_move(state.board, self.config.limit)
        if not state.board.is_legal(move):
            raise MinerError(f"engine returned the illegal move {move.uci()}")
        san = state.board.san(move)
        remaining = state.clock.current_remaining_ms(now)
        signed = sign_move(
            MoveMessage(
                network=self.config.network,
                match_id=state.match_id,
                seat=self.address,
                ply=state.board.ply(),
                san=san,
                clock_ms=remaining,
                signature=EMPTY_SIGNATURE,
            ),
            self.config.keypair.ed25519,
        )
        self.relay.move(
            state.match_id,
            seat=self.address,
            san=san,
            network=self.config.network,
            ply=signed.ply,
            clock_ms=remaining,
            signature=signed.signature,
        )
        state.signed_moves.append(signed)
        self._apply_local(state, san, now)
        return [f"{state.match_id}:{san}"]

    def _finish(
        self, view: MatchView, state: MatchState
    ) -> tuple[list[str], list[str], list[str], list[TimeoutClaimAction]]:
        result = view.result
        if result is None:
            state.refused = True
            raise MinerError("finished match has no result")
        if result.termination == "time_forfeit":
            return self._settle_flag(view, state)
        reproducible, reason = self._reproducible(view, state)
        if not reproducible:
            state.refused = True
            raise MinerError(f"refusing to sign an unreproducible result: {reason}")
        actions: list[str] = []
        proofs: list[str] = []
        if state.seat not in result.result_signatures:
            signed = sign_result(result, state.certificate, state.seat, self.config.keypair)
            updated = self.relay.result(
                state.match_id,
                seat=self.address,
                signature=signed.result_signatures[state.seat],
            )
            state.result_signed = True
            actions.append(f"{state.match_id}:result")
            if updated.result is None or len(updated.result.result_signatures) < 2:
                # Our co-signature is on the relay, but the transcript only
                # exists once both seats signed; finish on a later poll.
                return actions, proofs, [], []
        transcript = self.relay.transcript(state.match_id)
        if transcript.result.game_hash != result.game_hash:
            state.refused = True
            raise MinerError("relay transcript disagrees with the result")
        self.transcripts[state.match_id] = transcript
        state.finished = True
        if self._winner_seat(result.result) == state.seat:
            proof = proof_from_transcript(
                transcript, params=self.config.params, variants=self.variants
            )
            self.proofs[proof.proof_id] = proof
            proofs.append(proof.proof_id)
            self._announce_proof(proof)
        return actions, proofs, [], []

    def _settle_flag(
        self, view: MatchView, state: MatchState
    ) -> tuple[list[str], list[str], list[str], list[TimeoutClaimAction]]:
        """Handle a match the relay ended on time.

        A flagged game is never co-signed: the losing seat simply stops
        answering, so the settlement is a ``timeout_claim`` backed by the
        relay's receipts. The winner assembles and locally verifies that claim;
        the loser records the loss and signs nothing.
        """
        winner = self._winner_seat(view.result.result if view.result else "1/2-1/2")
        if winner != state.seat:
            state.finished = True
            if state.relay_flag is None:
                self._refuse(
                    f"{state.match_id}: lost on time without a flag receipt "
                    "(no on-chain claim is possible)"
                )
            return [], [], [], []
        bundle = self.relay.receipts(state.match_id)
        if bundle is None or bundle.flag is None or bundle.checkpoint is None:
            bundle = self._witness_bundle(state.match_id)
        if bundle is None or bundle.flag is None:
            state.refused = True
            raise MinerError("the match was flagged but no witness has a complete bundle")
        state.relay_flag = bundle.flag
        state.finished = True
        claim = self.build_timeout_claim(view, bundle=bundle)
        if claim is None:
            return [], [], [], []
        submissions: list[TimeoutClaimAction] = []
        if self.config.submit_timeout_claims and self.pipeline is not None:
            action = self._submit_timeout_claim(claim)
            if action is not None:
                submissions.append(action)
            # Keep the claim even when the first submit failed: _flush_claims
            # retries it on later ticks, then builds the proof once the node
            # reports it in a block.
            self.pending_claims[state.match_id] = claim
        return [f"{state.match_id}:claim"], [], [state.match_id], submissions

    @staticmethod
    def _winner_seat(result: ResultValue) -> Color | None:
        if result == "1-0":
            return "white"
        if result == "0-1":
            return "black"
        return None

    def _reproducible(self, view: MatchView, state: MatchState) -> tuple[bool, str]:
        """Whether this miner can rebuild the claimed result from its own board."""
        result = view.result
        certificate = state.certificate
        if result is None:
            return False, "no result"
        if result.match_id != certificate.match_id or result.network != certificate.network:
            return False, "result belongs to another match or network"
        if result.plies != len(view.san_moves):
            return False, f"result claims {result.plies} plies, the relay has {len(view.san_moves)}"
        board = state.board.copy()
        if result.termination == "checkmate":
            if not board.is_checkmate():
                return False, "the board is not checkmate"
            expected: ResultValue = "0-1" if board.turn == chess.WHITE else "1-0"
            if result.result != expected:
                return False, "the checkmate result disagrees with the board"
        elif result.termination == "draw":
            if result.result != "1/2-1/2":
                return False, "a draw must be scored 1/2-1/2"
            if not board.is_game_over():
                return False, "the board is still in progress"
        elif result.termination == "time_forfeit":
            return False, "time forfeits need verified clock evidence"
        return True, ""

    # -- proof announcement --------------------------------------------------

    def _announce_proof(self, proof: WinProof) -> bool:
        """Tell the node about ``proof``, queueing it when it is too early.

        A game usually ends inside its own epoch, and a proof only becomes
        admissible once that epoch has ended (PROTOCOL.md section 12). The node
        refuses an early proof, so announcing it once and forgetting would drop
        it: the epoch would then never close, because only proofs close epochs.
        Queued proofs are re-announced on later polls until the node takes them
        or their claim window has closed.
        """
        if self.node is None:
            return False
        try:
            self.node.announce_proof(proof)
        except RelayError as exc:
            message = str(exc)
            if "claim window" in message or "already" in message:
                # Settled elsewhere, or too late to ever settle: stop retrying.
                self.pending_proofs.pop(proof.proof_id, None)
                return "already" in message
            self.pending_proofs[proof.proof_id] = proof
            return False
        self.pending_proofs.pop(proof.proof_id, None)
        return True

    def _flush_proofs(self) -> list[str]:
        """Re-announce queued proofs and return the ids the node accepted."""
        accepted: list[str] = []
        for proof_id, proof in list(self.pending_proofs.items()):
            if self._announce_proof(proof):
                accepted.append(proof_id)
        return accepted

    # -- timeout claims -----------------------------------------------------

    def build_timeout_claim(
        self,
        view: MatchView,
        *,
        witnesses: Sequence[tuple[str, HybridKeypair]] = (),
        bundle: ClockBundle | None = None,
    ) -> TimeoutClaim | None:
        """Assemble a timeout claim, or refuse when the evidence is incomplete.

        ``bundle`` is the relay's clock bundle: when present the claim carries
        the relay's witness-signed receipts and flag receipt verbatim, which is
        the path a timed relay enables. Without it the miner derives the flag
        from its own clock state and signs the receipt with ``witnesses``.
        """
        state = self.matches.get(view.matchup.match_id)
        if state is None:
            self._refuse(f"{view.matchup.match_id}: no local state for a timeout claim")
            return None
        plies = len(state.san_moves)
        if plies <= state.opening_plies:
            self._refuse(f"{state.match_id}: a flag before any post-opening move is a no-show")
            return None
        if not state.signed_moves:
            self._refuse(f"{state.match_id}: no signed move to attach to the claim")
            return None
        last = state.signed_moves[-1]
        if last.ply != plies - 1:
            self._refuse(f"{state.match_id}: the last signed move is not ply {plies - 1}")
            return None
        expected = list(range(state.opening_plies, plies))
        flagged: Color
        if bundle is not None:
            if bundle.match_id != state.match_id:
                self._refuse(f"{state.match_id}: the relay bundle is for another match")
                return None
            final = bundle.flag
            if final is None:
                self._refuse(f"{state.match_id}: the relay has no flag receipt")
                return None
            receipts = bundle.receipts
            flagged = "white" if final.seat == state.certificate.white else "black"
        else:
            if state.clock is None:
                self._refuse(f"{state.match_id}: no clock has started")
                return None
            now = self.clock_ms()
            flagged_now = state.clock.flag(now)
            if flagged_now is None:
                return None
            if flagged_now == state.seat:
                self._refuse(f"{state.match_id}: our own clock is the one that ran out")
                return None
            flagged = flagged_now
            book = self.books.get(state.match_id)
            receipts = () if book is None else book.ordered()
            snapshot = state.clock.snapshot(now)
            final = FlagReceipt(
                match_id=state.match_id,
                ply=plies,
                seat=state.opponent,
                received_at_ms=now,
                white_ms=0 if flagged == "white" else snapshot["white"],
                black_ms=0 if flagged == "black" else snapshot["black"],
            )
            for _, keypair in witnesses:
                signed = sign_receipt(final, keypair.ed25519, network=self.config.network)
                if not isinstance(signed, FlagReceipt):  # pragma: no cover - inputs are flags
                    raise MinerError("sign_receipt returned the wrong receipt kind")
                final = signed
        if [receipt.ply for receipt in receipts] != expected:
            self._refuse(f"{state.match_id}: witness receipts do not cover every post-opening move")
            return None
        try:
            if bundle is not None and bundle.checkpoint is not None:
                evidence = ClockEvidence(
                    time_control=state.certificate.time_control,
                    final=final,
                    receipts=clock_window(receipts),
                    checkpoint=bundle.checkpoint,
                )
            else:
                evidence = build_clock_evidence(
                    network=self.config.network,
                    time_control=state.certificate.time_control,
                    receipts=receipts,
                    final=final,
                    signers=witnesses,
                )
        except (ClockError, ValueError) as exc:
            self._refuse(f"{state.match_id}: cannot build clock evidence: {exc}")
            return None
        result = flag_result(state.board, flagged=flagged)
        if result == "1/2-1/2":
            self._refuse(f"{state.match_id}: a flag with insufficient material is a draw")
            return None
        if self._winner_seat(result) != state.seat:
            self._refuse(f"{state.match_id}: the flag does not win the game for us")
            return None
        claim = TimeoutClaim(
            network=self.config.network,
            match_id=state.match_id,
            certificate=state.certificate,
            last_move=SignedMove.model_validate(last.model_dump(mode="json", exclude={"clock_ms"})),
            clock_evidence=evidence,
        )
        public_keys = self.config.witness_key_map
        public_keys.update({address: keypair.public_key_hex for address, keypair in witnesses})
        variant_params = self.variants.get(state.certificate.variant)
        if variant_params is None:
            self._refuse(
                f"{state.match_id}: no parameters for variant {state.certificate.variant!r}"
            )
            return None
        try:
            verify_clock_evidence(
                evidence,
                certificate=state.certificate,
                san_moves=view.san_moves,
                result=result,
                winner_seat=state.seat,
                public_keys=public_keys,
                quorum=self.config.params.clock_witness_quorum,
                max_plies=self.config.params.max_plies,
                lag_grace_ms=self.config.params.lag_grace_ms,
                expected_time_control=time_control_for(variant_params),
            )
        except (ClockError, ConfigError) as exc:
            self._refuse(f"{state.match_id}: clock evidence does not verify: {exc}")
            return None
        self.claims[state.match_id] = claim
        return claim

    def _submit_timeout_claim(self, claim: TimeoutClaim) -> TimeoutClaimAction | None:
        """Submit ``claim`` through the shared transaction pipeline."""
        if self.pipeline is None:
            return None
        try:
            action = self.pipeline.submit_timeout_claim(claim)
        except (EpochPipelineError, RelayError) as exc:
            self._refuse(f"{claim.match_id}: cannot submit timeout claim: {exc}")
            return None
        self.claim_ids[claim.match_id] = action.txid
        return action

    def _flush_claims(self) -> tuple[list[TimeoutClaimAction], list[str]]:
        """Retry pending claims and build the proof once one is in a block.

        A claim only finalises when a ``time_forfeit`` proof references its txid.
        The proof is therefore built here, not when the claim is first submitted:
        if the node drops the claim and the pipeline rebuilds it with a new nonce,
        its txid changes and the proof must reference the transaction that really
        landed.
        """
        submissions: list[TimeoutClaimAction] = []
        proofs: list[str] = []
        for match_id, claim in list(self.pending_claims.items()):
            previous = self.claim_ids.get(match_id)
            action = self._submit_timeout_claim(claim)
            if action is None:
                continue
            if action.txid != previous or action.included:
                submissions.append(action)
            if not action.included:
                continue
            self.pending_claims.pop(match_id, None)
            proof = self._timeout_proof(claim, action.txid)
            if proof is None:
                continue
            self.proofs[proof.proof_id] = proof
            proofs.append(proof.proof_id)
            self._announce_proof(proof)
        return submissions, proofs

    def _timeout_proof(self, claim: TimeoutClaim, claim_id: str) -> WinProof | None:
        """Build the winner-signed proof that finalises an on-chain claim."""
        state = self.matches.get(claim.match_id)
        if state is None:
            self._refuse(f"{claim.match_id}: cannot prove a claim without local match state")
            return None
        certificate = state.certificate
        if claim.last_move.seat == certificate.white:
            winner_seat: Color = "white"
            result: ResultValue = "1-0"
        else:
            winner_seat = "black"
            result = "0-1"
        try:
            pgn = render_transcript_pgn(
                certificate,
                state.board,
                result=result,
                termination="time_forfeit",
                variants=self.variants,
            )
            parsed = validate_pgn(
                pgn,
                params=self.config.params,
                expected=expected_from_certificate(certificate),
                require_win=True,
                clock_evidence=claim.clock_evidence,
                variants=self.variants,
            )
            unsigned = create_result(certificate, parsed)
            signed = sign_result(unsigned, certificate, winner_seat, self.config.keypair)
            proof = build_win_proof(
                certificate,
                pgn,
                signed.result_signatures,
                params=self.config.params,
                clock_evidence=claim.clock_evidence,
                timeout_claim_id=claim_id,
                variants=self.variants,
            )
        except (SccpError, ValueError) as exc:
            self._refuse(f"{claim.match_id}: cannot build the timeout proof: {exc}")
            return None
        return proof

    # -- lifecycle ----------------------------------------------------------

    def close(self) -> None:
        """Close the engine and both transports."""
        self.engine.close()
        self.relay.close()
        if self.node is not None:
            self.node.close()


__all__ = [
    "EMPTY_SIGNATURE",
    "RETRY_ATTEMPTS",
    "RETRY_DELAY_SECONDS",
    "EngineMiner",
    "MatchState",
    "MinerConfig",
    "MinerTick",
    "NodeClient",
    "ReceiptBook",
    "RelayClient",
    "RelayPool",
    "monotonic_ms",
]
