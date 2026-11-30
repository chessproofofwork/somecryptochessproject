"""Gossip envelopes, the peer table and pull-sync (PROTOCOL.md section 14).

Everything here is transport-agnostic on purpose. An envelope is a signed
pydantic document; the peer table is an in-memory abuse score; pull-sync walks
heights through a ``PeerClient`` protocol. The HTTP transport lives in
:mod:`sccp.node.app` (server) and :class:`sccp.node.service.HttpPeerClient`
(client), so gossip and sync are testable without sockets.

Design rules:

- The envelope is ``{network, kind, payload, sender, signature}``. The sender
  signs ``sha256(domain + 0x00 + canonical_json(...))`` in the
  ``sccp/v1/gossip`` domain, so an envelope cannot be replayed on another
  network or re-labelled as another kind.
- Objects are deduplicated by their *content* id (the block hash, the peer URL,
  the signed transaction, proof or cancel), never by anything the sender chooses.
  Where an object's own id does not cover the signature that makes it valid --
  a txid, a ``proof_id``, a ``cancel_id`` -- the gossip id hashes that signature
  in (for a proof: the whole signed object), so a forged copy cannot burn the id
  of a genuine object; see :func:`object_id_of`.
- Fanout goes to a random subset of eligible peers (default four) and never
  back to the sender.
- Failures raise the peer's abuse score; enough failures ban it for a while.
"""

from __future__ import annotations

import ipaddress
import random
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from hashlib import sha256
from typing import Protocol
from urllib.parse import urlsplit

from pydantic import Field

from sccp.bridge.orders import Cancel, cancel_id
from sccp.chain.block import block_hash
from sccp.chain.tx import txid
from sccp.crypto.address import encode_address
from sccp.crypto.keys import Keypair, sign_domain, verify_domain
from sccp.crypto.pq import HybridKeypair, ed25519_public_key
from sccp.errors import GossipError, KeyEncodingError
from sccp.protocol.models import (
    AddressText,
    Block,
    Ed25519SignatureHex,
    ProtocolModel,
    Transaction,
    WinProof,
)
from sccp.serialization import Domain, canonical_json

MAX_FANOUT = 4
"""Default number of peers an envelope is relayed to."""

MAX_PEER_FAILURES = 3
"""Consecutive failures after which a peer is banned."""

BAN_SECONDS = 300
"""How long a banned peer is ignored."""

MAX_SEEN_OBJECTS = 4096
"""Dedupe cache bound per gossip kind; the least recently seen entry goes first."""

SYNC_PAGE = 200
"""Blocks per page when a peer serves ``GET /v1/blocks`` (its own maximum)."""

MAX_SYNC_REQUESTS = 16
"""HTTP requests one pull-sync may spend, so a sync is bounded work per peer."""


MAX_PEER_IDLE_SECONDS = 3_600
"""How long a gossiped peer may go unheard from before it is forgotten."""

MAX_PEER_PER_HOST = 2
"""Untrusted table slots one host name or literal address may hold."""

MAX_PEER_PER_SUBNET = 4
"""Untrusted table slots one IPv4 /24 or IPv6 /64 may hold."""

PEER_URL_MAX_LENGTH = 256
"""Longest peer base URL this node will store."""

PEER_SCHEMES = frozenset({"http", "https"})
"""Transports a peer URL may name."""


