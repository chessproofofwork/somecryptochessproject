"""Persistent radix trie behind ``State.state_root`` (PROTOCOL.md section 11).

The root used to be a flat sort-and-fold over every ledger leaf, so it cost one
``canonical_json`` and one hash per account, pool, hash lock and token, on every
connected block, in both the mining and the validating path. That is linear in
the ledger and it was the first thing that would bind as accounts accumulate
(docs/design/CAPACITY.md section 1).

This module replaces the fold with a binary *radix* trie keyed by
``sha256(key)``. A leaf's position depends only on its own key, never on which
other keys happen to exist, so a mutation rewrites just the nodes on its path
and everything else is shared. Two properties follow, and both matter:

* ``set`` costs one leaf hash plus one hash per branch on the path -- about
  ``log2(n)`` (17 at 50,000 leaves) instead of ``n``;
* the trie is immutable, so ``State.copy()`` shares it in O(1) instead of
  rebuilding it from the snapshot.

Shape
-----
Nodes are one of three things:

``EMPTY``
    The empty subtree: its digest is :data:`~sccp.serialization.EMPTY_ROOT`, the
    same 32 zero bytes the old fold used, so an empty ledger keeps the root it
    always had.

leaf
    One ledger entry: the key, the canonical JSON of its value, and the leaf
    digest ``sha256(0x00 || key || 0x00 || value)``. That is exactly
    :func:`sccp.serialization.merkle_leaf`, so the tag-byte rules in
    PROTOCOL.md section 1 are unchanged; only the topology is new.

branch
    A skipped prefix, then two non-empty children. Unary paths are compressed
    into the prefix, which is why a trie over 50,000 leaves holds ~100,000
    nodes rather than a 256-deep chain per leaf. The digest is
    ``sha256(0x01 || depth:2 || nbits:2 || prefix || left || right)``.

The prefix, its length and the depth are all in the hash. Nothing is implied by
the walk, so a proof cannot move a subtree by lying about how many bits it
skipped: the recomputed digest changes and the walk fails.

Collisions
----------
Keys are placed by ``sha256(key)``, so two distinct keys with the same digest
would have to share a leaf. That is a 2**-256 event and it is *refused* rather
than bucketed: silently merging two accounts into one leaf would be a far worse
failure than refusing a block, and a bucket big enough to hold a real collision
would have to be committed to by every leaf.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from typing import Final

from sccp.errors import StateError
from sccp.serialization import EMPTY_ROOT

PATH_BITS: Final = 256
"""Bits in a key's path: the width of ``sha256``."""

KEY_DOMAIN: Final = b"sccp/v1/state-key\x00"
"""Domain separating a state leaf's placement from every other sha256 use."""

LEAF_TAG: Final = b"\x00"
BRANCH_TAG: Final = b"\x01"


def path_of(key: str) -> bytes:
    """The 32-byte path a key occupies: ``sha256(KEY_DOMAIN || utf8(key))``.

    The key is hashed rather than used directly so that a key chosen by an
    attacker cannot be placed to crowd a neighbour's path; addresses are
    bech32 and already uniform, but ``pool:``/``htlc:`` keys are not.
    """
    if not isinstance(key, str):
        raise StateError("state keys must be strings")
    return sha256(KEY_DOMAIN + key.encode("utf-8")).digest()


def leaf_digest(key: bytes, value: bytes) -> bytes:
    """``sha256(0x00 || key || 0x00 || value)`` -- the tag-0x00 leaf hash."""
    return sha256(LEAF_TAG + key + LEAF_TAG + value).digest()


def branch_digest(depth: int, prefix: int, nbits: int, left: bytes, right: bytes) -> bytes:
    """``sha256(0x01 || depth:2 || nbits:2 || prefix || left || right)``."""
    if not 0 <= depth <= PATH_BITS:
        raise StateError(f"branch depth {depth} is outside [0, {PATH_BITS}]")
    if not 0 <= nbits <= PATH_BITS:
        raise StateError(f"branch prefix length {nbits} is outside [0, {PATH_BITS}]")
    width = (nbits + 7) // 8
    packed = (prefix << (width * 8 - nbits)).to_bytes(width, "big") if nbits else b""
    return sha256(
        BRANCH_TAG + depth.to_bytes(2, "big") + nbits.to_bytes(2, "big") + packed + left + right
    ).digest()


def _bit(path: bytes, index: int) -> int:
    """Bit ``index`` of ``path``, most significant bit of byte 0 first."""
    return (path[index >> 3] >> (7 - (index & 7))) & 1


def _bits(path: bytes, start: int, count: int) -> int:
    """``count`` bits of ``path`` from ``start``, as an integer."""
    if count == 0:
        return 0
    whole = int.from_bytes(path, "big")
    return (whole >> (PATH_BITS - start - count)) & ((1 << count) - 1)


