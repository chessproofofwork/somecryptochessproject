"""Roster provenance for the relay's diversity heuristics (off chain).

`protocol/pairing.py` separates two miners that share a funder, a subnet or an
ASN, but none of those fields is consensus state: the chain cannot derive them
without trusting somebody's network view, and a node that filled them in
``open_epoch`` would change ``roster_root`` and fork the network. They are
therefore a **node projection**: :class:`ProvenanceIndex` derives them from
blocks and endpoints already on chain, and
:meth:`sccp.node.service.NodeService.epoch` copies them onto the roster it
serves. The root the chain committed to is left exactly as the chain computed
it.

What each field means here:

``funder``
    The sender of the first inbound transfer to the address that is not the
    network's faucet. A miner's own first funding transaction (usually the bond
    top-up) is therefore the account that paid for it, which is the relationship
    pairing cares about. Faucet grants are excluded on purpose: on a testnet
    every account is funded by the same faucet, so counting it would make every
    miner look related.

``subnet``
    The IPv4 /24 or IPv6 /64 of the address a registered endpoint resolves to.
    A node only resolves when an operator enables it (``--resolve-endpoints``);
    without a resolver, a name contributes nothing rather than a guess.

``asn``
    The ASN of that address, from the bundled local table in
    ``data/asn_table.json``. It is a best-effort table of hosting ranges, not a
    GeoIP database: unmatched addresses have no ASN, and an operator can extend
    the file without changing code.

Everything here is advisory, and consensus cannot reproduce it: the epoch roster
carries the cooldown window the chain derives, but not these three fields. A
violation the heuristics cannot fix costs a pairing nicety and nothing else; a
swap they *do* make is a matchup consensus will not settle, because the verifier
recomputes the pairing without them. Treat them as a relay knob rather than a
rule: they are deliberately not chain state and are not scheduled to become any
(PROTOCOL.md section 7, WHITEPAPER.md section 10.5).
"""

from __future__ import annotations

import ipaddress
import json
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from sccp.chain.genesis import faucet_keypair
from sccp.config import NetworkParams
from sccp.crypto.address import encode_address
from sccp.errors import GenesisError, GossipError
from sccp.protocol.models import Block, TxType

ASN_TABLE_FORMAT: Final = 1
"""Accepted ``asn_table.json`` format."""

DEFAULT_ASN_PATH: Final[Path] = Path(__file__).resolve().parents[3] / "data" / "asn_table.json"
"""Repository address-to-ASN table."""

PACKAGED_ASN_PATH: Final[Path] = Path(__file__).resolve().parent / "data" / "asn_table.json"

MAX_RESOLVE_CACHE: Final = 256
"""Hosts remembered between lookups; a roster is small, so this is generous."""

Resolver = Callable[[str], Sequence[str]]
"""``host -> addresses``. ``None`` in the index means "do not resolve names"."""


@dataclass(frozen=True, slots=True)
class AsnRoute:
    """One pinned address range and the ASN that announces it."""

    network: ipaddress.IPv4Network | ipaddress.IPv6Network
    asn: int
    name: str


@dataclass(frozen=True, slots=True)
class AsnTable:
    """A longest-prefix address-to-ASN lookup over a bundled table."""

    routes: tuple[AsnRoute, ...]

    @classmethod
    def load(cls, path: Path | None = None) -> AsnTable:
        """Load and validate the table (the bundled copy by default)."""
        selected = path if path is not None else default_asn_path()
        try:
            document = json.loads(selected.read_text(encoding="utf-8"))
        except OSError as exc:
            raise GossipError(f"cannot read ASN table {selected}: {exc}") from None
        except json.JSONDecodeError as exc:
            raise GossipError(f"ASN table {selected} is not valid JSON: {exc}") from None
        return cls.from_document(document)

    @classmethod
    def from_document(cls, document: object) -> AsnTable:
        """Validate a decoded table."""
        if not isinstance(document, dict):
            raise GossipError("an ASN table must be a JSON object")
        if document.get("format") != ASN_TABLE_FORMAT:
            raise GossipError(
                f"unsupported ASN table format {document.get('format')!r}; "
                f"expected {ASN_TABLE_FORMAT}"
            )
        raw_routes = document.get("networks")
        if not isinstance(raw_routes, list) or not raw_routes:
            raise GossipError("an ASN table needs a non-empty 'networks' list")
        routes: list[AsnRoute] = []
        for raw in raw_routes:
            if not isinstance(raw, Mapping):
                raise GossipError("ASN table entries must be objects")
            cidr = raw.get("cidr")
            asn = raw.get("asn")
            name = raw.get("name", "")
            if not isinstance(cidr, str):
                raise GossipError("an ASN table entry needs a cidr string")
            if not isinstance(asn, int) or isinstance(asn, bool) or asn <= 0:
                raise GossipError(f"ASN table entry {cidr} needs a positive integer asn")
            if not isinstance(name, str):
                raise GossipError(f"ASN table entry {cidr} has a bad name")
            try:
                routes.append(AsnRoute(network=ipaddress.ip_network(cidr), asn=asn, name=name))
            except ValueError as exc:
                raise GossipError(f"ASN table entry {cidr!r} is not a network: {exc}") from None
        return cls(routes=tuple(routes))

    def lookup(self, address: str) -> int | None:
        """The ASN of the most specific route containing ``address``."""
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            return None
        best: AsnRoute | None = None
        for route in self.routes:
            if parsed.version != route.network.version or parsed not in route.network:
                continue
            if best is None or route.network.prefixlen > best.network.prefixlen:
                best = route
        return None if best is None else best.asn


