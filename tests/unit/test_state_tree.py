"""The persistent radix trie behind ``state_root`` (PROTOCOL.md section 11)."""

from __future__ import annotations

import random

import pytest

from sccp.chain.state_tree import (
    Branch,
    Leaf,
    StateProof,
    StateTree,
    leaf_digest,
    path_of,
    verify,
)
from sccp.errors import StateError
from sccp.serialization import EMPTY_ROOT, canonical_json


def _leaves(count: int, seed: int = 1) -> dict[str, bytes]:
    rng = random.Random(seed)
    return {
        f"sccpt1qz{index:04d}x": canonical_json({"balance": rng.randrange(10**6)})
        for index in range(count)
    }


def _build(leaves: dict[str, bytes], order: list[str] | None = None) -> StateTree:
    tree = StateTree()
    for key in order or sorted(leaves):
        tree = tree.set(key, leaves[key])
    return tree


def test_an_empty_tree_is_the_empty_root() -> None:
    tree = StateTree()
    assert tree.root == EMPTY_ROOT
    assert tree.root_hex == "00" * 32
    assert len(tree) == 0
    assert tree.get("anything") is None
    assert tree.delete("anything") is tree


def test_a_single_leaf_is_its_own_root() -> None:
    value = canonical_json({"balance": 1})
    tree = StateTree().set("alice", value)
    assert tree.root == leaf_digest(b"alice", value)
    assert len(tree) == 1
    assert tree.get("alice") == value


def test_membership_and_absence_proofs_verify() -> None:
    leaves = _leaves(200)
    tree = _build(leaves)
    for key, value in leaves.items():
        assert verify(tree.root, key, tree.prove(key)) == value
    for key in ("absent-1", "absent-2", "sccpt1qz0000x!"):
        assert verify(tree.root, key, tree.prove(key)) is None


def test_the_root_does_not_depend_on_insertion_order() -> None:
    leaves = _leaves(120)
    order = sorted(leaves)
    random.Random(9).shuffle(order)
    assert _build(leaves, order).root == _build(leaves).root


def test_deleting_half_matches_a_fresh_build() -> None:
    leaves = _leaves(160)
    tree = _build(leaves)
    remaining = dict(leaves)
    for key in sorted(leaves)[:80]:
        tree = tree.delete(key)
        del remaining[key]
    fresh = _build(remaining)
    assert tree.root == fresh.root
    assert len(tree) == len(remaining)
    for key, value in remaining.items():
        assert verify(tree.root, key, tree.prove(key)) == value


def test_updating_a_leaf_changes_the_root_and_keeps_proofs_valid() -> None:
    leaves = _leaves(50)
    tree = _build(leaves)
    before = tree.root
    updated = canonical_json({"balance": 999_999})
    tree = tree.set("sccpt1qz0007x", updated)
    assert tree.root != before
    assert len(tree) == len(leaves)
    assert verify(tree.root, "sccpt1qz0007x", tree.prove("sccpt1qz0007x")) == updated


def test_a_proof_path_is_logarithmic_in_the_leaf_count() -> None:
    tree = _build(_leaves(1_000))
    deepest = max(len(tree.prove(key).steps) for key in _leaves(1_000))
    assert deepest <= 24, "a 256-bit radix trie over 1,000 keys should not be deep"


@pytest.mark.parametrize("size", [1, 2, 3, 7, 33])
def test_a_proof_does_not_survive_the_key_being_deleted(size: int) -> None:
    leaves = _leaves(size, seed=size)
    tree = _build(leaves)
    key = sorted(leaves)[0]
    proof = tree.prove(key)
    pruned = tree.delete(key)
    assert verify(pruned.root, key, pruned.prove(key)) is None
    with pytest.raises(StateError, match="does not lead to the given root"):
        verify(pruned.root, key, proof)


def test_a_forged_leaf_is_rejected() -> None:
    tree = _build({"alice": b"1", "bob": b"2"})
    proof = tree.prove("alice")
    assert proof.leaf is not None
    tampered = StateProof(
        steps=proof.steps,
        leaf=Leaf(path=proof.leaf.path, key=proof.leaf.key, value=b"3", digest=proof.leaf.digest),
    )
    with pytest.raises(StateError, match="hash to its own digest"):
        verify(tree.root, "alice", tampered)


def test_a_proof_against_another_root_is_rejected() -> None:
    tree = _build({"alice": b"1", "bob": b"2"})
    other = _build({"alice": b"1", "bob": b"3"})
    with pytest.raises(StateError, match="does not lead to the given root"):
        verify(other.root, "alice", tree.prove("alice"))


def test_an_over_long_proof_step_is_refused_not_crashed() -> None:
    """A step that leaves no bit to turn on is a refusal, not an ``IndexError``.

    A key's path is exactly ``PATH_BITS`` bits long, so a step declaring a
    prefix of the whole path -- or a second step after one -- has nowhere to
    index. The verifier bounds each step before it reads the path, because the
    walk runs on a document a stranger wrote (audit M-02).
    """
    tree = _build({"alice": b"1", "bob": b"2"})
    sibling = bytes(32)
    shapes: list[tuple[tuple[int, bytes], ...]] = [
        ((256, sibling),),
        ((255, sibling), (1, sibling)),
        ((-1, sibling),),
    ]
    for steps in shapes:
        with pytest.raises(StateError, match="walks past the end"):
            verify(tree.root, "alice", StateProof(steps=steps))


def test_a_leaf_key_that_is_not_utf8_is_refused() -> None:
    """Leaf keys arrive as bytes, so decoding them is part of the check."""
    key = b"\xff\xfe"
    tampered = StateProof(
        steps=(),
        leaf=Leaf(path=path_of("alice"), key=key, value=b"1", digest=leaf_digest(key, b"1")),
    )
    with pytest.raises(StateError, match="not UTF-8"):
        verify(leaf_digest(key, b"1"), "alice", tampered)


def test_a_key_added_behind_the_proof_is_not_hidden() -> None:
    """An absence proof cannot be reused after the key appears."""
    tree = _build({"alice": b"1"})
    absent = tree.prove("bob")
    assert verify(tree.root, "bob", absent) is None
    grown = tree.set("bob", b"2")
    with pytest.raises(StateError, match="does not lead to the given root"):
        verify(grown.root, "bob", absent)


def test_the_tree_is_persistent() -> None:
    base = _build({"a": b"1", "b": b"2"})
    root = base.root
    grown = base.set("c", b"3")
    assert base.root == root, "a mutation must not change the tree it came from"
    assert base.get("c") is None
    assert len(base) == 2
    assert len(grown) == 3
    assert isinstance(grown.node, Branch)
    assert isinstance(_build({"only": b"1"}).node, Leaf)


def test_a_non_byte_value_is_refused() -> None:
    with pytest.raises(StateError, match="canonical JSON bytes"):
        StateTree().set("alice", "1")  # type: ignore[arg-type]


def test_paths_are_domain_separated_and_stable() -> None:
    assert path_of("alice") == path_of("alice")
    assert path_of("alice") != path_of("bob")
    assert len(path_of("alice")) == 32
    with pytest.raises(StateError, match="must be strings"):
        path_of(1)  # type: ignore[arg-type]