def validate_peer_url(url: str, *, allow_private: bool = False) -> str:
    """Check that ``url`` is a peer base URL and return it normalised.

    A peer URL is fetched by this node, so it is a request the node makes on
    somebody else's behalf: the shape is restricted to ``http``/``https`` with a
    host and no credentials, query or fragment, and a literal address that is
    not globally routable (loopback, RFC 1918, link-local -- the cloud metadata
    endpoint is the one that matters -- CGNAT, multicast) is refused. Names are
    not resolved here: this is the "cannot be talked into fetching an internal
    endpoint" half of the check, and the dialer re-checks the same shape.

    ``allow_private`` is for a URL the operator named (``sccp node run --peer
    http://127.0.0.1:8645``): a local replica is a legitimate peer, an
    advertised one must be reachable from the internet. A trailing slash is
    dropped so the same peer cannot occupy two table slots.

    Raises :class:`GossipError` for anything that is not a peer base URL.
    """
    if not isinstance(url, str) or not url:
        raise GossipError("a peer url cannot be empty")
    if len(url) > PEER_URL_MAX_LENGTH:
        raise GossipError(f"peer url is longer than {PEER_URL_MAX_LENGTH} characters")
    if any(character.isspace() or not character.isprintable() for character in url):
        raise GossipError("peer url contains whitespace or control characters")
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise GossipError(f"peer url {url!r} cannot be parsed: {exc}") from exc
    if parts.scheme.lower() not in PEER_SCHEMES:
        raise GossipError(
            f"peer url {url!r} must be http or https, not {parts.scheme or 'nothing'!r}"
        )
    if not parts.hostname:
        raise GossipError(f"peer url {url!r} names no host")
    if parts.username is not None or parts.password is not None:
        raise GossipError("peer url must not carry credentials")
    if parts.query or parts.fragment:
        raise GossipError("peer url must not carry a query or a fragment")
    try:
        port = parts.port
    except ValueError as exc:
        raise GossipError(f"peer url {url!r} has a bad port: {exc}") from exc
    if port is not None and not 1 <= port <= 65_535:  # pragma: no cover - urlsplit checks
        raise GossipError(f"peer url {url!r} has a port outside 1-65535")
    if not allow_private and _private_host(parts.hostname):
        raise GossipError(
            f"peer url {url!r} points at a private address; gossip may only advertise "
            "hosts reachable from the internet"
        )
    return url.rstrip("/")


def is_private_host(host: str) -> bool:
    """Whether ``host`` is a loopback, private, link-local or otherwise local name.

    The checks cover the shapes that have historically slipped past a
    ``is_private`` test: an unspecified address (``0.0.0.0``, ``::``) is not
    global, an IPv6 zone id (``fe80::1%eth0``) is never a global unicast
    address, and an IPv4-mapped IPv6 address (``::ffff:127.0.0.1``) is judged by
    the IPv4 address it carries rather than by the IPv6 spelling.
    """
    lowered = host.lower().rstrip(".")
    if lowered == "localhost" or lowered.endswith(".localhost"):
        return True
    if "%" in lowered:
        # A scoped address or a zone id can only name a local interface, and
        # ipaddress() does not parse it: refuse it rather than fall through to
        # "it is a name".
        return True
    try:
        address = ipaddress.ip_address(lowered)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return not address.ipv4_mapped.is_global
    return not address.is_global


_private_host = is_private_host
"""Backwards-compatible private name for :func:`is_private_host`."""


def peer_bucket(url: str) -> tuple[str, str]:
    """A coarse diversity bucket for ``url``: a host limit or an IP subnet.

    Peer diversity (PROTOCOL.md section 14) starts with the table: a single
    operator should not be able to occupy it from one host name or one /24.
    A literal IPv4 address is bucketed by its /24 and a literal IPv6 address by
    its /64 block, because those are the units an operator hands out; a name is
    bucketed by itself, since resolving it here is exactly what the dialer
    refuses to do without vetting.
    """
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return ("host", host)
    if isinstance(address, ipaddress.IPv6Address):
        return ("subnet", str(ipaddress.ip_network(f"{address}/64", strict=False)))
    return ("subnet", str(ipaddress.ip_network(f"{address}/24", strict=False)))


class GossipKind(StrEnum):
    """What an envelope carries (PROTOCOL.md section 14)."""

    TRANSACTION = "transaction"
    PROOF = "proof"
    BLOCK = "block"
    PEER = "peer"
    CANCEL = "cancel"


class GossipEnvelope(ProtocolModel):
    """A signed gossip message from one identity."""

    network: str = Field(min_length=1, max_length=32)
    kind: GossipKind
    payload: dict[str, object]
    sender: AddressText
    signature: Ed25519SignatureHex


def envelope_payload(
    network: str,
    kind: GossipKind | str,
    payload: Mapping[str, object],
    sender: str,
) -> dict[str, object]:
    """The canonical, signed body of an envelope."""
    return {
        "network": network,
        "kind": str(kind),
        "payload": dict(payload),
        "sender": sender,
    }


