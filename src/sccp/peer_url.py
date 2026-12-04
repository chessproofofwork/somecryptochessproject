"""What a peer base URL may look like, and what host it may name.

These are rules about a URL, not about the node that happens to fetch it, so they
live outside :mod:`sccp.node`: the node's gossip table, its discovery thread and
the light client all apply the same check, and a client library must not import
the server package to find out whether a URL is legal (audit D-08).

The module is a leaf: it imports :mod:`ipaddress`, :mod:`urllib.parse` and the
error type, nothing else.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

from sccp.errors import GossipError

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
    if not allow_private and is_private_host(parts.hostname):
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


__all__ = [
    "PEER_SCHEMES",
    "PEER_URL_MAX_LENGTH",
    "is_private_host",
    "peer_bucket",
    "validate_peer_url",
]
