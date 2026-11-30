"""Roster provenance: the node-side funder/subnet/ASN projection."""

from __future__ import annotations

from typing import Any

import pytest

from sccp.chain.mempool import Mempool
from sccp.chain.state import EpochRecord
from sccp.config import DEVNET
from sccp.errors import GossipError
from sccp.node.provenance import (
    AsnTable,
    ProvenanceIndex,
    endpoint_host,
    subnet_of,
)
from sccp.node.service import NodeService
from sccp.protocol.models import Block, RosterMember, Transaction, TxType


def _address(name: str) -> str:
    return f"sccpt1{name}{'0' * 20}"


def _transfer(sender: str, recipient: str) -> Transaction:
    return Transaction(
        network=DEVNET.network_id,
        type=TxType.TRANSFER,
        sender=sender,
        nonce=0,
        fee=0,
        payload={"to": recipient, "amount": 1},
    )


def _block(transactions: list[Transaction]) -> Block:
    """A Block model is only used for its transactions here."""
    return Block.model_construct(transactions=transactions)


def test_the_first_non_faucet_sender_is_the_funder() -> None:
    index = ProvenanceIndex(
        DEVNET,
        asn_table=AsnTable.from_document(
            {"format": 1, "networks": [{"cidr": "5.9.0.0/16", "asn": 24940}]}
        ),
    )
    index.observe(
        _block(
            [
                _transfer(_address("alice"), _address("bob")),
                _transfer(_address("carol"), _address("bob")),
            ]
        )
    )
    assert index.funder(_address("bob")) == _address("alice")
    assert index.funder(_address("alice")) is None


def test_faucet_and_self_transfers_are_ignored() -> None:
    index = ProvenanceIndex(
        DEVNET,
        asn_table=AsnTable.from_document(
            {"format": 1, "networks": [{"cidr": "5.9.0.0/16", "asn": 24940}]}
        ),
    )
    faucet = index.faucet
    assert faucet is not None
    index.observe(
        _block([_transfer(faucet, _address("bob")), _transfer(_address("bob"), _address("bob"))])
    )
    assert index.funder(_address("bob")) is None
    index.observe(_block([_transfer(_address("alice"), _address("bob"))]))
    assert index.funder(_address("bob")) == _address("alice")


def test_a_reorg_rebuilds_the_links() -> None:
    index = ProvenanceIndex(
        DEVNET,
        asn_table=AsnTable.from_document(
            {"format": 1, "networks": [{"cidr": "5.9.0.0/16", "asn": 24940}]}
        ),
    )
    index.observe(_block([_transfer(_address("alice"), _address("bob"))]))
    index.rebuild([_block([_transfer(_address("carol"), _address("bob"))])])
    assert index.funder(_address("bob")) == _address("carol")


def test_endpoints_contribute_a_subnet_and_asn() -> None:
    table = AsnTable.from_document(
        {"format": 1, "networks": [{"cidr": "5.9.0.0/16", "asn": 24940}]}
    )
    index = ProvenanceIndex(DEVNET, asn_table=table)
    derived = index.lookup("bob", "http://5.9.12.34:8645")
    assert derived.subnet == "5.9.12.0/24"
    assert derived.asn == 24940
    assert subnet_of("2606:2800:220:1:248:1893:25c8:1946") == "2606:2800:220:1::/64"
    assert subnet_of("not-an-address") is None


def test_names_need_a_resolver_and_are_cached() -> None:
    table = AsnTable.from_document(
        {"format": 1, "networks": [{"cidr": "5.9.0.0/16", "asn": 24940}]}
    )
    calls: list[str] = []

    def resolver(host: str) -> tuple[str, ...]:
        calls.append(host)
        return ("5.9.7.7",)

    index = ProvenanceIndex(DEVNET, asn_table=table, resolver=resolver)
    assert index.lookup("bob", "https://miner.example.org").subnet == "5.9.7.0/24"
    assert index.lookup("bob", "https://miner.example.org").asn == 24940
    assert calls == ["miner.example.org"]

    silent = ProvenanceIndex(DEVNET, asn_table=table)
    assert silent.lookup("bob", "https://miner.example.org").subnet is None

    def broken(host: str) -> tuple[str, ...]:
        raise GossipError("no such host")

    failing = ProvenanceIndex(DEVNET, asn_table=table, resolver=broken)
    assert failing.lookup("bob", "https://miner.example.org").subnet is None


def test_endpoint_host_parses_with_and_without_a_scheme() -> None:
    assert endpoint_host("https://Miner.Example.org:8645") == "miner.example.org"
    assert endpoint_host("miner.example.org:8645") == "miner.example.org"
    assert endpoint_host("") is None
    assert endpoint_host(None) is None


def test_the_asn_table_uses_the_longest_prefix() -> None:
    table = AsnTable.from_document(
        {
            "format": 1,
            "networks": [
                {"cidr": "5.9.0.0/16", "asn": 24940, "name": "Hetzner"},
                {"cidr": "5.9.1.0/24", "asn": 64500, "name": "a reseller"},
            ],
        }
    )
    assert table.lookup("5.9.1.9") == 64500
    assert table.lookup("5.9.2.9") == 24940
    assert table.lookup("8.8.8.8") is None
    assert table.lookup("not-an-address") is None


@pytest.mark.parametrize(
    "document",
    [
        "nope",
        {"format": 2, "networks": []},
        {"format": 1, "networks": []},
        {"format": 1, "networks": ["5.9.0.0/16"]},
        {"format": 1, "networks": [{"cidr": "5.9.0.0/16", "asn": 0}]},
        {"format": 1, "networks": [{"cidr": "not-a-network", "asn": 1}]},
        {"format": 1, "networks": [{"cidr": "5.9.0.0/16", "asn": 1, "name": 7}]},
    ],
)
def test_a_bad_asn_table_is_rejected(document: object) -> None:
    with pytest.raises(GossipError):
        AsnTable.from_document(document)


def test_the_bundled_asn_table_loads() -> None:
    table = AsnTable.load()
    assert table.lookup("5.9.0.1") == 24940


def test_the_epoch_view_fills_provenance_without_changing_the_root(live_chain: Any) -> None:
    chain = live_chain.chain
    service = NodeService(
        params=DEVNET,
        chain=chain,
        mempool=Mempool(params=DEVNET, tip_state=chain.state),
    )
    address = next(iter(live_chain.accounts.values())).address
    funder = next(
        account.address for account in live_chain.accounts.values() if account.address != address
    )
    service.provenance = ProvenanceIndex(
        DEVNET,
        asn_table=AsnTable.from_document(
            {"format": 1, "networks": [{"cidr": "203.0.113.0/24", "asn": 64500}]}
        ),
        blocks=[],
    )
    service.provenance.observe(_block([_transfer(funder, address)]))
    account = chain.state.accounts[address]
    account.endpoint = "http://203.0.113.7:8645"
    member = RosterMember(public_key=account.public_key or "", engine="stockfish-19", max_games=1)
    chain.state.epochs[3] = EpochRecord(
        epoch=3,
        roster={address: member},
        quotas={address: 1},
        roster_root="root-the-chain-committed-to",
        matchable=True,
    )
    view = service.epoch(3)
    served = view.roster[address]
    assert served.funder == funder
    assert served.subnet == "203.0.113.0/24"
    assert served.asn == 64500
    # The projection is off-chain: the served root is the chain's, untouched.
    assert view.roster_root == "root-the-chain-committed-to"
    assert chain.state.epochs[3].roster[address].funder is None
