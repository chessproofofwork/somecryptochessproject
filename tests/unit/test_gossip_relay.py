"""The send half of gossip: a node forwards an envelope it accepted (audit D-03).

The receive path is tested in ``test_gossip.py``. What is asserted here is what
happens *after* a node applies an object: the fanout plan that used to be
returned to the HTTP caller and then dropped is now dialled. So the properties
worth pinning are that it is dialled at all, only to the planned peers, once per
object, verbatim, under a concurrency cap, and without turning a peer that is
down into an error for the client whose object this node already accepted.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from sccp.chain.genesis import faucet_keypair
from sccp.chain.tx import txid
from sccp.config import DEVNET
from sccp.crypto.address import encode_address
from sccp.crypto.pq import hybrid_keypair_from_seed
from sccp.errors import GossipError
from sccp.node.app import create_app
from sccp.node.p2p import (
    MAX_PEER_FAILURES,
    BroadcastReport,
    GossipClient,
    GossipEnvelope,
    GossipKind,
    broadcast,
    object_id_of,
    sign_envelope,
    verify_envelope,
)
from sccp.node.service import HttpPeerClient, NodeService
from sccp.transport import client_for
from sccp.wallet.service import WalletService

FAUCET = faucet_keypair("devnet")
MINER = hybrid_keypair_from_seed(bytes([9]) * 32)
MINER_ADDRESS = encode_address(MINER.public_key_bytes, DEVNET)

PEER_A = "http://127.0.0.1:8645"
PEER_B = "http://127.0.0.1:8646"
PEER_C = "http://127.0.0.1:8647"


class _Recorder:
    """A transport that records what would have been posted, and where it fails.

    Stands in for ``HttpPeerClient``: the same ``gossip(envelope)`` shape, no
    socket. ``fail`` names the URLs that raise, so a test can put an unreachable
    peer in a fanout plan; ``delay`` makes requests overlap so the concurrency
    cap is observable.
    """

    def __init__(self, *, fail: frozenset[str] = frozenset(), delay: float = 0.0) -> None:
        self.fail = fail
        self.delay = delay
        self.sent: list[tuple[str, Mapping[str, object]]] = []
        self.closed: list[str] = []
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0

    def factory(self, url: str) -> _RecorderClient:
        """A client bound to ``url``, sharing this recorder's state."""
        return _RecorderClient(self, url)

    @property
    def urls(self) -> list[str]:
        """Every URL a copy was delivered to, in delivery order."""
        return [url for url, _ in self.sent]


class _RecorderClient:
    """One peer's ``POST /v1/gossip``, recorded by a :class:`_Recorder`."""

    def __init__(self, recorder: _Recorder, url: str) -> None:
        self.recorder = recorder
        self.url = url

    def gossip(self, envelope: Mapping[str, object]) -> Mapping[str, object]:
        with self.recorder.lock:
            self.recorder.active += 1
            self.recorder.peak = max(self.recorder.peak, self.recorder.active)
        try:
            if self.recorder.delay:
                time.sleep(self.recorder.delay)
            if self.url in self.recorder.fail:
                raise GossipError(f"connection refused ({self.url})")
            with self.recorder.lock:
                self.recorder.sent.append((self.url, dict(envelope)))
            return {"network": DEVNET.network_id, "duplicate": False}
        finally:
            with self.recorder.lock:
                self.recorder.active -= 1

    def close(self) -> None:
        self.recorder.closed.append(self.url)


def _envelope() -> GossipEnvelope:
    """A signed peer envelope; a transport test does not care what it carries."""
    return sign_envelope(
        FAUCET, network=DEVNET.network_id, kind=GossipKind.PEER, payload={"url": "http://x"}
    )


def _sender(factory: Callable[[str], GossipClient] | None = None) -> NodeService:
    """A devnet node with two trusted peers and, optionally, a relay transport."""
    service = NodeService.open(DEVNET)
    service.peers.add(PEER_A, now=service.clock(), trusted=True)
    service.peers.add(PEER_B, now=service.clock(), trusted=True)
    if factory is not None:
        service.relay_client = factory
    return service


