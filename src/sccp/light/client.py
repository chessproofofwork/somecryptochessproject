"""A light client: verify headers from genesis, then ask for proofs.

The client is deliberately two objects. :class:`~sccp.light.headers.HeaderChain`
knows what a header proves and nothing about the network; this module adds the
part that speaks to a node -- page the headers in, then ask that node for a
state proof or a body proof and check the answer against the header the client
already verified.

Trust is therefore spent in exactly one place, the genesis hash in
:class:`~sccp.config.NetworkParams`, and everything else is a signature-free
recomputation: the header hash, the schedule, and the merkle path. A node that
lies about a balance has to produce a path to the root in a header the client
verified, which it cannot do unless the ledger really says that.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final, NoReturn, Protocol
from urllib.parse import quote

import httpx
from pydantic import ValidationError

from sccp.config import NetworkParams
from sccp.crypto.address import validate_address
from sccp.errors import LightClientError
from sccp.light.failures import LightFailure
from sccp.light.headers import HeaderChain, HeaderPage, LightHeader
from sccp.light.proofs import (
    BodyProofView,
    StateProofView,
    body_proof_from,
    state_proof_from,
    verify_body_proof,
    verify_state_proof,
)
from sccp.peer_url import validate_peer_url

DEFAULT_PAGE: Final = 500
"""Headers asked for per request; the node caps its own answer at 1,000."""

MAX_PAGES: Final = 20_000
"""Pages one :meth:`LightClient.sync` may fetch before giving up."""


def _fail(reason: LightFailure, message: str) -> NoReturn:
    raise LightClientError(reason, message)


def _segment(value: str) -> str:
    """Percent-encode a key or id for one path segment.

    A ledger key can be ``pool:<hex>`` and is pasted into a URL by callers, so
    everything but an unreserved character is escaped rather than trusted.
    """
    return quote(value, safe="")


class LightTransport(Protocol):
    """The three questions a light client asks a node."""

    def headers(self, *, from_height: int, limit: int) -> Mapping[str, object]:
        """``GET /v1/headers``: headers from ``from_height``, lowest first."""

    def state_proof(self, key: str) -> Mapping[str, object]:
        """``GET /v1/state/proof/{key}``: a proof for one ledger leaf."""

    def body_proof(self, txid: str) -> Mapping[str, object]:
        """``GET /v1/body/proof/{txid}``: where a transaction is in a body."""


@dataclass(slots=True)
class LightClient:
    """A wallet-side client: a header chain plus the node it reads from."""

    params: NetworkParams
    transport: LightTransport
    page: int = DEFAULT_PAGE
    chain: HeaderChain = field(init=False)

    def __post_init__(self) -> None:
        if self.page < 1:
            _fail(LightFailure.TRANSPORT, "a page must ask for at least one header")
        self.chain = HeaderChain(params=self.params)

    # -- headers ------------------------------------------------------------

    def sync(self, *, max_pages: int = MAX_PAGES) -> HeaderChain:
        """Verify headers from the next one this client needs up to the tip.

        Each page is appended header by header, so a node that serves a valid
        prefix followed by a forged header costs the client only the work it had
        already done: nothing is accepted ahead of the failure, and the next
        call resumes from the last good height.
        """
        for _ in range(max_pages):
            page = self._page(len(self.chain))
            if page.network != self.params.network_id:
                _fail(
                    LightFailure.NETWORK,
                    f"node serves {page.network!r}, this client is on {self.params.network_id!r}",
                )
            if not page.headers:
                if len(self.chain) <= page.tip_height:
                    _fail(
                        LightFailure.INCOMPLETE,
                        f"node claims height {page.tip_height} but returned no headers "
                        f"from height {len(self.chain)}",
                    )
                return self.chain
            for header in page.headers:
                self.chain.add(header)
            if len(self.chain) > page.tip_height:
                return self.chain
        _fail(
            LightFailure.INCOMPLETE,
            f"still behind after {max_pages} pages of {self.page} headers",
        )

    def _page(self, from_height: int) -> HeaderPage:
        """Fetch and parse one header page.

        Only the *parse* is this method's to report: a transport that cannot
        answer has already raised with its own reason, so a failure here means
        the node sent something that is not a header page (audit L-04).
        """
        try:
            return HeaderPage.model_validate(
                self.transport.headers(from_height=from_height, limit=self.page)
            )
        except LightClientError:
            raise
        except ValidationError as exc:
            _fail(LightFailure.TRANSPORT, f"malformed header page: {exc}")

    # -- proofs -------------------------------------------------------------

    def account(self, address: str) -> object | None:
        """The verified ledger document for ``address``, or ``None`` if absent.

        The address must belong to this client's network: a proof about a
        same-named key on another network would be a proof about nothing.
        """
        if not validate_address(address, self.params):
            _fail(
                LightFailure.NETWORK,
                f"{address!r} is not an address on {self.params.network_id}",
            )
        return self.state(address)

    def state(self, key: str) -> object | None:
        """The verified ledger document for any leaf key, or ``None`` if absent."""
        document = state_proof_from(self.transport.state_proof(key))
        return verify_state_proof(document, state_root=self._trusted(document, key).state_root)

    def transaction(self, digest: str) -> BodyProofView:
        """The verified position of ``digest`` in a block body."""
        document = body_proof_from(self.transport.body_proof(digest))
        header = self._trusted(document, digest)
        verify_body_proof(document, merkle_root=header.merkle_root, txid=digest)
        return document

    def _trusted(self, document: StateProofView | BodyProofView, asked: str) -> LightHeader:
        """The header this client verified at the height the answer is about.

        The block hash is compared as well as the height: a node that answered
        about a *different* block at the same height would otherwise be checked
        against a root it never committed to. ``asked`` is only used in the
        message, so the failure names what the caller wanted.
        """
        header = self.chain.header_at(document.height)
        if header is None:
            _fail(
                LightFailure.INCOMPLETE,
                f"the proof for {asked} is about height {document.height}; this client "
                f"has verified up to height {self.chain.height}",
            )
        if document.block_hash != header.block_hash:
            _fail(
                LightFailure.PROOF,
                f"the proof for {asked} is about {document.block_hash} at height "
                f"{document.height}, this client verified {header.block_hash}",
            )
        return header


class HttpLightTransport:
    """``LightTransport`` over HTTP, with an injectable ``httpx.Client``.

    Pass ``client_for(app)`` from :mod:`sccp.transport` and the same code talks
    to an in-process node, which is how the tests run without opening a socket.
    The URL is re-checked with the shared rule
    (:func:`sccp.peer_url.validate_peer_url`): a light client dialling a URL it
    was handed deserves the same refusal a node gives a peer.
    """

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.Client | None = None,
        timeout: float = 10.0,
        trust_env: bool = True,
    ) -> None:
        self.base_url = validate_peer_url(base_url, allow_private=True)
        self._client = (
            client
            if client is not None
            else httpx.Client(timeout=timeout, trust_env=trust_env, follow_redirects=False)
        )
        self._owns_client = client is None

    def headers(self, *, from_height: int, limit: int) -> Mapping[str, object]:
        """``GET /v1/headers`` for one page."""
        return self._get_json(
            "/v1/headers", params={"from_height": str(from_height), "limit": str(limit)}
        )

    def state_proof(self, key: str) -> Mapping[str, object]:
        """``GET /v1/state/proof/{key}``."""
        return self._get_json(f"/v1/state/proof/{_segment(key)}")

    def body_proof(self, txid: str) -> Mapping[str, object]:
        """``GET /v1/body/proof/{txid}``."""
        return self._get_json(f"/v1/body/proof/{_segment(txid)}")

    def close(self) -> None:
        """Close the HTTP client if this transport opened it."""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> HttpLightTransport:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _get_json(
        self, path: str, *, params: Mapping[str, str] | None = None
    ) -> Mapping[str, object]:
        try:
            response = self._client.get(f"{self.base_url}{path}", params=params)
            response.raise_for_status()
            document = response.json()
        except httpx.HTTPError as exc:
            _fail(LightFailure.TRANSPORT, f"cannot fetch {path} from {self.base_url}: {exc}")
        except ValueError as exc:
            # A ``200`` whose body is not JSON is this transport failing, not a
            # caller's parse problem: reading the body inside the ``try`` keeps
            # it from being relabelled further up (audit L-04).
            _fail(LightFailure.TRANSPORT, f"{path} did not return JSON: {exc}")
        if not isinstance(document, Mapping):
            _fail(LightFailure.TRANSPORT, f"{path} did not return a JSON object")
        return document


__all__ = ["DEFAULT_PAGE", "MAX_PAGES", "HttpLightTransport", "LightClient", "LightTransport"]
