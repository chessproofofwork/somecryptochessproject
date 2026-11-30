"""Opt-in peer discovery with a vetted, IP-pinned dialer (PROTOCOL.md section 14).

Discovery is the one place where a *name* this node did not receive from its
operator becomes an address it dials, so it is also the one place that has to
defend against DNS answers:

- a URL is shape-checked by :func:`sccp.node.p2p.validate_peer_url` first, so a
  literal private address is refused before anything is resolved;
- every address a name resolves to is checked, and one non-global answer
  refuses the whole name (a "mostly public" answer is how a rebinding attack
  gets in);
- the connection is pinned to a vetted address: the URL is rewritten to the IP,
  the original host travels in ``Host`` and in TLS SNI, redirects are off and
  ``trust_env`` is off. A second DNS answer therefore cannot move an
  established request to another machine;
- peers found this way are added to the table as *untrusted*: they are dialled
  for pull-sync, never used as a gossip fanout target, and the table's
  per-host/per-subnet limits apply to them.

Nothing here runs unless the operator passes ``--discover``. The static
``--peer``/``--peer-file`` path stays the default because it is a list the
operator chose and can check with ``grep``.
"""

from __future__ import annotations

import ipaddress
import json
import socket
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from sccp.errors import GossipError
from sccp.node.p2p import validate_peer_url

SEED_MAX_ENTRIES: Final = 32
"""Most seeds one list may name; a list is a bootstrap, not a directory."""

SEED_MAX_BYTES: Final = 64 * 1024
"""Largest seed document this loader will read."""

SEED_FORMAT: Final = 1
"""Accepted seed document format."""

DEFAULT_SEED_PATH: Final[Path] = Path(__file__).resolve().parents[3] / "data" / "seeds.json"
"""Repository seed list, used when the packaged copy is absent."""

PACKAGED_SEED_PATH: Final[Path] = Path(__file__).resolve().parent / "data" / "seeds.json"

Resolver = Callable[[str], Sequence[str]]
"""``host -> addresses``. Injected in tests so nothing touches real DNS."""


def system_resolver(host: str) -> list[str]:
    """Resolve ``host`` to every A/AAAA address the system reports."""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise GossipError(f"cannot resolve discovery seed {host!r}: {exc}") from None
    addresses: list[str] = []
    for info in infos:
        address = str(info[4][0])
        if address not in addresses:
            addresses.append(address)
    return addresses


def _global_address(value: str) -> bool:
    """Whether one resolved address is a global unicast address."""
    if "%" in value:
        return False
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped.is_global
    return address.is_global


@dataclass(frozen=True, slots=True)
class VettedPeer:
    """A discovered peer URL and the addresses its name resolved to."""

    url: str
    host: str
    addresses: tuple[str, ...]

    @property
    def address(self) -> str:
        """The first vetted address, which the dialer pins to."""
        return self.addresses[0]


def vet_peer(url: str, *, resolver: Resolver = system_resolver) -> VettedPeer:
    """Resolve ``url``'s host and refuse it unless every answer is global.

    A literal-address URL is checked without resolving. A name with no answers
    is an error (a seed that cannot be reached is not a peer), and a name with
    any non-global answer is refused outright: the dialer would otherwise have
    to decide which of a rebinding attacker's answers to believe.
    """
    normalised = validate_peer_url(url)
    host = urlsplit(normalised).hostname or ""
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        return VettedPeer(url=normalised, host=host, addresses=(str(literal),))
    addresses = tuple(resolver(host))
    if not addresses:
        raise GossipError(f"discovery seed {host!r} resolved to no addresses")
    for address in addresses:
        if not _global_address(address):
            raise GossipError(
                f"discovery seed {host!r} resolves to the non-global address {address}; "
                "refusing the whole name"
            )
    return VettedPeer(url=normalised, host=host, addresses=addresses)


@dataclass(frozen=True, slots=True)
class SeedList:
    """The peers one seed document names, and who published it.

    ``publisher`` and ``updated`` are optional metadata: they let an operator see
    *whose* list named a peer, which is the only way to reason about a bootstrap
    list that this project did not write. They are advisory strings and integers,
    never trusted for a decision -- a node vets every URL regardless of who
    published the file.
    """

    network: str
    urls: tuple[str, ...]
    publisher: str | None = None
    updated: int | None = None


_SEED_MAX_PUBLISHER: Final = 256
"""Longest publisher string a seed list may carry."""