def _divergence(left: bytes, right: bytes, start: int) -> int:
    """First bit at or after ``start`` where two paths differ, or 256."""
    for index in range(start, PATH_BITS):
        if _bit(left, index) != _bit(right, index):
            return index
    return PATH_BITS


def _split_point(left: int, right: int, nbits: int) -> int:
    """First bit where two ``nbits``-wide prefixes differ, or ``nbits``."""
    for index in range(nbits):
        shift = nbits - 1 - index
        if (left >> shift) & 1 != (right >> shift) & 1:
            return index
    return nbits


@dataclass(frozen=True, slots=True)
class Leaf:
    """One ledger entry, addressed by its own path."""

    path: bytes
    key: bytes
    value: bytes
    digest: bytes


@dataclass(frozen=True, slots=True)
class Branch:
    """A compressed prefix plus two non-empty children."""

    depth: int
    """Bits of path consumed before this branch's prefix starts."""

    prefix: int
    """The skipped bits, as an integer of ``nbits`` bits."""

    nbits: int
    """How many bits ``prefix`` holds."""

    left: Node
    right: Node
    digest: bytes


class _Empty:
    """The empty subtree. A singleton, so ``is EMPTY`` is the emptiness test."""

    __slots__ = ()
    digest: Final = EMPTY_ROOT

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "EMPTY"


EMPTY: Final = _Empty()
Node = _Empty | Leaf | Branch


def _leaf(path: bytes, key: bytes, value: bytes) -> Leaf:
    return Leaf(path=path, key=key, value=value, digest=leaf_digest(key, value))


def _branch(depth: int, prefix: int, nbits: int, left: Node, right: Node) -> Node:
    """Build a branch, collapsing it when one side is empty.

    Collapsing here rather than in the callers keeps the invariant local: a
    stored branch always has two non-empty children, so a walk never has to
    consider a half-empty node.
    """
    if isinstance(left, _Empty):
        return right
    if isinstance(right, _Empty):
        return left
    return Branch(
        depth=depth,
        prefix=prefix,
        nbits=nbits,
        left=left,
        right=right,
        digest=branch_digest(depth, prefix, nbits, left.digest, right.digest),
    )


def _resituate(node: Branch, depth: int, prefix: int, nbits: int) -> Branch:
    """Rebuild ``node`` at a new position, keeping its children.

    Only the prefix and where it starts change, and ``depth + nbits`` is
    preserved by the caller, so the children's subtrees -- and their digests --
    stay valid. The node's own digest changes, because depth, prefix length and
    the prefix bits are all hashed.
    """
    if depth + nbits != node.depth + node.nbits:
        raise StateError("a re-situated branch must keep the bits it consumes")
    return Branch(
        depth=depth,
        prefix=prefix,
        nbits=nbits,
        left=node.left,
        right=node.right,
        digest=branch_digest(depth, prefix, nbits, node.left.digest, node.right.digest),
    )


def _set(node: Node, path: bytes, key: bytes, value: bytes, depth: int) -> tuple[Node, bool]:
    """Return the subtree at ``depth`` with ``key`` set, and whether it existed."""
    if isinstance(node, _Empty):
        return _leaf(path, key, value), False
    if isinstance(node, Leaf):
        if node.path == path:
            if node.key != key:
                raise StateError(
                    "two state keys hash to the same path; refusing to merge them into one leaf"
                )
            return _leaf(path, key, value), True
        # A leaf is reached without a stored prefix, so the split point is
        # recomputed from the two keys' own paths: that keeps the shape a
        # function of the key set and of nothing else.
        split = _divergence(node.path, path, depth)
        fresh = _leaf(path, key, value)
        left, right = (fresh, node) if _bit(path, split) == 0 else (node, fresh)
        return _branch(depth, _bits(path, depth, split - depth), split - depth, left, right), False

    if _bits(path, node.depth, node.nbits) != node.prefix:
        # The two paths part company inside this branch's own prefix, so the
        # branch has to move down: the bits it shares with the new key become
        # the new branch's prefix, the bit where they differ becomes the
        # direction bit, and its remaining prefix continues one bit lower.
        split = _split_point(node.prefix, _bits(path, node.depth, node.nbits), node.nbits)
        kept_nbits = node.nbits - split - 1
        kept_prefix = node.prefix & ((1 << kept_nbits) - 1)
        kept = _resituate(node, node.depth + split + 1, kept_prefix, kept_nbits)
        fresh = _leaf(path, key, value)
        low, high = (fresh, kept) if _bit(path, node.depth + split) == 0 else (kept, fresh)
        return _branch(node.depth, _bits(path, node.depth, split), split, low, high), False

    turn = node.depth + node.nbits
    if _bit(path, turn) == 0:
        child, existed = _set(node.left, path, key, value, turn + 1)
        return _branch(node.depth, node.prefix, node.nbits, child, node.right), existed
    child, existed = _set(node.right, path, key, value, turn + 1)
    return _branch(node.depth, node.prefix, node.nbits, node.left, child), existed