def test_broadcast_delivers_one_verbatim_copy_per_peer() -> None:
    recorder = _Recorder()
    envelope = _envelope()
    report = broadcast(envelope, fanout=[PEER_A, PEER_B], client_for=recorder.factory)
    assert report == BroadcastReport(sent=(PEER_A, PEER_B), failed=())
    assert report.delivered == 2
    assert report.attempted == 2
    assert recorder.urls == [PEER_A, PEER_B]
    for _url, body in recorder.sent:
        # Forwarded verbatim: the origin's signature still verifies, so a relay
        # can neither forge an object nor launder someone else's.
        delivered = GossipEnvelope.model_validate(body)
        assert delivered.signature == envelope.signature
        assert delivered.sender == envelope.sender
        verify_envelope(delivered, network=DEVNET.network_id, public_key=FAUCET.public_key_hex)
    # A long-lived node closes each one-shot client, or it leaks a pool per
    # gossiped object.
    assert recorder.closed == [PEER_A, PEER_B]


def test_broadcast_never_dials_the_sender_or_a_peer_twice() -> None:
    recorder = _Recorder()
    report = broadcast(
        _envelope(),
        fanout=[PEER_A, PEER_A, PEER_B, PEER_C],
        client_for=recorder.factory,
        exclude=(PEER_C,),
    )
    assert report.sent == (PEER_A, PEER_B)
    assert recorder.urls == [PEER_A, PEER_B]


def test_broadcast_with_an_empty_plan_dials_nothing() -> None:
    recorder = _Recorder()
    report = broadcast(_envelope(), fanout=[], client_for=recorder.factory)
    assert report == BroadcastReport(sent=(), failed=())
    assert recorder.sent == []


def test_broadcast_reports_a_down_peer_instead_of_raising() -> None:
    recorder = _Recorder(fail=frozenset({PEER_B}))
    report = broadcast(_envelope(), fanout=[PEER_A, PEER_B], client_for=recorder.factory)
    assert report.sent == (PEER_A,)
    assert [url for url, _ in report.failed] == [PEER_B]
    assert "connection refused" in report.failed[0][1]
    # A client is closed even when its request failed.
    assert recorder.closed == [PEER_A, PEER_B]


def test_broadcast_treats_a_client_it_cannot_build_as_a_failure() -> None:
    """Re-vetting a peer at send time can refuse it; that must not fail the send."""
    recorder = _Recorder()

    def factory(url: str) -> GossipClient:
        if url == PEER_B:
            raise GossipError("peer url no longer resolves to a public address")
        return _RecorderClient(recorder, url)

    report = broadcast(_envelope(), fanout=[PEER_A, PEER_B], client_for=factory)
    assert report.sent == (PEER_A,)
    assert [url for url, _ in report.failed] == [PEER_B]


def test_broadcast_does_not_exceed_its_concurrency_cap() -> None:
    recorder = _Recorder(delay=0.02)
    targets = [f"http://127.0.0.1:{8700 + index}" for index in range(8)]
    report = broadcast(_envelope(), fanout=targets, client_for=recorder.factory, concurrency=2)
    assert len(report.sent) == len(targets)
    assert recorder.peak <= 2


def _transfer(service: NodeService) -> tuple[Any, GossipEnvelope]:
    """A faucet transfer signed into a transaction envelope, and the transaction."""
    tx = WalletService(DEVNET, service.chain.state).build_transfer(FAUCET, MINER_ADDRESS, 5_000)
    payload = {"transaction": tx.model_dump(mode="json", by_alias=True)}
    envelope = sign_envelope(
        FAUCET, network=DEVNET.network_id, kind=GossipKind.TRANSACTION, payload=payload
    )
    return tx, envelope


def test_handle_gossip_relays_an_applied_object_to_its_fanout() -> None:
    recorder = _Recorder()
    sender = _sender(recorder.factory)
    tx, envelope = _transfer(sender)
    result = sender.handle_gossip(envelope)
    assert result.duplicate is False
    assert set(result.fanout) == {PEER_A, PEER_B}
    assert recorder.urls == [PEER_A, PEER_B]
    relayed = GossipEnvelope.model_validate(recorder.sent[0][1])
    verify_envelope(relayed, network=DEVNET.network_id, public_key=FAUCET.public_key_hex)
    # What the peer receives is the object itself: it applies at a node that
    # never saw the original envelope from the wallet.
    receiver = NodeService.open(DEVNET)
    receiver.apply_gossip(relayed)
    assert txid(tx) in receiver.mempool.transactions
    assert object_id_of(GossipKind.TRANSACTION, relayed.payload) == result.object_id
    sender.close()
    receiver.close()