def default_asn_path() -> Path:
    """The packaged table when installed, else the repository copy."""
    for candidate in (PACKAGED_ASN_PATH, DEFAULT_ASN_PATH):
        if candidate.is_file():
            return candidate
    raise GossipError(f"ASN table not found; looked in {PACKAGED_ASN_PATH} and {DEFAULT_ASN_PATH}")


@dataclass(frozen=True, slots=True)
class Provenance:
    """What the node knows about one roster member, off chain."""

    funder: str | None = None
    subnet: str | None = None
    asn: int | None = None


def subnet_of(address: str) -> str | None:
    """The IPv4 /24 or IPv6 /64 that contains ``address``."""
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return None
    prefix = 64 if isinstance(parsed, ipaddress.IPv6Address) else 24
    return str(ipaddress.ip_network(f"{parsed}/{prefix}", strict=False))


def endpoint_host(endpoint: str | None) -> str | None:
    """The host of a registered endpoint, with or without a scheme."""
    if not endpoint:
        return None
    candidate = endpoint if "://" in endpoint else f"//{endpoint}"
    try:
        host = urlsplit(candidate).hostname
    except ValueError:
        return None
    return host.lower().rstrip(".") if host else None


class ProvenanceIndex:
    """Derive funder, subnet and ASN for the addresses on a roster.

    The index is built from the adopted branch and kept current as blocks are
    ingested. A reorg re-observes the new branch; the funder map is rebuilt
    rather than patched, because a first-funding link from a dropped branch is
    not evidence of anything on the branch that replaced it.
    """

    def __init__(
        self,
        params: NetworkParams,
        *,
        asn_table: AsnTable | None = None,
        resolver: Resolver | None = None,
        cache_seconds: float = 3_600.0,
        clock: Callable[[], float] = time.monotonic,
        blocks: Iterable[Block] = (),
    ) -> None:
        self.params = params
        self.asn_table = asn_table if asn_table is not None else AsnTable.load()
        self._resolver = resolver
        self._cache_seconds = cache_seconds
        self._clock = clock
        self._funder: dict[str, str] = {}
        self._resolved: dict[str, tuple[float, tuple[str, ...]]] = {}
        try:
            faucet = faucet_keypair(params.network_id)
        except GenesisError:
            self._faucet: str | None = None
        else:
            self._faucet = encode_address(faucet.public_key_bytes, params)
        for block in blocks:
            self.observe(block)

    def rebuild(self, blocks: Iterable[Block]) -> None:
        """Forget every link and re-derive the index from ``blocks``."""
        self._funder.clear()
        for block in blocks:
            self.observe(block)

    def observe(self, block: Block) -> None:
        """Record the first non-faucet sender that pays each recipient."""
        for tx in block.transactions:
            if tx.type is not TxType.TRANSFER:
                continue
            recipient = tx.payload.get("to")
            if not isinstance(recipient, str) or not recipient:
                continue
            if recipient == tx.sender or tx.sender == self._faucet:
                continue
            self._funder.setdefault(recipient, tx.sender)

    def funder(self, address: str) -> str | None:
        """The first non-faucet sender that funded ``address``, if any."""
        return self._funder.get(address)

    @property
    def faucet(self) -> str | None:
        """The faucet address excluded from funding links, when the network has one."""
        return self._faucet

    def lookup(self, address: str, endpoint: str | None) -> Provenance:
        """The full provenance for one roster member."""
        subnet: str | None = None
        asn: int | None = None
        host = endpoint_host(endpoint)
        if host is not None:
            for candidate in self._addresses(host):
                subnet = subnet_of(candidate)
                if subnet is not None:
                    asn = self.asn_table.lookup(candidate)
                    break
        return Provenance(funder=self.funder(address), subnet=subnet, asn=asn)

    def _addresses(self, host: str) -> tuple[str, ...]:
        """A literal address, or the cached resolution of a name."""
        try:
            return (str(ipaddress.ip_address(host)),)
        except ValueError:
            pass
        if self._resolver is None:
            return ()
        now = self._clock()
        cached = self._resolved.get(host)
        if cached is not None and cached[0] > now:
            return cached[1]
        try:
            addresses = tuple(self._resolver(host))
        except (GossipError, OSError):
            addresses = ()
        if len(self._resolved) >= MAX_RESOLVE_CACHE:
            self._resolved.pop(next(iter(self._resolved)))
        self._resolved[host] = (now + self._cache_seconds, addresses)
        return addresses


__all__ = [
    "ASN_TABLE_FORMAT",
    "DEFAULT_ASN_PATH",
    "AsnRoute",
    "AsnTable",
    "Provenance",
    "ProvenanceIndex",
    "default_asn_path",
    "endpoint_host",
    "subnet_of",
]