def sign_envelope(
    keypair: Keypair | HybridKeypair,
    *,
    network: str,
    kind: GossipKind | str,
    payload: Mapping[str, object],
) -> GossipEnvelope:
    """Sign ``payload`` as ``keypair``'s address on ``network``.

    Gossip is transport authentication for messages the ledger already checks,
    so it stays on the cheap Ed25519 half of the node's key; the address it
    sends from is still the hybrid identity.
    """
    sender = encode_address(keypair.public_key_bytes, network)
    body = envelope_payload(network, kind, payload, sender)
    stream_key = keypair.ed25519 if isinstance(keypair, HybridKeypair) else keypair
    signature = sign_domain(stream_key, Domain.GOSSIP, body).hex()
    return GossipEnvelope(
        network=network,
        kind=GossipKind(kind),
        payload=dict(payload),
        sender=sender,
        signature=signature,
    )


def verify_envelope(
    envelope: GossipEnvelope,
    *,
    network: str,
    public_key: str,
) -> None:
    """Check ``envelope``'s network id and signature; raise :class:`GossipError`."""
    if envelope.network != network:
        raise GossipError(f"envelope is for network {envelope.network!r}, this node is {network!r}")
    try:
        signature = bytes.fromhex(envelope.signature)
    except ValueError as exc:
        raise GossipError(f"envelope signature is not hex: {exc}") from exc
    body = envelope_payload(envelope.network, envelope.kind, envelope.payload, envelope.sender)
    try:
        key = ed25519_public_key(public_key)
        valid = verify_domain(key, Domain.GOSSIP, body, signature)
    except (KeyEncodingError, ValueError, TypeError) as exc:
        raise GossipError(f"cannot verify envelope signature: {exc}") from exc
    if not valid:
        raise GossipError(f"envelope from {envelope.sender} has a bad signature")


def object_id_of(kind: GossipKind, payload: Mapping[str, object]) -> str:
    """The content id of a gossiped object.

    Ids are recomputed from the object itself, so a sender cannot make two
    different blocks look like one. Raises :class:`GossipError` when the
    payload is malformed or of the wrong kind.

    A dedupe id is also a *claim*: the first copy of an id that reaches a node
    is remembered, and every later envelope carrying it is dropped as a
    duplicate. So an id must only be derivable from an object this node would
    accept, or a rejected forgery becomes a way to suppress the genuine
    article at that node. ``proof_id``, ``txid`` and ``cancel_id`` do not cover
    the signature that makes the object valid, so for those kinds the id hashes
    the signature in as well.
    """
    try:
        if kind is GossipKind.TRANSACTION:
            item = Transaction.model_validate(payload.get("transaction"))
            # A transaction's txid covers the body but not its hybrid
            # signature, so a copy with a garbage signature hashes to the same
            # id: an attacker could have the node reject it and then watch the
            # genuine transaction be dropped as a duplicate. Hashing the
            # signature in means only the sender's key can mint that id.
            return sha256(bytes.fromhex(txid(item) + (item.signature or ""))).hexdigest()
        if kind is GossipKind.PROOF:
            proof = WinProof.model_validate(payload.get("proof"))
            # A proof has no single signature -- both seats sign it, in
            # ``result_signatures`` -- and ``proof_id`` is a digest of public
            # fields only (game hash, match id, winner). Anyone can recompute
            # it, so an id read from the claimed ``proof_id`` could be burnt by
            # a bogus proof. The gossip id is the digest of the whole signed
            # proof instead: it covers every field including both signatures and
            # the PGN, so altering anything yields a different id and only a
            # genuine proof can mint a genuine proof's id.
            body = canonical_json(proof.model_dump(mode="json"))
            return sha256(body).hexdigest()
        if kind is GossipKind.BLOCK:
            block = Block.model_validate(payload.get("block"))
            return block_hash(block.header)
        if kind is GossipKind.CANCEL:
            cancel = Cancel.model_validate(payload.get("cancel"))
            # The id covers the signature, not just the body. A cancel's body --
            # network, order id, maker address -- is public, so an id derived
            # from it alone could be burnt by any relayer with a forged
            # signature, and the maker's real cancel would then be dropped as a
            # duplicate. Hashing the body digest with the signature keeps that
            # power with the maker's key.
            return sha256(bytes.fromhex(cancel_id(cancel) + cancel.signature)).hexdigest()
        if kind is GossipKind.PEER:
            url = payload.get("url")
            if not isinstance(url, str) or not url:
                raise GossipError("a peer envelope needs a url")
            return url
    except ValueError as exc:
        raise GossipError(f"cannot compute the {kind} object id: {exc}") from exc
    raise GossipError(f"unknown gossip kind {kind!r}")  # pragma: no cover - enum is closed