def test_the_gossip_route_answers_before_it_relays() -> None:
    """The HTTP caller is told what happened to *its* object, not to the fanout."""
    recorder = _Recorder(fail=frozenset({PEER_B}))
    sender = _sender(recorder.factory)
    _tx, envelope = _transfer(sender)
    with client_for(create_app(sender)) as client:
        response = client.post("/v1/gossip", json=envelope.model_dump(mode="json"))
    assert response.status_code == 200, response.text
    assert response.json()["duplicate"] is False
    assert set(response.json()["fanout"]) == {PEER_A, PEER_B}
    # One unreachable peer did not turn an accepted object into a client error.
    assert recorder.urls == [PEER_A]
    sender.close()


def test_a_duplicate_is_not_relayed_a_second_time() -> None:
    """Two nodes that both hold an object must not echo it back and forth."""
    recorder = _Recorder()
    sender = _sender(recorder.factory)
    _tx, envelope = _transfer(sender)
    first = sender.handle_gossip(envelope)
    second = sender.handle_gossip(envelope)
    assert (first.duplicate, second.duplicate) == (False, True)
    assert recorder.urls == [PEER_A, PEER_B]
    # The plan is still reported -- the fanout is what the node *would* use -- it
    # simply is not dialled again.
    assert set(second.fanout) == set(first.fanout)
    sender.close()


def test_a_node_with_no_transport_plans_a_fanout_and_sends_nothing() -> None:
    """The default service relays nothing: a transport is injected, never assumed."""
    sender = _sender()
    _tx, envelope = _transfer(sender)
    result = sender.handle_gossip(envelope)
    assert set(result.fanout) == {PEER_A, PEER_B}
    assert result.duplicate is False
    sender.close()


def test_relaying_can_be_turned_off() -> None:
    recorder = _Recorder()
    sender = _sender(recorder.factory)
    sender.relay_enabled = False
    _tx, envelope = _transfer(sender)
    sender.handle_gossip(envelope)
    assert recorder.sent == []
    sender.close()


def test_a_relayed_object_reaches_another_nodes_mempool() -> None:
    """The two-node case from the audit, without sockets: A applies, B receives.

    ``HttpPeerClient`` over an in-process ASGI transport is the real client and
    the real ``POST /v1/gossip`` route; only the socket is missing.
    """
    receiver = NodeService.open(DEVNET)
    app = create_app(receiver)
    built: list[HttpPeerClient] = []

    def factory(url: str) -> GossipClient:
        client = HttpPeerClient(url, client=client_for(app))
        built.append(client)
        return client

    sender = _sender(factory)
    tx, envelope = _transfer(sender)
    result = sender.handle_gossip(envelope)
    assert result.duplicate is False
    # Both planned peers were dialled, and the transaction is in B's mempool
    # because of the relay -- B never saw the wallet's envelope by any other
    # route, and its own peer table is empty.
    assert [client.base_url for client in built] == [PEER_A, PEER_B]
    assert txid(tx) in receiver.mempool.transactions
    assert receiver.peers.snapshot() == ()
    sender.close()
    receiver.close()


def test_a_peer_that_cannot_be_relayed_to_is_banned_by_the_failures() -> None:
    """Relay failures are scored against the peer, and the sender is not punished."""
    recorder = _Recorder(fail=frozenset({PEER_B}))
    sender = _sender(recorder.factory)
    for index in range(MAX_PEER_FAILURES):
        # Distinct objects, so each one is fresh and each one is relayed once.
        envelope = sign_envelope(
            FAUCET,
            network=DEVNET.network_id,
            kind=GossipKind.PEER,
            payload={"url": f"http://peer{index + 7}.example"},
        )
        assert sender.handle_gossip(envelope).duplicate is False
    assert recorder.urls == [PEER_A] * MAX_PEER_FAILURES
    record = sender.peers.get(PEER_B)
    assert record is not None
    assert record.failures == MAX_PEER_FAILURES
    assert sender.peers.is_banned(PEER_B, now=sender.clock())
    # And the peer that answered has a clean record.
    assert sender.peers.get(PEER_A).failures == 0  # type: ignore[union-attr]
    sender.close()
