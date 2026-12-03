"""Gossip envelopes, dedupe, fanout and the peer table."""

from __future__ import annotations

import random
from typing import Any

import pytest

from sccp.bridge import cancel_id, sign_cancel
from sccp.chain.block import block_hash
from sccp.chain.genesis import faucet_keypair
from sccp.chain.tx import txid
from sccp.config import DEVNET, TESTNET
from sccp.crypto.address import encode_address
from sccp.crypto.pq import hybrid_keypair_from_seed
from sccp.errors import GossipError
from sccp.node.app import create_app
from sccp.node.p2p import (
    BAN_SECONDS,
    MAX_PEER_FAILURES,
    MAX_PEER_IDLE_SECONDS,
    GossipCache,
    GossipKind,
    PeerRecord,
    PeerTable,
    choose_fanout,
    envelope_payload,
    object_id_of,
    sign_envelope,
    validate_peer_url,
    verify_envelope,
)
from sccp.node.service import NodeService
from sccp.transport import client_for
from sccp.wallet.service import WalletService

BOB = hybrid_keypair_from_seed(bytes([7]) * 32)
BOB_ADDRESS = encode_address(BOB.public_key_bytes, DEVNET)
FAUCET = faucet_keypair("devnet")
MINER = hybrid_keypair_from_seed(bytes([9]) * 32)
MINER_ADDRESS = encode_address(MINER.public_key_bytes, DEVNET)


def _node() -> NodeService:
    return NodeService.open(DEVNET)


def test_envelope_roundtrip() -> None:
    envelope = sign_envelope(
        BOB, network="devnet", kind=GossipKind.PEER, payload={"url": "http://bob"}
    )
    assert envelope.sender == BOB_ADDRESS
    assert envelope.kind is GossipKind.PEER
    verify_envelope(envelope, network="devnet", public_key=BOB.public_key_hex)


def test_envelope_payload_is_canonical() -> None:
    body = envelope_payload("devnet", GossipKind.TRANSACTION, {"b": 1, "a": 2}, BOB_ADDRESS)
    assert body == {
        "network": "devnet",
        "kind": "transaction",
        "payload": {"b": 1, "a": 2},
        "sender": BOB_ADDRESS,
    }


def test_envelope_for_another_network_is_rejected() -> None:
    envelope = sign_envelope(BOB, network="devnet", kind=GossipKind.PEER, payload={"url": "x"})
    with pytest.raises(GossipError, match="network"):
        verify_envelope(envelope, network="testnet", public_key=BOB.public_key_hex)


def test_tampered_payload_breaks_the_signature() -> None:
    envelope = sign_envelope(BOB, network="devnet", kind=GossipKind.PEER, payload={"url": "x"})
    tampered = envelope.model_copy(update={"payload": {"url": "http://evil"}})
    with pytest.raises(GossipError, match="bad signature"):
        verify_envelope(tampered, network="devnet", public_key=BOB.public_key_hex)


def test_relabelled_kind_breaks_the_signature() -> None:
    envelope = sign_envelope(BOB, network="devnet", kind=GossipKind.PEER, payload={"url": "x"})
    relabelled = envelope.model_copy(update={"kind": GossipKind.BLOCK})
    with pytest.raises(GossipError, match="bad signature"):
        verify_envelope(relabelled, network="devnet", public_key=BOB.public_key_hex)


def test_non_hex_signature_and_key_are_rejected() -> None:
    envelope = sign_envelope(BOB, network="devnet", kind=GossipKind.PEER, payload={"url": "x"})
    broken = envelope.model_copy(update={"signature": "zz"})
    with pytest.raises(GossipError, match="not hex"):
        verify_envelope(broken, network="devnet", public_key=BOB.public_key_hex)
    with pytest.raises(GossipError, match="cannot verify"):
        verify_envelope(envelope, network="devnet", public_key="not-hex")


def test_block_and_proof_ids_are_recomputed(
    signed_match: Any, devnet_chain: Any, mine_block: Any
) -> None:
    proof = signed_match.proof
    document = {"proof": proof.model_dump(mode="json")}
    # A proof has no single signature and its proof_id covers only public
    # fields, so the gossip id is the digest of the whole signed proof.
    assert object_id_of(GossipKind.PROOF, document) != proof.proof_id
    # Recomputed from content, so two independent dumps agree.
    copy = {"proof": proof.model_dump(mode="json")}
    assert object_id_of(GossipKind.PROOF, document) == object_id_of(GossipKind.PROOF, copy)
    miner = hybrid_keypair_from_seed(bytes([3]) * 32)
    block = mine_block(devnet_chain, miner)
    payload = {"block": block.model_dump(mode="json")}
    assert object_id_of(GossipKind.BLOCK, payload) == block_hash(block.header)
    assert object_id_of(GossipKind.PEER, {"url": "http://a"}) == "http://a"


