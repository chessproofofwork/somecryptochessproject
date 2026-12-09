"""Hypothesis invariants for canonical JSON and Merkle commitments."""

from __future__ import annotations

import json
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from sccp.chain.block import HEADER_VERSION, block_hash
from sccp.config import DEVNET
from sccp.errors import UnsupportedTypeError
from sccp.protocol.models import BlockHeader
from sccp.serialization import INT_MAX, INT_MIN, canonical_json, merkle_root

# NFC-stable, collision-free alphabet: distinct keys never normalize together.
KEYS = st.text(alphabet="abcXYZ019_-", min_size=1, max_size=8)
TEXT = st.text(alphabet="aéü 0XYZ", max_size=8)
SCALARS = st.one_of(st.none(), st.booleans(), st.integers(INT_MIN, INT_MAX), TEXT)
JSON_VALUES = st.recursive(
    SCALARS,
    lambda children: st.one_of(
        st.lists(children, max_size=3),
        st.dictionaries(KEYS, children, max_size=3),
    ),
    max_leaves=8,
)


@settings(max_examples=100, deadline=None)
@given(JSON_VALUES)
def test_canonical_json_is_idempotent(value: Any) -> None:
    encoded = canonical_json(value)
    assert canonical_json(json.loads(encoded)) == encoded


@settings(max_examples=100, deadline=None)
@given(JSON_VALUES)
def test_canonical_json_is_sorted_and_compact(value: Any) -> None:
    encoded = canonical_json(value).decode("utf-8")
    expected = json.dumps(
        json.loads(encoded), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    assert encoded == expected


@settings(max_examples=50, deadline=None)
@given(st.integers(INT_MIN, INT_MAX))
def test_integers_use_plain_decimal(value: int) -> None:
    assert canonical_json(value) == str(value).encode()


@settings(max_examples=50, deadline=None)
@given(st.floats())
def test_floats_are_never_serialized(value: float) -> None:
    with pytest.raises(UnsupportedTypeError):
        canonical_json(value)


@settings(max_examples=50, deadline=None)
@given(st.dictionaries(KEYS, st.one_of(st.none(), st.integers(INT_MIN, INT_MAX)), max_size=5))
def test_merkle_root_is_independent_of_insertion_order(leaves: dict[str, Any]) -> None:
    items = list(leaves.items())
    assert merkle_root(leaves) == merkle_root(dict(reversed(items)))
    assert merkle_root(items) == merkle_root(list(reversed(items)))


@settings(max_examples=50, deadline=None)
@given(st.dictionaries(KEYS, st.integers(INT_MIN, INT_MAX), min_size=1, max_size=5))
def test_merkle_root_ignores_none_values(leaves: dict[str, int]) -> None:
    assert merkle_root({**leaves, "absent": None}) == merkle_root(leaves)


# -- a block header survives its own wire form (audit T-04) -------------------

DIGEST = st.text(alphabet="0123456789abcdef", min_size=64, max_size=64)
ADDRESS = st.text(alphabet="abcdef0123456789", min_size=8, max_size=45)
HEADERS = st.builds(
    BlockHeader,
    version=st.just(HEADER_VERSION),
    network=st.just(DEVNET.network_id),
    height=st.integers(min_value=0, max_value=10**6),
    prev_hash=DIGEST,
    merkle_root=DIGEST,
    state_root=DIGEST,
    roster_root=DIGEST,
    timestamp=st.integers(min_value=0, max_value=2**31),
    epoch=st.integers(min_value=0, max_value=10**3),
    beacon_hash=DIGEST,
    wins_required=st.integers(min_value=1, max_value=10),
    seal_bits=st.integers(min_value=0, max_value=32),
    # ``INT_MAX`` rather than ``2**64``: the canonical encoding refuses an
    # integer one past it, and the round-trip property is about headers a chain
    # can actually encode.
    seal_nonce=st.integers(min_value=0, max_value=INT_MAX),
    proofs_settled=st.integers(min_value=0, max_value=10),
    miner=ADDRESS,
)


@settings(max_examples=50, deadline=None)
@given(HEADERS)
def test_a_header_round_trips_through_its_wire_form(header: BlockHeader) -> None:
    """Encoding then decoding a header must not move its hash -- that is the chain.

    ``canonical_json`` is the wire form, ``block_hash`` is what the next block
    commits to and what a light client links against, so any field the two
    disagree about is a fork, not a formatting bug.
    """
    wire = json.loads(canonical_json(header.model_dump(mode="json")))
    restored = BlockHeader.model_validate(wire)
    assert restored == header
    assert canonical_json(restored.model_dump(mode="json")) == canonical_json(
        header.model_dump(mode="json")
    )
    assert block_hash(restored) == block_hash(header)
