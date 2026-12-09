"""Hypothesis invariants for the state tree (audit T-04).

``state_tree`` is the commitment every account, pool, hash lock, token and
finality record is proven against, and its two claims are exactly the shape a
property test is for:

* the root commits to the *set* of leaves, not to the order they were written in
  (every node derives it from a different iteration order);
* a proof shows presence with the value, and absence with nothing -- for *any*
  key, against *any* tree.
"""

from __future__ import annotations

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from sccp.chain.state_tree import StateTree, verify

KEYS = st.text(alphabet="abcXYZ019_-", min_size=1, max_size=6)
VALUES = st.binary(min_size=0, max_size=32)
ENTRIES = st.lists(
    st.tuples(KEYS, VALUES),
    min_size=0,
    max_size=6,
    unique_by=lambda entry: entry[0],
)


def _tree(entries: list[tuple[str, bytes]]) -> StateTree:
    tree = StateTree()
    for key, value in entries:
        tree = tree.set(key, value)
    return tree


@settings(max_examples=100, deadline=None)
@given(ENTRIES)
def test_the_root_depends_on_the_leaves_and_not_on_their_order(
    entries: list[tuple[str, bytes]],
) -> None:
    assert _tree(entries).root == _tree(sorted(entries)).root


@settings(max_examples=100, deadline=None)
@given(ENTRIES, KEYS)
def test_a_present_key_proves_its_value(entries: list[tuple[str, bytes]], probe: str) -> None:
    stored = dict(entries)
    tree = _tree(entries)
    proof = tree.prove(probe)
    if probe in stored:
        assert verify(tree.root, probe, proof) == stored[probe]
    else:
        assert verify(tree.root, probe, proof) is None


@settings(max_examples=100, deadline=None)
@given(ENTRIES, KEYS, VALUES)
def test_deleting_a_key_restores_the_root_without_it(
    entries: list[tuple[str, bytes]], key: str, value: bytes
) -> None:
    assume(key not in {stored for stored, _ in entries})
    with_key = _tree([*entries, (key, value)])
    assert with_key.get(key) == value
    assert with_key.delete(key).root == _tree(entries).root
