"""drand as a network parameter: consensus checks it in both directions.

The verifier itself is pinned and tested against real quicknet output in
``test_drand.py``. What is tested here is the *rule*: on a drand network every
epoch-opening block must carry the round the history derives and a signature
that verifies, on a beacon-only network no block may carry one, and no other
block may carry one at all.

The chains are synthetic but not mocked: genesis sits at timestamp 0 and blocks
advance one second each, so the median time past at the first beacon epoch is 0
and the derived round is quicknet round 1 -- one of the four real rounds the
pinned verifier is checked against. The signature on the accepted block is
therefore verified by the real pairing code.
"""

from __future__ import annotations

from typing import Any

import pytest

from sccp.chain.block import (
    BlockFailure,
    connect_block,
    expected_drand_round,
    header_payload,
)
from sccp.chain.chain import Chain
from sccp.chain.genesis import build_genesis
from sccp.chain.mempool import Mempool
from sccp.config import DEVNET, NetworkParams
from sccp.errors import BlockValidationError, ChainError
from sccp.miner.block_builder import BlockBuilder, DrandAttestation
from sccp.protocol.models import Block

# quicknet round 1, as published (the same vector test_drand.py verifies).
ROUND_ONE_SIGNATURE = (
    "b55e7cb2d5c613ee0b2e28d6750aabbb78c39dcc96bd9d38c2c2e12198df9557"
    "1de8e8e402a0cc48871c7089a2b3af4b"
)
# round 2: a valid signature for the wrong round.
ROUND_TWO_SIGNATURE = (
    "b6b6a585449b66eb12e875b64fcbab3799861a00e4dbf092d99e969a5eac57dd"
    "3f798acf61e705fe4f093db926626807"
)


def _drand_params(*, epoch_length: int) -> NetworkParams:
    """Devnet with drand on, genesis unpinned and the clock starting at 0."""
    document = DEVNET.model_dump()
    document.update(
        drand_chain="quicknet",
        drand_period_seconds=3,
        drand_genesis_time=0,
        epoch_length=epoch_length,
        genesis_hash=None,
        genesis_timestamp=0,
    )
    return NetworkParams.model_validate(document)


def _chain(params: NetworkParams, book: Any) -> Chain:
    block, state = build_genesis(params, timestamp=0)
    return Chain(params=params, genesis_block=block, genesis_state=state, book=book)


@pytest.fixture()
def one_block_epochs(protocol_book: Any) -> Chain:
    """epoch_length = 1: the block at height 2 opens the first beacon epoch."""
    return _chain(_drand_params(epoch_length=1), protocol_book)


@pytest.fixture()
def two_block_epochs(protocol_book: Any) -> Chain:
    """epoch_length = 2: height 4 opens epoch 2, and heights 2-3 open none."""
    return _chain(_drand_params(epoch_length=2), protocol_book)


def _propose(
    chain: Chain,
    keypair: Any,
    *,
    timestamp: int,
    drand: DrandAttestation | None = None,
) -> Any:
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    return BlockBuilder(params=chain.params, chain=chain, mempool=pool, keypair=keypair).build(
        timestamp=timestamp, drand=drand
    )


def _connect(chain: Chain, block: Any) -> Any:
    return connect_block(
        block,
        params=chain.params,
        parent_state=chain.state,
        parent_hash=chain.tip_hash,
        book=chain.book,
    )


def _reason(chain: Chain, block: Any) -> BlockFailure:
    with pytest.raises(BlockValidationError) as excinfo:
        _connect(chain, block)
    return excinfo.value.reason


def _restamp(block: Any, **updates: Any) -> Any:
    """Replace header fields without re-sealing (devnet has seal_bits = 0)."""
    return block.model_copy(update={"header": block.header.model_copy(update=updates)})


def test_the_derived_round_is_the_median_time_past_of_the_parent(
    one_block_epochs: Chain,
) -> None:
    """The round comes from chain history, never from the verifier's clock."""
    chain = one_block_epochs
    assert expected_drand_round(chain.params, chain.state) == 1
    # Genesis is the only timestamp, so the derived round is 0 // 3 + 1.
    assert chain.state.timestamps == [0]


def test_a_beacon_only_network_derives_no_round(protocol_params: NetworkParams) -> None:
    _, state = build_genesis(protocol_params, timestamp=0)
    assert not protocol_params.drand_required
    assert expected_drand_round(protocol_params, state) is None


def test_the_opening_block_without_an_attestation_is_rejected(
    one_block_epochs: Chain, protocol_accounts: Any
) -> None:
    """A drand network's beacon cannot be derived without the signature."""
    chain = one_block_epochs
    chain.add_block(_propose(chain, protocol_accounts["alice"].keypair, timestamp=1))

    # The builder refuses to make such a block at all ...
    with pytest.raises(ChainError, match="must be fetched"):
        _propose(chain, protocol_accounts["alice"].keypair, timestamp=2)

    # ... and a block that strips the attestation after the fact is invalid.
    attested = _propose(
        chain,
        protocol_accounts["alice"].keypair,
        timestamp=2,
        drand=DrandAttestation(round=1, signature=ROUND_ONE_SIGNATURE),
    )
    assert (
        _reason(chain, _restamp(attested, drand_round=None, drand_signature=None))
        == BlockFailure.DRAND
    )