def seeds_from_document(document: object) -> SeedList:
    """Validate a decoded seed list (a JSON object or a plain list of URLs).

    The object form accepts optional ``publisher`` and ``updated`` fields beside
    the required ``format``, ``network`` and ``peers``. They are optional so a
    list written before they existed still loads, and unknown fields are ignored
    rather than refused: a list is data an operator reads, not a signed payload
    whose shape consensus depends on.
    """
    raw_urls: object
    publisher: object = None
    updated: object = None
    if isinstance(document, list):
        network = "*"
        raw_urls = document
    elif isinstance(document, dict):
        if document.get("format") != SEED_FORMAT:
            raise GossipError(
                f"unsupported seed list format {document.get('format')!r}; expected {SEED_FORMAT}"
            )
        network = document.get("network", "*")
        raw_urls = document.get("peers")
        publisher = document.get("publisher")
        updated = document.get("updated")
    else:
        raise GossipError("a seed list must be a JSON object or a list of URLs")
    if not isinstance(network, str) or not network:
        raise GossipError("a seed list network must be a non-empty string")
    if not isinstance(raw_urls, list):
        raise GossipError("a seed list needs a 'peers' list")
    if publisher is not None:
        if not isinstance(publisher, str) or not publisher.strip():
            raise GossipError("a seed list publisher must be a non-empty string")
        if len(publisher) > _SEED_MAX_PUBLISHER:
            raise GossipError(
                f"a seed list publisher may be at most {_SEED_MAX_PUBLISHER} characters"
            )
        publisher = publisher.strip()
    if updated is not None and (
        not isinstance(updated, int) or isinstance(updated, bool) or updated < 0
    ):
        raise GossipError("a seed list updated field must be a non-negative integer")
    urls: list[str] = []
    for raw in raw_urls:
        if not isinstance(raw, str):
            raise GossipError("a seed list entry must be a URL string")
        normalised = validate_peer_url(raw)
        if normalised not in urls:
            urls.append(normalised)
    if len(urls) > SEED_MAX_ENTRIES:
        raise GossipError(f"a seed list may name at most {SEED_MAX_ENTRIES} peers")
    return SeedList(
        network=network,
        urls=tuple(urls),
        publisher=publisher if isinstance(publisher, str) else None,
        updated=updated if isinstance(updated, int) else None,
    )


def load_seeds(path: Path | None = None) -> SeedList:
    """Load a seed list from ``path`` (or the bundled default)."""
    selected = path if path is not None else default_seed_path()
    try:
        raw = selected.read_bytes()
    except OSError as exc:
        raise GossipError(f"cannot read seed list {selected}: {exc}") from None
    if len(raw) > SEED_MAX_BYTES:
        raise GossipError(f"seed list {selected} is larger than {SEED_MAX_BYTES} bytes")
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise GossipError(f"seed list {selected} is not valid JSON: {exc}") from None
    return seeds_from_document(document)


def load_seed_lists(paths: Sequence[Path]) -> tuple[SeedList, ...]:
    """Load several seed documents, one per path, failing on the first bad file.

    More than one list is the point: an operator who trusts three publishers more
    than one passes ``--seed-file`` three times, and a list that is wrong, stale
    or self-interested cannot become the whole answer. A missing or malformed
    file is an error, because it is the operator's own command line; a *peer*
    inside a list that does not answer is skipped when the list is vetted.
    """
    return tuple(load_seeds(path) for path in paths)


def default_seed_path() -> Path:
    """The packaged seed list when installed, else the repository copy."""
    for candidate in (PACKAGED_SEED_PATH, DEFAULT_SEED_PATH):
        if candidate.is_file():
            return candidate
    raise GossipError(
        f"seed list not found; looked in {PACKAGED_SEED_PATH} and {DEFAULT_SEED_PATH}"
    )


def discover(
    urls: Sequence[str],
    *,
    resolver: Resolver = system_resolver,
) -> tuple[VettedPeer, ...]:
    """Vet every seed, keeping the reachable ones in the order given.

    One bad seed does not hide the others: a name that does not resolve or
    answers with a private address is skipped, exactly as a peer that does not
    answer is skipped by the sync loop.
    """
    vetted: list[VettedPeer] = []
    seen: set[str] = set()
    for url in urls:
        try:
            peer = vet_peer(url, resolver=resolver)
        except GossipError:
            continue
        if peer.url in seen:
            continue
        seen.add(peer.url)
        vetted.append(peer)
    return tuple(vetted)


__all__ = [
    "DEFAULT_SEED_PATH",
    "PACKAGED_SEED_PATH",
    "SEED_FORMAT",
    "SEED_MAX_BYTES",
    "SEED_MAX_ENTRIES",
    "Resolver",
    "SeedList",
    "VettedPeer",
    "default_seed_path",
    "discover",
    "load_seed_lists",
    "load_seeds",
    "seeds_from_document",
    "system_resolver",
    "vet_peer",
]