@dataclass(slots=True)
class PeerRecord:
    """One known peer and its abuse score."""

    url: str
    address: str | None = None
    height: int = 0
    failures: int = 0
    banned_until: int = 0
    last_seen: int = 0
    trusted: bool = False
    """Nominated by the operator (``--peer``) rather than learned from gossip."""


@dataclass(slots=True)
class PeerTable:
    """A bounded table of peers, with failure-based banning and idle expiry."""

    max_peers: int = 64
    idle_seconds: int = MAX_PEER_IDLE_SECONDS
    """How long an untrusted peer survives without being heard from (0: forever)."""
    max_per_host: int = MAX_PEER_PER_HOST
    """How many untrusted slots one host name or literal address may hold."""
    max_per_subnet: int = MAX_PEER_PER_SUBNET
    """How many untrusted slots one IPv4 /24 or IPv6 /64 may hold."""
    records: dict[str, PeerRecord] = field(default_factory=dict)

    def __len__(self) -> int:
        """Number of known peers."""
        return len(self.records)

    def __contains__(self, url: object) -> bool:
        return isinstance(url, str) and url in self.records

    def get(self, url: str) -> PeerRecord | None:
        """The record for ``url``, if known."""
        return self.records.get(url)

    def add(
        self,
        url: str,
        *,
        address: str | None = None,
        height: int = 0,
        now: int = 0,
        trusted: bool = False,
    ) -> PeerRecord:
        """Add (or refresh) a peer. Refuses to grow past ``max_peers``.

        ``trusted`` marks a peer the operator named: it is exempt from the
        private-address rule and from idle expiry, and it is the only kind of
        peer gossip is relayed to. Everything else has to pass
        :func:`validate_peer_url` and may be displaced by a later arrival.

        A table with no room first forgets peers nobody has heard from for
        ``idle_seconds``; if it is still full the caller gets a
        :class:`GossipError`, which for a gossiped peer is the honest answer: an
        attacker cannot keep a slot by keeping the table full of junk.
        """
        if not url:
            raise GossipError("a peer url cannot be empty")
        url = validate_peer_url(url, allow_private=trusted)
        record = self.records.get(url)
        if record is None:
            if len(self.records) >= self.max_peers:
                self.forget_idle(now=now)
            if len(self.records) >= self.max_peers:
                raise GossipError(f"peer table is full ({self.max_peers} peers)")
            if not trusted:
                self._check_diversity(url)
            record = PeerRecord(url=url)
            self.records[url] = record
        record.trusted = record.trusted or trusted
        if address is not None:
            record.address = address
        record.height = max(record.height, height)
        record.last_seen = max(record.last_seen, now)
        return record

    def _check_diversity(self, url: str) -> None:
        """Refuse an untrusted peer that would over-fill its host or subnet.

        The table has a hard size bound; this is the *shape* bound beside it. A
        single operator that can answer a hundred gossiped names from one host
        would otherwise hold every slot, which is the eclipse this table
        exists to make expensive. Trusted peers are the operator's own choice
        and are exempt.
        """
        kind, bucket = peer_bucket(url)
        limit = self.max_per_host if kind == "host" else self.max_per_subnet
        held = sum(
            1
            for other in self.records.values()
            if not other.trusted and peer_bucket(other.url) == (kind, bucket)
        )
        if held >= limit:
            unit = "host" if kind == "host" else "subnet"
            raise GossipError(
                f"peer table already holds {held} untrusted peers from {bucket}; "
                f"the {unit} limit is {limit}"
            )

    def remove(self, url: str) -> None:
        """Forget one peer."""
        self.records.pop(url, None)

    def forget_idle(self, *, now: int) -> tuple[str, ...]:
        """Drop untrusted peers nobody has heard from for ``idle_seconds``.

        Returns the URLs removed, so a caller can log them. A trusted peer is
        never expired: the operator named it and only the operator can take it
        away.
        """
        if self.idle_seconds <= 0:
            return ()
        stale = tuple(
            url
            for url, record in self.records.items()
            if not record.trusted and self._idle(record, now=now)
        )
        for url in stale:
            del self.records[url]
        return stale

    def record_success(
        self, url: str, *, height: int | None = None, now: int = 0
    ) -> PeerRecord | None:
        """Clear accumulated failures for a responsive peer.

        ``None`` means the table has no room and every slot is held by a trusted
        peer. Recording a success must never be the thing that raises: a node
        that cannot score a peer cannot ban it either.
        """
        record = self._admit(url, now=now)
        if record is None:
            return None
        record.failures = 0
        record.banned_until = 0
        record.last_seen = max(record.last_seen, now)
        if height is not None:
            record.height = height
        return record

    def record_failure(self, url: str, *, now: int) -> PeerRecord | None:
        """Count one failure, banning the peer once ``MAX_PEER_FAILURES`` is hit."""
        record = self._admit(url, now=now)
        if record is None:
            return None
        record.failures += 1
        if record.failures >= MAX_PEER_FAILURES:
            record.banned_until = max(record.banned_until, now + BAN_SECONDS)
        return record

    def is_banned(self, url: str, *, now: int) -> bool:
        """Whether ``url`` is currently ignored."""
        record = self.records.get(url)
        return record is not None and record.banned_until > now

    def eligible(self, *, now: int) -> list[PeerRecord]:
        """Every trusted, unbanned, recently seen peer, sorted by URL.

        Only a peer the operator named is relayed to. A URL learned from gossip
        is used for pull-sync and scoring, never as a fanout target, so an
        attacker cannot make this node push traffic at a third party.
        """
        return [
            record
            for _, record in sorted(self.records.items())
            if record.trusted and record.banned_until <= now and not self._idle(record, now=now)
        ]

    def _idle(self, record: PeerRecord, *, now: int) -> bool:
        """Whether ``record`` has gone unheard from for longer than the TTL."""
        if record.trusted or self.idle_seconds <= 0:
            return False
        return record.last_seen + self.idle_seconds < now

    def _weakest(self) -> str | None:
        """The URL to evict first: untrusted, least recently seen.

        A trusted peer is never a victim, so an empty answer means every slot is
        held by one and the caller has to give up instead of dropping it.
        """
        candidates = [
            (record.last_seen, url) for url, record in self.records.items() if not record.trusted
        ]
        if not candidates:
            return None
        return min(candidates)[1]

    def _admit(self, url: str, *, now: int) -> PeerRecord | None:
        """The record for ``url``, making room by eviction when the table is full.

        Failure accounting has to work for a peer this table has never seen --
        that is the case a ban exists for -- so unlike :meth:`add` this never
        raises: it drops the weakest record (untrusted before trusted, then least
        recently seen) and gives up, returning ``None``, only when every slot is
        held by a trusted peer.
        """
        record = self.records.get(url)
        if record is not None:
            return record
        if len(self.records) >= self.max_peers:
            self.forget_idle(now=now)
        if len(self.records) >= self.max_peers:
            victim = self._weakest()
            if victim is None:
                return None
            del self.records[victim]
        try:
            return self.add(url, now=now)
        except GossipError:
            return None