def test_transaction_object_id_binds_the_signature(devnet_chain: Any) -> None:
    tx = WalletService(DEVNET, devnet_chain.state).build_transfer(
        faucet_keypair("devnet"), BOB_ADDRESS, 1_000
    )
    document = {"transaction": tx.model_dump(mode="json", by_alias=True)}
    assert object_id_of(GossipKind.TRANSACTION, document) != txid(tx)
    copy = {"transaction": tx.model_dump(mode="json", by_alias=True)}
    assert object_id_of(GossipKind.TRANSACTION, document) == object_id_of(
        GossipKind.TRANSACTION, copy
    )


def test_object_id_rejects_malformed_payloads() -> None:
    with pytest.raises(GossipError, match="cannot compute"):
        object_id_of(GossipKind.PROOF, {"proof": {"nope": True}})
    with pytest.raises(GossipError, match="needs a url"):
        object_id_of(GossipKind.PEER, {})
    with pytest.raises(GossipError, match="cannot compute"):
        object_id_of(GossipKind.TRANSACTION, {"transaction": {"nope": True}})
    with pytest.raises(GossipError, match="cannot compute"):
        object_id_of(GossipKind.CANCEL, {"cancel": {"nope": True}})


def test_a_cancel_id_binds_the_signature_so_a_forger_cannot_burn_it() -> None:
    """The body of a cancel is public, so the relayed id has to cover the signature.

    ``cancel_id`` is only the digest the maker signs; the gossip object id is
    that digest hashed with the signature. If it were the digest alone, any
    relayer could post a cancel with a garbage signature, burn the id in every
    peer's dedupe cache, and have the maker's real cancel dropped as a duplicate.
    """
    cancel = sign_cancel(BOB, DEVNET, order="ab" * 32)
    genuine = object_id_of(GossipKind.CANCEL, {"cancel": cancel.model_dump(mode="json")})
    # Same shape and length, different bytes: only the signature could be forged.
    forged = cancel.model_copy(update={"signature": "00" * (len(cancel.signature) // 2)})
    burnt = object_id_of(GossipKind.CANCEL, {"cancel": forged.model_dump(mode="json")})
    assert genuine != burnt
    assert genuine != cancel_id(cancel)
    # A retry of the maker's own cancel is the same id, so it still dedupes.
    assert object_id_of(GossipKind.CANCEL, {"cancel": cancel.model_dump(mode="json")}) == genuine


def test_a_transaction_id_binds_the_signature_so_a_forger_cannot_burn_it(
    devnet_chain: Any,
) -> None:
    """A txid covers the body but not the signature, so the gossip id adds it.

    Any relayer can copy a transaction's body, substitute a garbage signature
    and POST it: the node refuses it, but if the id had been the bare txid the
    refusal would have recorded the genuine transaction's id, and the wallet's
    real submission would then be dropped as a duplicate. Hashing the signature
    in means the forgery has an id of its own.
    """
    tx = WalletService(DEVNET, devnet_chain.state).build_transfer(
        faucet_keypair("devnet"), BOB_ADDRESS, 1_000
    )
    genuine = object_id_of(
        GossipKind.TRANSACTION, {"transaction": tx.model_dump(mode="json", by_alias=True)}
    )
    assert tx.signature is not None
    forged = tx.model_copy(update={"signature": "00" * (len(tx.signature) // 2)})
    burnt = object_id_of(
        GossipKind.TRANSACTION, {"transaction": forged.model_dump(mode="json", by_alias=True)}
    )
    # Only the signature differs, and the txid does not cover it...
    assert txid(forged) == txid(tx)
    # ...so the gossip id has to.
    assert burnt != genuine


def test_a_proof_id_binds_the_whole_proof_so_a_forgery_cannot_burn_it(signed_match: Any) -> None:
    """``proof_id`` is a digest of public fields, so it cannot be the dedupe id.

    ``domain_hex(Domain.PROOF, {game_hash, match_id, winner})`` uses only values
    a loser, a relay or the winner's own node already knows, so anyone can mint a
    *claim* to a real proof's id. An id read from that claim would let a bogus
    proof burn the genuine one in every peer's cache; the gossip id is the
    digest of the whole signed proof instead, so a copy whose PGN, result or
    signatures differ has an id of its own.
    """
    proof = signed_match.proof
    genuine = object_id_of(GossipKind.PROOF, {"proof": proof.model_dump(mode="json")})
    # Same claimed proof_id, different body: the PGN is not covered by it.
    forged = proof.model_copy(update={"pgn": "1. e4 e5 2. Ke2"})
    assert forged.proof_id == proof.proof_id
    burnt = object_id_of(GossipKind.PROOF, {"proof": forged.model_dump(mode="json")})
    assert burnt != genuine
    # The same transformation on the other signed half is covered too.
    unsigned = proof.model_copy(update={"result_signatures": {}})
    assert object_id_of(GossipKind.PROOF, {"proof": unsigned.model_dump(mode="json")}) != genuine


def test_a_relayed_cancel_that_cannot_apply_is_a_no_op() -> None:
    """One bad relayed cancel must not raise and cost the rest of a batch."""
    service = _node()
    try:
        unknown = sign_cancel(BOB, DEVNET, order="cd" * 32)
        assert service.apply_cancel(unknown) is False
        # A cancel from the wrong key for an order this node does hold is
        # refused by the book, not by an exception out of apply_cancel.
        other = sign_cancel(MINER, DEVNET, order="cd" * 32)
        assert service.apply_cancel(other) is False
    finally:
        service.close()


def test_peer_table_add_and_refresh() -> None:
    table = PeerTable()
    record = table.add("http://a", address=BOB_ADDRESS, height=3, now=10)
    assert len(table) == 1
    assert "http://a" in table
    assert table.get("http://a") is record
    assert record.height == 3 and record.last_seen == 10
    table.add("http://a", height=1, now=5)
    assert record.height == 3 and record.last_seen == 10
    table.remove("http://a")
    assert len(table) == 0
    assert "http://a" not in table
    assert table.get("http://a") is None


def test_peer_table_rejects_empty_url_and_overflows() -> None:
    with pytest.raises(GossipError, match="empty"):
        PeerTable().add("")
    table = PeerTable(max_peers=1)
    table.add("http://a")
    with pytest.raises(GossipError, match="full"):
        table.add("http://b")


def test_peer_urls_are_validated_before_they_reach_the_table() -> None:
    assert validate_peer_url("https://node.example.org") == "https://node.example.org"
    assert validate_peer_url("http://node.example.org:8645/") == "http://node.example.org:8645"
    assert validate_peer_url("http://127.0.0.1:8645", allow_private=True) == (
        "http://127.0.0.1:8645"
    )
    cases: list[tuple[str, str]] = [
        ("", "empty"),
        ("node.example.org", "http or https"),
        ("file:///etc/passwd", "http or https"),
        ("http://", "names no host"),
        ("http://user:pass@node.example.org", "credentials"),
        ("http://node.example.org/?x=1", "query"),
        ("http://node.example.org/#frag", "fragment"),
        ("http://node.example.org:99999", "bad port"),
        ("http://node .example.org", "whitespace"),
        ("http://" + "a" * 300, "longer than"),
        # The classic SSRF targets: a gossiped URL must not be an internal one.
        ("http://169.254.169.254/latest/meta-data/", "private address"),
        ("http://127.0.0.1:8645", "private address"),
        ("http://10.0.0.5:8645", "private address"),
        ("http://[::1]:8645", "private address"),
        ("http://localhost:8645", "private address"),
    ]
    for url, message in cases:
        with pytest.raises(GossipError, match=message):
            validate_peer_url(url)


def test_a_gossiped_peer_url_is_refused_but_an_operators_is_not() -> None:
    table = PeerTable()
    with pytest.raises(GossipError, match="private address"):
        table.add("http://169.254.169.254/latest/meta-data/", now=1)
    assert len(table) == 0
    record = table.add("http://127.0.0.1:8645/", now=1, trusted=True)
    assert record.url == "http://127.0.0.1:8645" and record.trusted


def test_failures_ban_a_peer_until_the_ban_expires() -> None:
    table = PeerTable()
    table.add("http://a", trusted=True)
    for attempt in range(MAX_PEER_FAILURES - 1):
        table.record_failure("http://a", now=attempt)
    assert not table.is_banned("http://a", now=0)
    record = table.record_failure("http://a", now=10)
    assert record is not None
    assert record.banned_until == 10 + BAN_SECONDS
    assert table.is_banned("http://a", now=10 + BAN_SECONDS - 1)
    assert not table.is_banned("http://a", now=10 + BAN_SECONDS)
    assert [peer.url for peer in table.eligible(now=10)] == []
    assert [peer.url for peer in table.eligible(now=10 + BAN_SECONDS)] == ["http://a"]
    table.record_success("http://a", height=4, now=10 + BAN_SECONDS)
    assert record.failures == 0 and record.banned_until == 0 and record.height == 4


def test_record_failure_survives_a_full_table() -> None:
    table = PeerTable(max_peers=2)
    table.add("http://trusted", trusted=True, now=10)
    table.add("http://junk", now=10)
    # A failure for an unknown peer must still be counted: the table makes room by
    # evicting the untrusted entry (never the one the operator named).
    record = table.record_failure("http://elsewhere", now=10)
    assert record is not None and record.failures == 1
    assert "http://elsewhere" in table
    assert "http://trusted" in table
    assert "http://junk" not in table


def test_a_table_full_of_trusted_peers_gives_up_instead_of_raising() -> None:
    table = PeerTable(max_peers=1)
    table.add("http://trusted", trusted=True, now=10)
    assert table.record_failure("http://elsewhere", now=10) is None
    assert table.record_success("http://elsewhere", now=10) is None
    assert [record.url for record in table.records.values()] == ["http://trusted"]


def test_idle_peers_are_forgotten_but_trusted_ones_are_not() -> None:
    table = PeerTable()
    table.add("http://gossiped", now=10)
    table.add("http://trusted", now=10, trusted=True)
    later = 10 + MAX_PEER_IDLE_SECONDS + 1
    assert table.forget_idle(now=later) == ("http://gossiped",)
    assert "http://trusted" in table
    assert [record.url for record in table.eligible(now=later)] == ["http://trusted"]
    # Room freed by the sweep is room a new peer can take.
    table.add("http://fresh", now=later)
    assert "http://fresh" in table


def test_only_trusted_peers_receive_fanout() -> None:
    table = PeerTable()
    table.add("http://gossiped", now=10)
    table.add("http://trusted", now=10, trusted=True)
    assert [record.url for record in table.eligible(now=10)] == ["http://trusted"]


def test_gossip_cache_remembers_and_evicts_per_kind() -> None:
    cache = GossipCache(max_entries=2)
    assert cache.check_and_add(GossipKind.PEER, "a", now=1)
    assert not cache.check_and_add(GossipKind.PEER, "a", now=2)
    assert cache.check_and_add(GossipKind.PEER, "b")
    assert cache.check_and_add(GossipKind.BLOCK, "a")
    assert len(cache) == 3
    # A flood of peer urls cannot evict a block id: each kind has its own bound.
    assert cache.check_and_add(GossipKind.PEER, "c")
    assert set(cache.seen["peer"]) == {"b", "c"}
    assert cache.check_and_add(GossipKind.BLOCK, "a") is False
    # Seeing an id again refreshes it, so the least recently seen entry goes first.
    fresh = GossipCache(max_entries=2)
    fresh.check_and_add(GossipKind.BLOCK, "a", now=1)
    fresh.check_and_add(GossipKind.BLOCK, "b", now=2)
    fresh.check_and_add(GossipKind.BLOCK, "a", now=3)
    fresh.check_and_add(GossipKind.BLOCK, "c", now=4)
    assert set(fresh.seen["block"]) == {"a", "c"}


def test_the_cache_forgets_ids_that_were_not_applied() -> None:
    """``forget`` is the undo for a refused object, and a no-op when there is nothing to undo."""
    cache = GossipCache()
    cache.check_and_add(GossipKind.TRANSACTION, "ab", now=1)
    cache.forget(GossipKind.TRANSACTION, "ab")
    assert len(cache) == 0
    # The next envelope for the same id is new again, not a duplicate.
    assert cache.check_and_add(GossipKind.TRANSACTION, "ab", now=2)
    # Other kinds are untouched, and forgetting an unknown id does not raise.
    cache.check_and_add(GossipKind.PROOF, "ab", now=2)
    cache.forget(GossipKind.BLOCK, "ab")
    cache.forget(GossipKind.PEER, "never-seen")
    assert set(cache.seen[GossipKind.PROOF]) == {"ab"}


def test_fanout_excludes_the_sender_and_samples() -> None:
    peers = [PeerRecord(url=f"http://{index}") for index in range(6)]
    everyone = choose_fanout(peers, rng=random.Random(1), count=10)
    assert everyone == tuple(sorted(peer.url for peer in peers))
    sampled = choose_fanout(peers, rng=random.Random(1), count=2, exclude=["http://0"])
    assert len(sampled) == 2
    assert "http://0" not in sampled
    again = choose_fanout(peers, rng=random.Random(1), count=2, exclude=["http://0"])
    assert sampled == again


def test_envelopes_cannot_be_replayed_on_another_network() -> None:
    envelope = sign_envelope(
        BOB, network=TESTNET.network_id, kind=GossipKind.PEER, payload={"url": "http://b"}
    )
    with pytest.raises(GossipError, match="testnet"):
        verify_envelope(envelope, network=DEVNET.network_id, public_key=BOB.public_key_hex)


# --- the node's gossip endpoint ---------------------------------------------


def test_gossip_peer_envelopes_dedupe_and_apply() -> None:
    service = _node()
    for index in range(3):
        service.peers.add(f"http://peer-{index}", trusted=True)
    envelope = sign_envelope(
        FAUCET, network="devnet", kind=GossipKind.PEER, payload={"url": "http://new.example"}
    )
    with client_for(create_app(service)) as client:
        first = client.post("/v1/gossip", json=envelope.model_dump(mode="json"))
        second = client.post("/v1/gossip", json=envelope.model_dump(mode="json"))
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["duplicate"] is False
    assert body["object_id"] == "http://new.example"
    # Only the operator-named peers are relayed to; the gossiped URL is not.
    assert tuple(body["fanout"]) == ("http://peer-0", "http://peer-1", "http://peer-2")
    assert second.json()["duplicate"] is True
    assert "http://new.example" in service.peers
    assert service.peers.get("http://new.example").trusted is False  # type: ignore[union-attr]
    excluded = service.handle_gossip(
        sign_envelope(
            FAUCET, network="devnet", kind=GossipKind.PEER, payload={"url": "http://z.example"}
        ),
        peer="http://peer-1",
    )
    assert "http://peer-1" not in excluded.fanout
    service.close()


def test_a_peer_envelope_from_an_unknown_sender_is_refused() -> None:
    service = _node()
    service.peers.add("http://peer-0", trusted=True)
    envelope = sign_envelope(
        MINER, network="devnet", kind=GossipKind.PEER, payload={"url": "http://junk.example"}
    )
    with client_for(create_app(service)) as client:
        refused = client.post("/v1/gossip", json=envelope.model_dump(mode="json"))
    assert refused.status_code == 400
    assert "no public key" in refused.json()["detail"]
    assert "http://junk.example" not in service.peers
    service.close()


def test_a_peer_envelope_may_advertise_a_private_host_only_from_an_operator() -> None:
    service = _node()
    envelope = sign_envelope(
        FAUCET,
        network="devnet",
        kind=GossipKind.PEER,
        payload={"url": "http://169.254.169.254/latest/meta-data/"},
    )
    with client_for(create_app(service)) as client:
        refused = client.post("/v1/gossip", json=envelope.model_dump(mode="json"))
    assert refused.status_code == 400
    assert "private address" in refused.json()["detail"]
    assert len(service.peers) == 0
    service.close()


def test_gossip_relays_transactions_for_registered_senders() -> None:
    service = _node()
    tx = WalletService(DEVNET, service.chain.state).build_transfer(FAUCET, MINER_ADDRESS, 5_000)
    envelope = sign_envelope(
        FAUCET,
        network="devnet",
        kind=GossipKind.TRANSACTION,
        payload={"transaction": tx.model_dump(mode="json", by_alias=True)},
    )
    with client_for(create_app(service)) as client:
        result = client.post("/v1/gossip", json=envelope.model_dump(mode="json"))
    assert result.status_code == 200, result.text
    assert result.json()["object_id"] == object_id_of(
        GossipKind.TRANSACTION, {"transaction": tx.model_dump(mode="json", by_alias=True)}
    )
    assert len(service.mempool.transactions) == 1
    service.close()


def test_gossip_rejects_bad_signatures_and_foreign_networks() -> None:
    service = _node()
    envelope = sign_envelope(
        FAUCET, network="devnet", kind=GossipKind.PEER, payload={"url": "http://x"}
    )
    tampered = envelope.model_copy(update={"payload": {"url": "http://y"}})
    with client_for(create_app(service)) as client:
        bad_signature = client.post("/v1/gossip", json=tampered.model_dump(mode="json"))
    assert bad_signature.status_code == 400
    foreign = envelope.model_copy(update={"network": TESTNET.network_id})
    with pytest.raises(GossipError, match="testnet"):
        service.handle_gossip(foreign)
    service.close()


def test_gossip_verifies_envelopes_against_an_explicit_key() -> None:
    service = _node()
    envelope = sign_envelope(
        MINER, network="devnet", kind=GossipKind.PEER, payload={"url": "http://k"}
    )
    result = service.handle_gossip(envelope, public_key=MINER.public_key_hex)
    assert result.object_id == "http://k"
    service.close()


def test_a_refused_envelope_does_not_burn_its_object_id() -> None:
    """The cache records what this node applied, not what it was offered.

    A ``peer`` envelope from a sender the node cannot verify is refused, and the
    URL in it is the object id, so the honest envelope for the same URL carries
    the same id. If the refusal were recorded, the genuine advertisement would be
    dropped as a duplicate -- anyone could suppress a peer with one POST. The
    same envelope shape is what makes ``/v1/gossip`` a suppression primitive, so
    the regression is cheapest to pin here.
    """
    service = _node()
    refused = sign_envelope(
        MINER, network="devnet", kind=GossipKind.PEER, payload={"url": "http://honest.example"}
    )
    accepted = sign_envelope(
        FAUCET, network="devnet", kind=GossipKind.PEER, payload={"url": "http://honest.example"}
    )
    with client_for(create_app(service)) as client:
        first = client.post("/v1/gossip", json=refused.model_dump(mode="json"))
        second = client.post("/v1/gossip", json=accepted.model_dump(mode="json"))
    assert first.status_code == 400
    assert second.status_code == 200, second.text
    assert second.json()["duplicate"] is False
    assert "http://honest.example" in service.peers
    service.close()


def test_a_rejected_transaction_does_not_burn_the_wallets_copy() -> None:
    """The end-to-end shape of the burn: forge, get refused, then deliver the real one."""
    service = _node()
    tx = WalletService(DEVNET, service.chain.state).build_transfer(FAUCET, MINER_ADDRESS, 5_000)
    assert tx.signature is not None
    forged = tx.model_copy(update={"signature": "00" * (len(tx.signature) // 2)})
    forged_envelope = sign_envelope(
        MINER,
        network="devnet",
        kind=GossipKind.TRANSACTION,
        payload={"transaction": forged.model_dump(mode="json", by_alias=True)},
    )
    honest_envelope = sign_envelope(
        FAUCET,
        network="devnet",
        kind=GossipKind.TRANSACTION,
        payload={"transaction": tx.model_dump(mode="json", by_alias=True)},
    )
    with client_for(create_app(service)) as client:
        refused = client.post("/v1/gossip", json=forged_envelope.model_dump(mode="json"))
        accepted = client.post("/v1/gossip", json=honest_envelope.model_dump(mode="json"))
    assert refused.status_code == 400
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["duplicate"] is False
    assert list(service.mempool.transactions) == [txid(tx)]
    service.close()


def test_the_gossip_route_spends_the_write_budget() -> None:
    """``/v1/gossip`` is a write route: one envelope costs one token, like ``/v1/tx``."""
    service = _node()
    service.guard.burst = 1
    service.guard.rate = 0.001
    envelope = sign_envelope(
        FAUCET, network="devnet", kind=GossipKind.PEER, payload={"url": "http://budget.example"}
    )
    with client_for(create_app(service)) as client:
        first = client.post("/v1/gossip", json=envelope.model_dump(mode="json"))
        second = client.post("/v1/gossip", json=envelope.model_dump(mode="json"))
    assert first.status_code == 200, first.text
    assert second.status_code == 429
    assert "too many requests" in second.json()["detail"]
    service.close()