def _delete(node: Node, path: bytes, key: bytes) -> Node:
    """Return the subtree with ``key`` removed, or ``node`` if it is absent."""
    if isinstance(node, _Empty):
        return EMPTY
    if isinstance(node, Leaf):
        if node.path == path and node.key == key:
            return EMPTY
        return node

    if _bits(path, node.depth, node.nbits) != node.prefix:
        return node
    turn = node.depth + node.nbits
    if _bit(path, turn) == 0:
        child = _delete(node.left, path, key)
        if child is node.left:
            return node
        return _rejoin(node, child, node.right, 0)
    child = _delete(node.right, path, key)
    if child is node.right:
        return node
    return _rejoin(node, node.left, child, 1)


def _rejoin(node: Branch, left: Node, right: Node, side: int) -> Node:
    """Rebuild ``node`` after side ``side`` changed, absorbing a unary branch.

    A branch that loses a child must not survive: its prefix no longer
    separates anything, and keeping it would make the trie's shape depend on
    ledger history instead of only on the key set.
    """
    if not isinstance(left, _Empty) and not isinstance(right, _Empty):
        return _branch(node.depth, node.prefix, node.nbits, left, right)

    survivor = right if left is EMPTY else left
    if isinstance(survivor, _Empty):
        return EMPTY
    if isinstance(survivor, Leaf):
        return survivor
    # The surviving branch keeps its position: this branch's prefix, the
    # direction bit that used to lead to it, then the branch's own prefix.
    prefix = (((node.prefix << 1) | (1 - side)) << survivor.nbits) | survivor.prefix
    return _branch(
        node.depth,
        prefix,
        node.nbits + 1 + survivor.nbits,
        survivor.left,
        survivor.right,
    )


@dataclass(frozen=True, slots=True)
class StateProof:
    """A membership or absence proof against one state root.

    ``steps`` runs from the root down: each entry is the number of bits the
    branch skipped and the digest of the sibling that was *not* taken.

    The walk ends in one of three places, and which one is what makes a proof
    of *absence* sound rather than merely unproven:

    * a leaf -- present when its key matches, otherwise a different key already
      occupies this position, so the query cannot be there;
    * a branch whose prefix contradicts the query's own bits (``branch``), which
      is the only case that needs the branch's contents: the verifier
      recomputes its digest and checks the divergence itself, so the prover
      cannot hide a subtree that does contain the key;
    * an empty subtree (both fields ``None``).

    The verifier derives every prefix from the key's path, so a prover can lie
    only about digests, and then the recomputed root does not match.
    """

    steps: tuple[tuple[int, bytes], ...]
    leaf: Leaf | None = None
    """The leaf the walk ended at, if it ended at one."""

    branch: tuple[int, int, bytes, bytes] | None = None
    """``(nbits, prefix, left, right)`` of a branch the query's path diverged from."""


