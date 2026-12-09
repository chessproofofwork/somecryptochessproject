"""The rule-set commitment: one digest, agreed at genesis (audit D-14).

A ``NetworkParams`` field that changes consensus used to be invisible in the
header: two nodes with the same genesis hash could disagree about a block at an
activation height and nothing in that block said why. The genesis header now
commits a digest of every consensus-relevant field, so the disagreement shows up
at connect (a different genesis hash) and at sync (a different ``rules_hash`` in
``/v1/status``) instead of at height N.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from tests.support import load_test_genesis

from sccp.chain.block import BlockFailure, block_hash, connect_block
from sccp.chain.chain import Chain
from sccp.chain.genesis import load_genesis
from sccp.config import DEVNET, rules_hash
from sccp.errors import ChainError, GossipError
from sccp.node.service import NodeService

GENESIS_DIR = Path(__file__).resolve().parents[2] / "genesis"


def test_the_rules_hash_covers_consensus_but_not_node_policy() -> None:
    """It is a digest of the rules, not of how a process chooses to run them."""
    assert DEVNET.model_copy(update={"min_plies": 2}).rules_hash != DEVNET.rules_hash
    assert (
        DEVNET.model_copy(update={"balance_invariant_height": 50_000}).rules_hash
        != DEVNET.rules_hash
    )
    # Policy knobs: a node with a different snapshot interval validates every
    # block identically, so it is the same chain.
    policy = DEVNET.model_copy(
        update={"snapshot_interval": 7, "mempool_ttl_blocks": 3, "reorg_depth": 2}
    )
    assert policy.rules_hash == DEVNET.rules_hash
    assert rules_hash(DEVNET) == DEVNET.rules_hash


def test_the_genesis_header_commits_the_rule_set() -> None:
    """The digest is in the height-0 header, which every descendant inherits."""
    block, _state = load_genesis(GENESIS_DIR / "devnet.json", DEVNET)
    assert block.header.rules_hash == DEVNET.rules_hash
    assert block_hash(block.header) == DEVNET.genesis_hash


def test_a_node_on_another_rule_set_fails_at_connect() -> None:
    """Not at the activation height: at height 0, where the rules are named."""
    upgraded = DEVNET.model_copy(update={"balance_invariant_height": 40_000, "genesis_hash": None})
    block, state = load_test_genesis(GENESIS_DIR / "devnet.json", upgraded)
    assert block.header.rules_hash == upgraded.rules_hash
    assert block.header.rules_hash != DEVNET.rules_hash
    with pytest.raises(ChainError, match="different chain"):
        Chain(
            params=DEVNET,
            genesis_block=block,
            genesis_state=state,
        )


def test_only_the_genesis_header_may_commit_a_rule_set(
    devnet_chain: Chain, mine_block: Any
) -> None:
    """A second, later signal for the same fact would be ambiguous."""
    from sccp.crypto.pq import hybrid_keypair_from_seed

    parent_state = devnet_chain.state
    parent_hash = devnet_chain.tip_hash
    block = mine_block(devnet_chain, hybrid_keypair_from_seed(bytes([3]) * 32))
    forged = block.model_copy(
        update={"header": block.header.model_copy(update={"rules_hash": "aa" * 32})}
    )
    with pytest.raises(Exception) as excinfo:
        connect_block(
            forged,
            params=devnet_chain.params,
            parent_state=parent_state,
            parent_hash=parent_hash,
        )
    assert getattr(excinfo.value, "reason", None) is BlockFailure.SCHEMA


def test_a_peer_on_another_rule_set_is_refused_before_the_pull() -> None:
    """``/v1/status`` already carries the answer; syncing first is wasted work."""
    service = NodeService.open(DEVNET)

    class _Peer:
        def __init__(self, document: dict[str, object]) -> None:
            self._document = document

        def status(self) -> dict[str, object]:
            return self._document

        def block(self, reference: str) -> dict[str, object]:  # pragma: no cover - refused
            raise AssertionError("a refused peer must not be asked for blocks")

    other_rules = DEVNET.model_copy(update={"balance_invariant_height": 40_000})
    with pytest.raises(GossipError, match="rule set"):
        service.sync_from(
            _Peer(
                {
                    "network": DEVNET.network_id,
                    "height": 10,
                    "protocol_version": 1,
                    "rules_hash": other_rules.rules_hash,
                }
            ),
            url="http://peer",
        )
    with pytest.raises(GossipError, match="protocol"):
        service.sync_from(
            _Peer(
                {
                    "network": DEVNET.network_id,
                    "height": 10,
                    "protocol_version": 2,
                    "rules_hash": DEVNET.rules_hash,
                }
            ),
            url="http://peer",
        )


def test_status_publishes_the_rule_set() -> None:
    """A client can compare two endpoints before trusting either of them."""
    service = NodeService.open(DEVNET)
    assert service.status().rules_hash == DEVNET.rules_hash