def test_the_pinned_round_is_accepted_and_committed_by_the_header(
    one_block_epochs: Chain, protocol_accounts: Any
) -> None:
    """The real signature verifies, and the beacon is mixed with it."""
    chain = one_block_epochs
    chain.add_block(_propose(chain, protocol_accounts["alice"].keypair, timestamp=1))

    block = _propose(
        chain,
        protocol_accounts["alice"].keypair,
        timestamp=2,
        drand=DrandAttestation(round=1, signature=ROUND_ONE_SIGNATURE),
    )
    connected = _connect(chain, block)

    assert block.header.drand_round == 1
    assert block.header.drand_signature == ROUND_ONE_SIGNATURE
    # The attestation is in the header preimage only when it is present.
    assert header_payload(block.header)["drand_round"] == 1
    bare = block.header.model_copy(update={"drand_round": None, "drand_signature": None})
    assert "drand_round" not in header_payload(bare)
    # And the beacon it produced is the one the header declares.
    record = connected.state.epochs[2]
    assert record.beacon is not None
    assert record.beacon.drand_used
    assert record.beacon.hash == block.header.beacon_hash


def test_an_attested_header_survives_the_wire_format(
    one_block_epochs: Chain, protocol_accounts: Any
) -> None:
    """The bootstrap publishes JSON, and the node re-verifies what it receives.

    ``deploy/bootstrap_testnet_stack.py`` builds a boundary in one process and
    POSTs it to the node in another, so the attestation has to survive
    ``model_dump(mode="json")`` with both fields intact; a dropped or re-encoded
    signature would only show up as a refused block in a deployed stack.
    """
    chain = one_block_epochs
    chain.add_block(_propose(chain, protocol_accounts["alice"].keypair, timestamp=1))
    block = _propose(
        chain,
        protocol_accounts["alice"].keypair,
        timestamp=2,
        drand=DrandAttestation(round=1, signature=ROUND_ONE_SIGNATURE),
    )

    received = Block.model_validate_json(block.model_dump_json())
    assert received.header.drand_round == 1
    assert received.header.drand_signature == ROUND_ONE_SIGNATURE
    assert received.header.model_dump() == block.header.model_dump()
    connected = _connect(chain, received)
    assert connected.state.epochs[2].beacon is not None
    assert connected.state.epochs[2].beacon.drand_used


def test_a_round_the_history_does_not_derive_is_rejected(
    one_block_epochs: Chain, protocol_accounts: Any
) -> None:
    """Attesting to any other round is a free bit, so it is invalid."""
    chain = one_block_epochs
    chain.add_block(_propose(chain, protocol_accounts["alice"].keypair, timestamp=1))
    block = _propose(
        chain,
        protocol_accounts["alice"].keypair,
        timestamp=2,
        drand=DrandAttestation(round=1, signature=ROUND_ONE_SIGNATURE),
    )
    assert (
        _reason(chain, _restamp(block, drand_round=2, drand_signature=ROUND_TWO_SIGNATURE))
        == BlockFailure.DRAND
    )


def test_a_signature_for_another_round_is_rejected(
    one_block_epochs: Chain, protocol_accounts: Any
) -> None:
    """The right round with the wrong signature fails the pinned verifier."""
    chain = one_block_epochs
    chain.add_block(_propose(chain, protocol_accounts["alice"].keypair, timestamp=1))
    block = _propose(
        chain,
        protocol_accounts["alice"].keypair,
        timestamp=2,
        drand=DrandAttestation(round=1, signature=ROUND_ONE_SIGNATURE),
    )
    assert _reason(chain, _restamp(block, drand_signature=ROUND_TWO_SIGNATURE)) == (
        BlockFailure.DRAND
    )


def test_only_the_block_that_opens_an_epoch_may_attest(
    two_block_epochs: Chain, protocol_accounts: Any
) -> None:
    """A mid-epoch block carrying an attestation is invalid, not ignored."""
    chain = two_block_epochs
    chain.add_block(_propose(chain, protocol_accounts["alice"].keypair, timestamp=1))
    chain.add_block(_propose(chain, protocol_accounts["alice"].keypair, timestamp=2))
    middle = _propose(chain, protocol_accounts["alice"].keypair, timestamp=3)
    assert middle.header.epoch == 1
    assert (
        _reason(chain, _restamp(middle, drand_round=1, drand_signature=ROUND_ONE_SIGNATURE))
        == BlockFailure.DRAND
    )


def test_a_network_without_drand_rejects_an_attestation(
    protocol_params: NetworkParams, protocol_book: Any, protocol_accounts: Any
) -> None:
    """The switch is closed in both directions, so no epoch can opt in."""
    block, state = build_genesis(protocol_params, timestamp=0)
    chain = Chain(
        params=protocol_params, genesis_block=block, genesis_state=state, book=protocol_book
    )
    first = _propose(chain, protocol_accounts["alice"].keypair, timestamp=1)
    assert (
        _reason(chain, _restamp(first, drand_round=1, drand_signature=ROUND_ONE_SIGNATURE))
        == BlockFailure.DRAND
    )


def test_the_builder_refuses_an_attestation_off_the_boundary(
    one_block_epochs: Chain, protocol_accounts: Any
) -> None:
    """A miner cannot smuggle a round into a block that opens no epoch."""
    chain = one_block_epochs
    with pytest.raises(ChainError, match="attestation"):
        _propose(
            chain,
            protocol_accounts["alice"].keypair,
            timestamp=1,
            drand=DrandAttestation(round=1, signature=ROUND_ONE_SIGNATURE),
        )