@dataclass(frozen=True, slots=True)
class StateTree:
    """An immutable ``key -> canonical JSON bytes`` map with a Merkle root.

    Every mutator returns a new tree that shares all untouched subtrees with
    the old one, so ``State.copy()`` hands the same tree to both states and a
    mutation copies only its own path.
    """

    node: Node = EMPTY
    count: int = 0

    @property
    def root(self) -> bytes:
        """The 32-byte root digest."""
        return self.node.digest

    @property
    def root_hex(self) -> str:
        """Lowercase hex root, as a block header carries it."""
        return self.node.digest.hex()

    def __len__(self) -> int:
        """How many leaves the tree commits to."""
        return self.count

    def set(self, key: str, value: bytes) -> StateTree:
        """Set ``key`` to the canonical bytes ``value``."""
        if not isinstance(value, bytes):
            raise StateError("state leaf values must be canonical JSON bytes")
        node, existed = _set(self.node, path_of(key), key.encode("utf-8"), value, 0)
        return StateTree(node=node, count=self.count + (0 if existed else 1))

    def delete(self, key: str) -> StateTree:
        """Remove ``key``; a key that is absent leaves the tree unchanged."""
        node = _delete(self.node, path_of(key), key.encode("utf-8"))
        if node is self.node:
            return self
        return StateTree(node=node, count=self.count - 1)

    def get(self, key: str) -> bytes | None:
        """The canonical bytes stored under ``key``, or ``None``."""
        node = self.node
        path = path_of(key)
        while True:
            if isinstance(node, _Empty):
                return None
            if isinstance(node, Leaf):
                return node.value if node.path == path else None
            if _bits(path, node.depth, node.nbits) != node.prefix:
                return None
            node = node.left if _bit(path, node.depth + node.nbits) == 0 else node.right

    def prove(self, key: str) -> StateProof:
        """The path from the root to ``key``'s position, as :class:`StateProof`."""
        node = self.node
        path = path_of(key)
        steps: list[tuple[int, bytes]] = []
        while True:
            if isinstance(node, _Empty):
                return StateProof(steps=tuple(steps))
            if isinstance(node, Leaf):
                return StateProof(steps=tuple(steps), leaf=node)
            if _bits(path, node.depth, node.nbits) != node.prefix:
                return StateProof(
                    steps=tuple(steps),
                    branch=(node.nbits, node.prefix, node.left.digest, node.right.digest),
                )
            if _bit(path, node.depth + node.nbits) == 0:
                steps.append((node.nbits, node.right.digest))
                node = node.left
            else:
                steps.append((node.nbits, node.left.digest))
                node = node.right

    @classmethod
    def from_leaves(cls, leaves: Mapping[str, bytes]) -> StateTree:
        """Build a tree from a full leaf map, for a state being restored."""
        tree = cls()
        for key in sorted(leaves):
            tree = tree.set(key, leaves[key])
        return tree


def verify(root: bytes, key: str, proof: StateProof) -> bytes | None:
    """Check ``proof`` against ``root`` and return the committed value.

    Returns the leaf's bytes when ``key`` is present, ``None`` when the proof
    shows it is absent, and raises :class:`~sccp.errors.StateError` when the
    proof does not belong to ``root``. A forged proof never yields a value.
    """
    if len(root) != 32:
        raise StateError("a state root is a 32-byte digest")
    path = path_of(key)
    depth = 0
    shape: list[tuple[int, int, int, bytes]] = []
    for nbits, sibling in proof.steps:
        if len(sibling) != 32:
            raise StateError("a state proof step needs a 32-byte sibling digest")
        # Bound the step before indexing the path: a branch at this depth
        # consumes ``nbits`` prefix bits and then needs one bit to turn on, so
        # ``depth + nbits`` must still be inside the 256-bit path. Checking
        # after :func:`_bit` -- as this did -- turned a forged, over-long prefix
        # into an ``IndexError`` instead of a refusal.
        if nbits < 0 or depth + nbits >= PATH_BITS:
            raise StateError("a state proof walks past the end of a key's path")
        shape.append((depth, nbits, _bit(path, depth + nbits), sibling))
        depth += nbits + 1

    leaf = proof.leaf
    if leaf is not None:
        if leaf_digest(leaf.key, leaf.value) != leaf.digest:
            raise StateError("a state proof leaf does not hash to its own digest")
        try:
            leaf_path = path_of(leaf.key.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise StateError("a state proof leaf's key is not UTF-8") from exc
        if len(leaf.path) != 32 or leaf_path != leaf.path:
            raise StateError("a state proof leaf is not at the path its key hashes to")
        if _divergence(leaf.path, path, 0) < depth:
            raise StateError("a state proof leaf diverges before the position it was placed at")

    if proof.branch is not None:
        nbits, prefix, left, right = proof.branch
        if not 0 <= nbits <= PATH_BITS or depth + nbits > PATH_BITS:
            raise StateError("a state proof branch has an impossible prefix length")
        if len(left) != 32 or len(right) != 32:
            raise StateError("a state proof branch needs two 32-byte child digests")
        if _bits(path, depth, nbits) == prefix:
            raise StateError("a state proof branch does not diverge from the key's path")
        if leaf is not None:
            raise StateError("a state proof cannot end at both a leaf and a branch")
        digest = branch_digest(depth, prefix, nbits, left, right)
    elif leaf is not None:
        digest = leaf.digest
    else:
        digest = EMPTY_ROOT

    for at, nbits, turn, sibling in reversed(shape):
        prefix = _bits(path, at, nbits)
        left, right = (digest, sibling) if turn == 0 else (sibling, digest)
        digest = branch_digest(at, prefix, nbits, left, right)
    if digest != root:
        raise StateError("a state proof does not lead to the given root")
    if leaf is None or leaf.key != key.encode("utf-8"):
        return None
    return leaf.value


__all__ = [
    "EMPTY",
    "PATH_BITS",
    "Branch",
    "Leaf",
    "Node",
    "StateProof",
    "StateTree",
    "branch_digest",
    "leaf_digest",
    "path_of",
    "verify",
]
