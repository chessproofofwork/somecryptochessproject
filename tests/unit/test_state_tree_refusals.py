"""The state tree's refusal paths (plan 5.11; audit T-01).

The state root is in every block header, so a proof against it is the only thing
a light client has to be able to trust: it must never return a value a root does
not commit to, and never crash on a forged shape instead of refusing it. That is
what these cases assert -- the digest bounds, the walk's step bounds, and each way
a proof's own contents can disagree with the key it claims to be about.

``test_state_tree.py`` covers the tree itself (insertion, deletion, roots);
this module is the other half.
"""

from __future__ import annotations

import pytest

from sccp.chain.state_tree import (
    PATH_BITS,
    Leaf,
    StateProof,
    StateTree,
    branch_digest,
    leaf_digest,
    path_of,
    verify,
)
from sccp.errors import StateError

SIBLING = b"\x11" * 32
ROOT = b"\x22" * 32


def test_a_branch_digest_needs_a_position_inside_the_path() -> None:
    """Depth and prefix length are hashed, so an out-of-range one is a different format."""
    with pytest.raises(StateError, match="branch depth"):
        branch_digest(PATH_BITS + 1, 0, 0, SIBLING, SIBLING)
    with pytest.raises(StateError, match="branch depth"):
        branch_digest(-1, 0, 0, SIBLING, SIBLING)
    with pytest.raises(StateError, match="prefix length"):
        branch_digest(0, 0, PATH_BITS + 1, SIBLING, SIBLING)


def test_a_state_root_is_a_32_byte_digest() -> None:
    with pytest.raises(StateError, match="32-byte digest"):
        verify(b"\x00" * 31, "miner:x", StateProof(steps=()))


def test_a_proof_step_needs_a_32_byte_sibling() -> None:
    with pytest.raises(StateError, match="32-byte sibling"):
        verify(ROOT, "miner:x", StateProof(steps=((0, b"\x00" * 31),)))


def test_a_proof_may_not_walk_past_the_end_of_a_key_path() -> None:
    """An over-long prefix used to be an ``IndexError`` rather than a refusal."""
    with pytest.raises(StateError, match="walks past the end"):
        verify(ROOT, "miner:x", StateProof(steps=((PATH_BITS, SIBLING),)))


def test_a_proof_leaf_must_sit_at_the_path_its_key_hashes_to() -> None:
    """A leaf is sound only where its own key would be placed; anywhere else it proves nothing."""
    key = b"miner:x"
    leaf = Leaf(path=b"\x00" * 32, key=key, value=b"1", digest=leaf_digest(key, b"1"))
    with pytest.raises(StateError, match="not at the path"):
        verify(ROOT, "miner:x", StateProof(steps=(), leaf=leaf))


def test_a_proof_leaf_must_not_diverge_before_its_position() -> None:
    """A leaf placed below a step it does not share a prefix with is a mis-sorted tree."""
    other_key = b"miner:zzz"
    path = path_of("miner:zzz")
    flipped = bytearray(path)
    flipped[0] ^= 0xFF
    leaf = Leaf(path=bytes(flipped), key=other_key, value=b"1", digest=leaf_digest(other_key, b"1"))
    assert path_of("miner:aaa") != bytes(flipped)
    proof = StateProof(steps=((0, SIBLING),), leaf=leaf)
    with pytest.raises(StateError):
        verify(ROOT, "miner:zzz", proof)


def test_a_proof_branch_must_be_well_formed() -> None:
    """Four separate shape checks, each of which would otherwise be an IndexError."""
    with pytest.raises(StateError, match="impossible prefix length"):
        verify(ROOT, "miner:x", StateProof(steps=(), branch=(PATH_BITS + 1, 0, SIBLING, SIBLING)))
    with pytest.raises(StateError, match="two 32-byte child digests"):
        verify(ROOT, "miner:x", StateProof(steps=(), branch=(0, 0, b"\x00", SIBLING)))

    path = path_of("miner:x")
    shared = int.from_bytes(path, "big") >> (PATH_BITS - 8)
    with pytest.raises(StateError, match="does not diverge"):
        verify(ROOT, "miner:x", StateProof(steps=(), branch=(8, shared, SIBLING, SIBLING)))


def test_a_proof_cannot_end_at_a_leaf_and_a_branch() -> None:
    key = b"miner:x"
    leaf = Leaf(path=path_of("miner:x"), key=key, value=b"1", digest=leaf_digest(key, b"1"))
    proof = StateProof(steps=(), leaf=leaf, branch=(0, 0, SIBLING, SIBLING))
    with pytest.raises(StateError):
        verify(ROOT, "miner:x", proof)


def test_deleting_what_is_not_there_leaves_the_tree_alone() -> None:
    """``delete`` is idempotent, and an absent key must not reshape the trie."""
    tree = StateTree().set("miner:alice", b"1").set("miner:bob", b"2")
    assert tree.delete("miner:carol") is tree
    trimmed = tree.delete("miner:alice")
    assert len(trimmed) == 1
    assert trimmed.get("miner:bob") == b"2"
    assert trimmed.delete("miner:alice").root == trimmed.root
    assert trimmed.root != StateTree().root


def test_a_leaf_value_must_be_canonical_bytes() -> None:
    with pytest.raises(StateError, match="canonical JSON bytes"):
        StateTree().set("miner:alice", "1")  # type: ignore[arg-type]