@dataclass(slots=True)
class GossipCache:
    """A bounded set of object ids per kind, for deduplication.

    Each kind has its own bound and its own eviction order, so a flood of one
    cheap kind (unique peer URLs, say) cannot evict the ids that stop this node
    re-validating expensive blocks and proofs, and an id that is seen again is
    refreshed rather than left at the head of the eviction queue.

    The cache records what this node has *applied*, not what it has been asked
    to consider: :meth:`forget` drops an id again when the application fails.
    """

    max_entries: int = MAX_SEEN_OBJECTS
    """Bound per kind: the cache holds at most four times this in total."""
    seen: dict[str, dict[str, int]] = field(default_factory=dict)

    def __len__(self) -> int:
        """How many ids are remembered, across every kind."""
        return sum(len(ids) for ids in self.seen.values())

    def check_and_add(self, kind: GossipKind | str, object_id: str, *, now: int = 0) -> bool:
        """Record ``object_id`` and return ``True`` only the first time it is seen."""
        ids = self.seen.setdefault(str(kind), {})
        first = object_id not in ids
        # Re-inserting moves the id to the back, so eviction is least-recently-seen
        # rather than first-in: a block that keeps being re-gossiped stays known.
        ids.pop(object_id, None)
        ids[object_id] = now
        while len(ids) > self.max_entries:
            del ids[next(iter(ids))]
        return first

    def forget(self, kind: GossipKind | str, object_id: str) -> None:
        """Drop ``object_id``, so the next envelope carrying it is not a duplicate.

        :meth:`check_and_add` records an id before the object is applied;
        ``handle_gossip`` calls this when the application fails. Without it a
        rejected forgery would keep its id in the cache, and the genuine object
        -- the only one that can mint that id -- would be dropped as a duplicate
        for as long as the entry lived. Forgetting an id that is not there is a
        no-op, so the call site does not have to care whether the entry was
        evicted or never added.
        """
        ids = self.seen.get(str(kind))
        if ids is not None:
            ids.pop(object_id, None)


