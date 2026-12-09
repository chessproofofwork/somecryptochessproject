"""Peer hardening: SSRF shapes, table diversity, bounded orphans, paged sync."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from sccp import peer_url
from sccp.chain.chain import MAX_ORPHANS, Chain
from sccp.errors import GossipError
from sccp.node.discovery import (
    SeedList,
    discover,
    load_seed_lists,
    load_seeds,
    seeds_from_document,
    vet_peer,
)
from sccp.node.p2p import (
    PeerClient,
    PeerTable,
    fetch_blocks,
    is_private_host,
    peer_bucket,
    validate_peer_url,
)
from sccp.node.service import HttpPeerClient


@pytest.mark.parametrize(
    "url",
    [
        "http://0.0.0.0:8645",
        "http://[::]:8645",
        "http://[::ffff:127.0.0.1]:8645",
        "http://[::ffff:169.254.169.254]:8645",
        "http://[fe80::1%25eth0]:8645",
        "http://[fd00::1]:8645",
    ],
)
def test_private_address_shapes_are_refused(url: str) -> None:
    with pytest.raises(GossipError, match="private address"):
        validate_peer_url(url)


def test_public_addresses_are_accepted() -> None:
    assert validate_peer_url("http://93.184.216.34:8645") == "http://93.184.216.34:8645"
    assert validate_peer_url("https://[2606:2800:220:1:248:1893:25c8:1946]") == (
        "https://[2606:2800:220:1:248:1893:25c8:1946]"
    )
    assert not is_private_host("node.example.org")


def test_the_url_rules_are_one_object_owned_outside_the_node_package() -> None:
    """``sccp.node.p2p`` re-exports the rule, it does not own it (D-08).

    The light client applies the same check, so a second copy would be a second
    answer waiting to drift; an identity assertion is what keeps the re-export a
    re-export, and it is what lets ``sccp.light`` stay free of ``sccp.node``.
    """
    assert validate_peer_url is peer_url.validate_peer_url
    assert is_private_host is peer_url.is_private_host
    assert peer_bucket is peer_url.peer_bucket


def test_peer_buckets_group_subnets_and_names() -> None:
    assert peer_bucket("http://93.184.216.34:8645") == ("subnet", "93.184.216.0/24")
    assert peer_bucket("http://93.184.216.35:1") == ("subnet", "93.184.216.0/24")
    assert peer_bucket("http://[2606:2800:220:1::1]") == (
        "subnet",
        "2606:2800:220:1::/64",
    )
    assert peer_bucket("http://node.example.org:8645") == ("host", "node.example.org")


def test_the_table_caps_one_host() -> None:
    table = PeerTable()
    table.add("http://alpha.example.org:1")
    table.add("http://alpha.example.org:2")
    with pytest.raises(GossipError, match="host limit"):
        table.add("http://alpha.example.org:3")
    # A different host still fits.
    table.add("http://beta.example.org:1")


def test_the_table_caps_one_subnet() -> None:
    table = PeerTable()
    for port in range(1, 5):
        table.add(f"http://93.184.216.{port}:8645")
    with pytest.raises(GossipError, match="subnet limit"):
        table.add("http://93.184.216.99:8645")
    table.add("http://93.184.217.1:8645")


def test_operator_named_peers_are_exempt_from_the_caps() -> None:
    table = PeerTable()
    for port in range(1, 5):
        table.add(f"http://127.0.0.1:{8600 + port}", trusted=True)
    assert len(table) == 4


def _orphan(chain: Chain, stamp: int) -> Any:
    """The tip block, re-parented onto a hash that will never exist."""
    header = chain.tip.block.header.model_copy(update={"prev_hash": "ab" * 32, "timestamp": stamp})
    return chain.tip.block.model_copy(update={"header": header})


def test_the_orphan_pool_is_bounded_and_ignores_retransmits(live_chain: Any) -> None:
    chain = live_chain.chain
    original = chain.max_orphans
    chain.max_orphans = 3
    try:
        first = _orphan(chain, chain.tip.header.timestamp + 1)
        chain.add_block(first)
        chain.add_block(first)  # a retransmit is still one orphan
        assert chain.pending_orphans() == 1
        for offset in range(2, 10):
            chain.add_block(_orphan(chain, chain.tip.header.timestamp + offset))
        assert chain.pending_orphans() == 3
    finally:
        chain.max_orphans = original
    assert MAX_ORPHANS >= 3


class _PagedClient:
    """A peer that serves ``/v1/blocks`` pages, newest first."""

    def __init__(self, blocks: list[Any]) -> None:
        self.chain_blocks = blocks
        self.calls: list[tuple[int, int | None]] = []

    def status(self) -> dict[str, object]:
        height = self.chain_blocks[-1].height if self.chain_blocks else 0
        return {"network": "devnet", "height": height}

    def block(self, reference: str) -> dict[str, object]:  # pragma: no cover - unused
        raise AssertionError("a paged client must not be asked for one block")

    def blocks(self, *, limit: int, before_height: int | None = None) -> dict[str, object]:
        self.calls.append((limit, before_height))
        older = [
            stored
            for stored in self.chain_blocks
            if before_height is None or stored.height < before_height
        ]
        older.sort(key=lambda stored: stored.height, reverse=True)
        height = self.chain_blocks[-1].height if self.chain_blocks else 0
        return {
            "blocks": [
                {"height": stored.height, "block": stored.block.model_dump(mode="json")}
                for stored in older[:limit]
            ],
            "height": height,
        }


def test_paged_sync_fetches_a_range_in_one_request(live_chain: Any) -> None:
    chain = live_chain.chain
    client = _PagedClient(chain.main_chain())
    blocks = fetch_blocks(client, start_height=1, end_height=3)
    assert [block.header.height for block in blocks] == [1, 2, 3]
    assert len(client.calls) == 1
    assert client.calls[0] == (3, 4)


def test_the_request_budget_returns_a_prefix(live_chain: Any) -> None:
    chain = live_chain.chain
    client = _PagedClient(chain.main_chain())
    blocks = fetch_blocks(client, start_height=1, end_height=3, max_requests=1, page=1)
    assert [block.header.height for block in blocks] == [1]
    assert len(client.calls) == 1
    assert client.calls[0] == (1, 2)


def test_a_page_from_the_wrong_height_is_refused(live_chain: Any) -> None:
    chain = live_chain.chain
    view = {
        "height": 9,
        "block": chain.block_at_height(2).block.model_dump(mode="json"),
    }

    class _Wrong:
        def blocks(self, *, limit: int, before_height: int | None = None) -> dict[str, object]:
            return {"blocks": [view]}

    with pytest.raises(GossipError, match="returned height 9"):
        fetch_blocks(cast("PeerClient", _Wrong()), start_height=1, end_height=3)


def test_a_malformed_page_is_refused() -> None:
    class _Broken:
        def blocks(self, *, limit: int, before_height: int | None = None) -> dict[str, object]:
            return {"blocks": "nope"}

    with pytest.raises(GossipError, match="no blocks below"):
        fetch_blocks(cast("PeerClient", _Broken()), start_height=1, end_height=3)


def test_the_client_pins_the_address_and_keeps_host_and_sni() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"network": "testnet", "height": 1})

    pinned = HttpPeerClient(
        "https://node.example.org:4443",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        pinned_address="93.184.216.34",
    )
    assert pinned.status()["height"] == 1
    request = seen[0]
    assert request.url.host == "93.184.216.34"
    assert request.url.port == 4443
    assert request.headers["host"] == "node.example.org:4443"
    assert request.extensions["sni_hostname"] == "node.example.org"


def test_the_client_refuses_a_private_pin() -> None:
    with pytest.raises(GossipError, match="non-global address"):
        HttpPeerClient("https://node.example.org", pinned_address="127.0.0.1")


PUBLIC_V4 = "93.184.216.34"
PUBLIC_V6 = "2606:2800:220:1:248:1893:25c8:1946"


def _resolver(mapping: dict[str, tuple[str, ...]]) -> Any:
    def resolve(host: str) -> tuple[str, ...]:
        if host in mapping:
            return mapping[host]
        raise GossipError(f"cannot resolve {host}")

    return resolve


def test_vet_peer_accepts_only_public_answers() -> None:
    peer = vet_peer(
        "https://node.example.org:8645",
        resolver=_resolver({"node.example.org": (PUBLIC_V4, PUBLIC_V6)}),
    )
    assert peer.address == PUBLIC_V4
    assert peer.addresses == (PUBLIC_V4, PUBLIC_V6)
    assert vet_peer("http://93.184.216.34:8645", resolver=_resolver({})).address == PUBLIC_V4


@pytest.mark.parametrize(
    "answer",
    [
        ("10.0.0.1",),
        ("127.0.0.1",),
        ("169.254.169.254",),
        ("::1",),
        ("::ffff:127.0.0.1",),
        ("fe80::1%eth0",),
        ("not-an-address",),
        (PUBLIC_V4, "10.0.0.1"),
    ],
)
def test_one_bad_answer_refuses_the_name(answer: tuple[str, ...]) -> None:
    with pytest.raises(GossipError, match="non-global address"):
        vet_peer("https://seed.example.org", resolver=_resolver({"seed.example.org": answer}))


def test_an_empty_answer_is_refused() -> None:
    with pytest.raises(GossipError, match="no addresses"):
        vet_peer("https://seed.example.org", resolver=_resolver({"seed.example.org": ()}))


def test_a_literal_private_seed_is_refused_before_resolution() -> None:
    with pytest.raises(GossipError, match="private address"):
        vet_peer("http://127.0.0.1:8645", resolver=_resolver({}))


def test_discovery_skips_bad_seeds_and_deduplicates() -> None:
    resolver = _resolver(
        {
            "good.example.org": (PUBLIC_V4,),
            "bad.example.org": ("10.0.0.1",),
        }
    )
    peers = discover(
        [
            "https://good.example.org",
            "https://bad.example.org",
            "https://good.example.org/",
            "https://missing.example.org",
        ],
        resolver=resolver,
    )
    assert [peer.url for peer in peers] == ["https://good.example.org"]
    assert isinstance(peers[0], type(peers[0]))


def test_a_seed_document_is_validated() -> None:
    seeds = seeds_from_document(
        {"format": 1, "network": "testnet", "peers": ["https://a.example.org"]}
    )
    assert isinstance(seeds, SeedList)
    assert seeds.network == "testnet" and seeds.urls == ("https://a.example.org",)
    assert seeds_from_document(["https://a.example.org", "https://a.example.org/"]).urls == (
        "https://a.example.org",
    )
    with pytest.raises(GossipError, match="format"):
        seeds_from_document({"format": 2, "peers": []})
    with pytest.raises(GossipError, match="peers"):
        seeds_from_document({"format": 1, "network": "testnet"})
    with pytest.raises(GossipError, match="URL string"):
        seeds_from_document({"format": 1, "network": "testnet", "peers": [7]})
    with pytest.raises(GossipError, match="private address"):
        seeds_from_document({"format": 1, "network": "testnet", "peers": ["http://10.0.0.1"]})
    with pytest.raises(GossipError, match="at most"):
        seeds_from_document(
            {
                "format": 1,
                "network": "testnet",
                "peers": [f"https://n{i}.example.org" for i in range(40)],
            }
        )
    with pytest.raises(GossipError, match="object or a list"):
        seeds_from_document("nope")


def test_a_seed_document_may_name_its_publisher() -> None:
    seeds = seeds_from_document(
        {
            "format": 1,
            "network": "testnet",
            "publisher": "  a node operator  ",
            "updated": 1_796_000_000,
            "peers": ["https://a.example.org"],
        }
    )
    assert seeds.publisher == "a node operator"
    assert seeds.updated == 1_796_000_000
    # The old shape still loads: both fields are optional.
    assert seeds_from_document({"format": 1, "peers": ["https://a.example.org"]}).publisher is None
    with pytest.raises(GossipError, match="publisher"):
        seeds_from_document({"format": 1, "publisher": "", "peers": ["https://a.example.org"]})
    with pytest.raises(GossipError, match="publisher"):
        seeds_from_document({"format": 1, "publisher": 7, "peers": ["https://a.example.org"]})
    with pytest.raises(GossipError, match="256"):
        seeds_from_document(
            {"format": 1, "publisher": "x" * 257, "peers": ["https://a.example.org"]}
        )
    with pytest.raises(GossipError, match="updated"):
        seeds_from_document({"format": 1, "updated": -1, "peers": ["https://a.example.org"]})
    with pytest.raises(GossipError, match="updated"):
        seeds_from_document({"format": 1, "updated": True, "peers": ["https://a.example.org"]})


def test_several_seed_lists_load_side_by_side(tmp_path: Path) -> None:
    """Two publishers' files are two lists, in the order the operator gave them."""
    first = tmp_path / "first.json"
    first.write_text(
        json.dumps(
            {
                "format": 1,
                "network": "testnet",
                "publisher": "alice",
                "peers": ["https://a.example.org"],
            }
        ),
        encoding="utf-8",
    )
    second = tmp_path / "second.json"
    second.write_text(
        json.dumps(
            {
                "format": 1,
                "network": "testnet",
                "publisher": "bob",
                "peers": ["https://b.example.org"],
            }
        ),
        encoding="utf-8",
    )
    lists = load_seed_lists((first, second))
    assert [seeds.publisher for seeds in lists] == ["alice", "bob"]
    assert [url for seeds in lists for url in seeds.urls] == [
        "https://a.example.org",
        "https://b.example.org",
    ]
    with pytest.raises(GossipError, match="cannot read seed list"):
        load_seed_lists((first, tmp_path / "missing.json"))


def test_the_bundled_seed_list_names_its_publisher() -> None:
    seeds = load_seeds()
    assert seeds.publisher, "a bundled list must be attributable to someone"
    assert seeds.updated is not None

    seeds = load_seeds()
    assert seeds.network in {"*", "testnet"}
    assert seeds.urls


def test_seed_file_errors_are_reported(tmp_path: Path) -> None:
    with pytest.raises(GossipError, match="cannot read seed list"):
        load_seeds(tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    with pytest.raises(GossipError, match="not valid JSON"):
        load_seeds(bad)
    listed = tmp_path / "seeds.json"
    listed.write_text(json.dumps({"format": 1, "network": "devnet", "peers": []}), encoding="utf-8")
    assert load_seeds(listed).network == "devnet"
