"""The node's drand feed: verified before cached, cached before served.

The feed is the only component that talks to a drand endpoint, so the tests
here play the endpoint: an ``httpx.MockTransport`` answers the v2 API shape and
the assertion is on what the feed accepts, caches and refuses.
"""

from __future__ import annotations

import hashlib
from typing import Any

import httpx
import pytest

from sccp.errors import DrandUnavailableError
from sccp.node.drand import DEFAULT_DRAND_URL, DrandFeed
from sccp.protocol.drand import QUICKNET_CHAIN_HASH

ROUND = 1
SIGNATURE = (
    "b55e7cb2d5c613ee0b2e28d6750aabbb78c39dcc96bd9d38c2c2e12198df9557"
    "1de8e8e402a0cc48871c7089a2b3af4b"
)
RANDOMNESS = "1466a6cd24e327188770752f6134001c64d6efcc590ccc26b721611ad96f165a"
OTHER_SIGNATURE = (
    "b6b6a585449b66eb12e875b64fcbab3799861a00e4dbf092d99e969a5eac57dd"
    "3f798acf61e705fe4f093db926626807"
)


def _feed(handler: Any, **kwargs: Any) -> tuple[DrandFeed, list[str]]:
    """A feed whose endpoint is ``handler``, plus the URLs it asked for."""
    calls: list[str] = []

    def transport(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        answer: httpx.Response = handler(request)
        return answer

    client = httpx.Client(transport=httpx.MockTransport(transport))
    feed = DrandFeed(network="devnet", client=client, backoff_seconds=0, **kwargs)
    return feed, calls


def _payload(**updates: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "round": ROUND,
        "randomness": RANDOMNESS,
        "signature": SIGNATURE,
    }
    document.update(updates)
    return document


def test_a_published_round_is_verified_and_then_cached() -> None:
    """One fetch, one pairing, and the second ask never leaves the process."""
    feed, calls = _feed(lambda request: httpx.Response(200, json=_payload()))

    first = feed.round(ROUND)
    second = feed.round(ROUND)

    assert first == second
    assert first.signature == SIGNATURE
    assert first.randomness == RANDOMNESS
    assert first.network == "devnet"
    assert calls == [f"{DEFAULT_DRAND_URL}/public/{ROUND}"]
    assert feed.cached(ROUND) == first
    assert feed.attestation(ROUND) == (ROUND, SIGNATURE)


def test_the_default_endpoint_names_the_pinned_chain() -> None:
    """The URL a boundary fetches has drand's shape, not an invented one.

    ``/public`` *is* the beacon route and the round follows it directly; there is
    no version segment. A ``/public/2/{round}`` path answers 404 from the real
    API, which is what broke the first deployed ephemeral stack: every boundary
    could build its block except the one that had to attest a round.
    """
    feed = DrandFeed(network="testnet")
    assert f"https://api.drand.sh/{QUICKNET_CHAIN_HASH}" == DEFAULT_DRAND_URL
    assert feed.url_for(1) == f"https://api.drand.sh/{QUICKNET_CHAIN_HASH}/public/1"
    assert "/public/2/" not in feed.url_for(1)


def test_a_bare_host_addresses_the_one_chain_it_serves() -> None:
    """A single-chain mirror can drop the hash; ``api.drand.sh`` cannot.

    ``https://api.drand.sh/public/{round}`` does answer, but with another chain's
    signature -- quicknet's verifier refuses it -- so the default URL names the
    chain hash rather than only the host. A self-hosted drand that serves exactly
    one chain may still be given as a bare host.
    """
    feed = DrandFeed(network="testnet", base_url="https://drand.example")
    assert feed.url_for(7) == "https://drand.example/public/7"


def test_a_signature_that_does_not_verify_is_never_cached() -> None:
    """A hostile or corrupted mirror cannot poison the cache."""
    # Self-consistent randomness: only the pairing can reject this one.
    swapped = _payload(
        signature=OTHER_SIGNATURE,
        randomness=hashlib.sha256(bytes.fromhex(OTHER_SIGNATURE)).hexdigest(),
    )
    feed, _ = _feed(lambda request: httpx.Response(200, json=swapped))

    with pytest.raises(DrandUnavailableError, match="does not verify"):
        feed.round(ROUND)
    assert feed.cached(ROUND) is None


def test_a_response_for_another_round_is_refused() -> None:
    feed, _ = _feed(lambda request: httpx.Response(200, json=_payload(round=ROUND + 1)))
    with pytest.raises(DrandUnavailableError, match="answered round"):
        feed.round(ROUND)


def test_a_randomness_field_that_is_not_the_signature_hash_is_refused() -> None:
    feed, _ = _feed(lambda request: httpx.Response(200, json=_payload(randomness="00" * 32)))
    with pytest.raises(DrandUnavailableError, match="sha256"):
        feed.round(ROUND)


def test_transient_failures_are_retried() -> None:
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] < 3:
            return httpx.Response(503)
        return httpx.Response(200, json=_payload())

    feed, calls = _feed(handler, attempts=3)
    assert feed.round(ROUND).signature == SIGNATURE
    assert len(calls) == 3


def test_a_dead_endpoint_is_reported_not_swallowed() -> None:
    feed, calls = _feed(lambda request: httpx.Response(500), attempts=2)
    with pytest.raises(DrandUnavailableError, match="after 2 attempt"):
        feed.round(ROUND)
    assert len(calls) == 2


def test_a_url_template_points_the_feed_at_a_peer_proxy() -> None:
    """A node without egress reads the round from a peer's /v1/drand route."""
    feed, calls = _feed(
        lambda request: httpx.Response(200, json=_payload()),
        base_url="http://peer:8645/v1/drand/{round}",
    )
    feed.round(ROUND)
    assert calls == [f"http://peer:8645/v1/drand/{ROUND}"]


def test_a_round_number_must_be_a_positive_integer() -> None:
    feed, _ = _feed(lambda request: httpx.Response(200, json=_payload()))
    for bad in (0, -1, True, "1"):
        with pytest.raises(DrandUnavailableError, match="round number"):
            feed.round(bad)  # type: ignore[arg-type]