def choose_fanout(
    peers: Iterable[PeerRecord],
    *,
    rng: random.Random,
    count: int = MAX_FANOUT,
    exclude: Iterable[str] = (),
) -> tuple[str, ...]:
    """Pick up to ``count`` peers at random, never including ``exclude``."""
    blocked = set(exclude)
    candidates = sorted(record.url for record in peers if record.url not in blocked)
    if count >= len(candidates):
        return tuple(candidates)
    return tuple(rng.sample(candidates, count))


class PeerClient(Protocol):
    """What pull-sync needs from a peer's HTTP API."""

    def status(self) -> Mapping[str, object]:
        """The peer's ``/v1/status`` document."""

    def block(self, reference: str) -> Mapping[str, object]:
        """The peer's ``/v1/blocks/{reference}`` document."""


def plan_sync(local_height: int, remote_height: int, *, max_blocks: int = 512) -> tuple[int, int]:
    """The ``(start, end)`` heights to request, inclusive; empty when caught up."""
    start = local_height + 1
    if remote_height < start:
        return (start, start - 1)
    return (start, min(remote_height, start + max_blocks - 1))


def fetch_blocks(
    client: PeerClient,
    *,
    start_height: int,
    end_height: int,
    max_requests: int = MAX_SYNC_REQUESTS,
    page: int = SYNC_PAGE,
) -> list[Block]:
    """Download blocks in ``[start_height, end_height]``, lowest height first.

    A peer that serves ``GET /v1/blocks?limit=&before_height=`` is asked for
    pages of up to ``page`` blocks, so catching up 5,000 blocks costs about 25
    requests instead of 5,000. A peer that only serves one block at a time
    (the older ``PeerClient`` shape) is walked height by height; the budget is
    the same either way.

    ``max_requests`` bounds one sync: the range is clipped to
    ``max_requests * page`` blocks, so a budget that cannot cover the window
    returns a shorter *contiguous* run from ``start_height`` (a node adopts
    blocks in order; a gap would only become an orphan) and the next poll
    continues from the new height. A malformed page, a page that does not move
    the cursor or a height the peer never returned is a :class:`GossipError`: a
    peer that cannot answer a block query is not trusted with a partial chain.
    """
    if end_height < start_height:
        return []
    if max_requests < 1:
        return []
    paged = getattr(client, "blocks", None)
    if callable(paged):
        # Clip the range to what the budget can cover, so a partial answer is
        # still a contiguous run from ``start_height`` (a node adopts blocks in
        # order, and a gap would just become an orphan).
        reachable = start_height + max_requests * max(page, 1) - 1
        return _fetch_paged(
            paged,
            start_height=start_height,
            end_height=min(end_height, reachable),
            max_requests=max_requests,
            page=max(page, 1),
        )
    return _fetch_one_by_one(
        client,
        start_height=start_height,
        end_height=end_height,
        max_requests=max_requests,
    )


def _block_from(document: object, height: int) -> Block:
    """Validate one block document a peer returned for ``height``."""
    if not isinstance(document, Mapping):
        raise GossipError(f"peer returned a non-object for height {height}")
    body = document.get("block", document)
    try:
        block = Block.model_validate(body)
    except ValueError as exc:
        raise GossipError(f"peer returned a malformed block at height {height}: {exc}") from exc
    if block.header.height != height:
        raise GossipError(f"peer returned height {block.header.height} for {height}")
    return block


def _fetch_one_by_one(
    client: PeerClient, *, start_height: int, end_height: int, max_requests: int
) -> list[Block]:
    """The per-height fallback, bounded by the same request budget."""
    blocks: list[Block] = []
    last = min(end_height, start_height + max_requests - 1)
    for height in range(start_height, last + 1):
        blocks.append(_block_from(client.block(str(height)), height))
    return blocks


def _fetch_paged(
    paged: Callable[..., Mapping[str, object]],
    *,
    start_height: int,
    end_height: int,
    max_requests: int,
    page: int,
) -> list[Block]:
    """Walk ``GET /v1/blocks`` backwards from the tip, then reorder."""
    found: dict[int, Block] = {}
    requests = 0
    cursor = end_height + 1
    while cursor > start_height and requests < max_requests:
        limit = min(page, cursor - start_height)
        document = paged(limit=limit, before_height=cursor)
        requests += 1
        rows = document.get("blocks")
        if not isinstance(rows, list) or not rows:
            if not found:
                raise GossipError(f"peer returned no blocks below height {cursor}")
            break
        heights: list[int] = []
        for row in rows:
            if not isinstance(row, Mapping):
                raise GossipError("peer returned a non-object block entry")
            block = _page_block(row)
            if not start_height <= block.header.height < cursor:
                raise GossipError(
                    f"peer returned height {block.header.height} outside [{start_height}, {cursor})"
                )
            found[block.header.height] = block
            heights.append(block.header.height)
        lowest = min(heights)
        if lowest >= cursor:  # pragma: no cover - defensive: a page must advance
            raise GossipError("peer returned a page that did not move the cursor")
        cursor = lowest
    if not found:
        raise GossipError(f"peer returned no block at height {start_height}")
    ordered: list[Block] = []
    for height in range(start_height, end_height + 1):
        candidate = found.get(height)
        if candidate is None:
            raise GossipError(f"peer returned no block at height {height}")
        ordered.append(candidate)
    return ordered


def _page_block(row: Mapping[str, object]) -> Block:
    """Parse one entry of a ``/v1/blocks/bodies`` page.

    Accepts the raw ``Block`` the route returns and the wrapped
    ``{height, block}`` shape an earlier peer or a fixture may use. A ``height``
    the entry claims is checked against the block's own header, so a peer cannot
    label one block as another.
    """
    body = row.get("block", row)
    try:
        block = Block.model_validate(body)
    except ValueError as exc:
        raise GossipError(f"peer returned a malformed block: {exc}") from exc
    claimed = row.get("height")
    if (
        isinstance(claimed, int)
        and not isinstance(claimed, bool)
        and claimed != block.header.height
    ):
        raise GossipError(f"peer returned height {claimed} for a block at {block.header.height}")
    return block


__all__ = [
    "BAN_SECONDS",
    "MAX_FANOUT",
    "MAX_PEER_FAILURES",
    "MAX_PEER_IDLE_SECONDS",
    "MAX_PEER_PER_HOST",
    "MAX_PEER_PER_SUBNET",
    "MAX_SEEN_OBJECTS",
    "MAX_SYNC_REQUESTS",
    "PEER_URL_MAX_LENGTH",
    "SYNC_PAGE",
    "GossipCache",
    "GossipEnvelope",
    "GossipKind",
    "PeerClient",
    "PeerRecord",
    "PeerTable",
    "choose_fanout",
    "envelope_payload",
    "fetch_blocks",
    "is_private_host",
    "object_id_of",
    "peer_bucket",
    "plan_sync",
    "sign_envelope",
    "validate_peer_url",
    "verify_envelope",
]
