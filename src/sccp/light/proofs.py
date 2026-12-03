"""What a light client accepts instead of a block: two merkle proofs.

A header commits to two roots. ``state_root`` commits to every ledger leaf
through the radix trie of :mod:`sccp.chain.state_tree`, and ``merkle_root``
commits to the block body through :func:`sccp.chain.block.body_root`. A client
that has verified the header can therefore be convinced of one ledger leaf, or
of one transaction's presence, by a path no bigger than a few hundred bytes --
and it verifies that path itself, against a root it derived from the header
rather than a root it was told.

Two details make these documents safe to accept from an untrusted node:

* the client passes the root it trusts (:func:`verify_state_proof` compares
  ``document.state_root`` with it and then verifies against *its* root), so a
  node cannot answer about a different block than the one it was asked about;
* a leaf's ``value`` travels as JSON and is re-canonicalised by the verifier
  (:func:`sccp.serialization.canonical_json`), because it is the *bytes* the
  tree committed to that matter. A prover that spells the same number
  differently, or slips a float in, fails the leaf digest instead of being
  silently accepted.
"""

from __future__ import annotations

from typing import Annotated, NoReturn

from pydantic import Field, StringConstraints

from sccp.chain.block import verify_body_merkle_path
from sccp.chain.state_tree import PATH_BITS, Leaf, StateProof
from sccp.chain.state_tree import verify as verify_state_trie
from sccp.errors import LightClientError, SerializationError, StateError
from sccp.light.failures import LightFailure
from sccp.protocol.models import DigestHex, ProtocolModel
from sccp.serialization import canonical_json

HexPrefix = Annotated[str, StringConstraints(pattern=r"^([0-9a-f]{2})*$")]
"""A branch prefix as whole bytes of lowercase hex, most significant first."""


class StateProofStep(ProtocolModel):
    """One level of the walk: the sibling digest that was *not* taken."""

    nbits: int = Field(ge=0, le=PATH_BITS - 1)
    """How many bits the branch at this level skipped before splitting.

    At most ``PATH_BITS - 1``: the branch sits at ``depth + nbits`` inside a
    256-bit path and the walk still needs the one bit that turns, so a step
    declaring the whole path leaves no bit to turn on and cannot be honest.
    ``sccp.chain.state_tree.verify`` refuses the same condition; the bound here
    is the one the wire document is parsed against, so an over-long prefix is
    a malformed document rather than a proof that fails to verify.
    """
    sibling: DigestHex


class StateProofLeaf(ProtocolModel):
    """The leaf the walk ended at -- which may be a different key's leaf.

    A leaf whose ``key`` is not the queried key is a proof of *absence*: the
    position is taken by someone else, so the queried key is not in the tree.
    """

    key: str = Field(min_length=1)
    value: object
    """The canonical JSON document committed for this leaf."""
    path: DigestHex
    digest: DigestHex


class StateProofBranch(ProtocolModel):
    """A branch the queried key diverges from before any leaf is reached."""

    nbits: int = Field(ge=0, le=PATH_BITS)
    prefix_hex: HexPrefix
    left: DigestHex
    right: DigestHex


class StateProofView(ProtocolModel):
    """A membership or absence proof for one ledger key at one height."""

    network: str = Field(min_length=1, max_length=32)
    key: str = Field(min_length=1)
    height: int = Field(ge=0)
    block_hash: DigestHex
    state_root: DigestHex
    value: object | None = None
    """The committed document for ``key``, or ``None`` when the proof shows absence."""
    leaf: StateProofLeaf | None = None
    branch: StateProofBranch | None = None
    steps: tuple[StateProofStep, ...] = Field(default_factory=tuple)


class BodyProofView(ProtocolModel):
    """An inclusion proof for one transaction or proof id in a block body."""

    network: str = Field(min_length=1, max_length=32)
    txid: str
    height: int = Field(ge=0)
    block_hash: DigestHex
    merkle_root: DigestHex
    index: int = Field(ge=0)
    count: int = Field(ge=1)
    path: tuple[str | None, ...]
    """Sibling digests, leaf first; ``None`` where the tree promoted a lone node."""


def _fail(reason: LightFailure, message: str) -> NoReturn:
    raise LightClientError(reason, message)


def state_proof_from(document: object) -> StateProofView:
    """Parse a state proof document, refusing anything that is not one."""
    try:
        return StateProofView.model_validate(document)
    except ValueError as exc:
        _fail(LightFailure.TRANSPORT, f"malformed state proof: {exc}")


def body_proof_from(document: object) -> BodyProofView:
    """Parse a body proof document, refusing anything that is not one."""
    try:
        return BodyProofView.model_validate(document)
    except ValueError as exc:
        _fail(LightFailure.TRANSPORT, f"malformed body proof: {exc}")


def verify_state_proof(document: StateProofView, *, state_root: str) -> object | None:
    """Verify a state proof against a root this client trusts.

    Returns the committed document when the key is present and ``None`` when the
    proof establishes its absence. ``state_root`` must come from a header the
    client verified itself; the document's own claim is only compared with it,
    never believed.
    """
    if document.state_root != state_root:
        _fail(
            LightFailure.PROOF,
            f"proof is against state root {document.state_root}, the verified header "
            f"commits to {state_root}",
        )
    proof = StateProof(
        steps=tuple((step.nbits, bytes.fromhex(step.sibling)) for step in document.steps),
        leaf=None if document.leaf is None else _leaf(document.leaf),
        branch=None if document.branch is None else _branch(document.branch),
    )
    try:
        committed = verify_state_trie(bytes.fromhex(state_root), document.key, proof)
    except (StateError, SerializationError, IndexError) as exc:
        # ``IndexError`` is belt and braces: the trie verifier bounds every step
        # before it indexes the path, but a refusal must never depend on that
        # arithmetic staying right, so a slip surfaces as a rejected proof.
        _fail(LightFailure.PROOF, f"state proof does not verify: {exc}")
    if committed is None:
        if document.value is not None:
            _fail(
                LightFailure.PROOF,
                f"proof shows {document.key} is absent, but a value was sent with it",
            )
        return None
    if document.value is None:
        _fail(LightFailure.PROOF, f"proof carries no value for {document.key}")
    try:
        encoded = canonical_json(document.value)
    except SerializationError as exc:
        _fail(LightFailure.PROOF, f"state value is not canonical JSON: {exc}")
    if encoded != committed:
        _fail(
            LightFailure.PROOF,
            f"the value sent for {document.key} is not the one the state root commits to",
        )
    return document.value


def _leaf(leaf: StateProofLeaf) -> Leaf:
    """Turn a wire leaf back into the trie's own leaf type."""
    try:
        return Leaf(
            path=bytes.fromhex(leaf.path),
            key=leaf.key.encode("utf-8"),
            value=canonical_json(leaf.value),
            digest=bytes.fromhex(leaf.digest),
        )
    except (UnicodeEncodeError, SerializationError) as exc:
        _fail(LightFailure.PROOF, f"state proof leaf is not canonical: {exc}")


def _branch(branch: StateProofBranch) -> tuple[int, int, bytes, bytes]:
    """``(nbits, prefix, left, right)``, with the prefix checked to fit."""
    prefix = int(branch.prefix_hex, 16) if branch.prefix_hex else 0
    if prefix.bit_length() > branch.nbits:
        _fail(
            LightFailure.PROOF,
            f"branch prefix {branch.prefix_hex} does not fit in {branch.nbits} bits",
        )
    return (
        branch.nbits,
        prefix,
        bytes.fromhex(branch.left),
        bytes.fromhex(branch.right),
    )


def verify_body_proof(
    document: BodyProofView, *, merkle_root: str, txid: str | None = None
) -> None:
    """Check that ``document.txid`` is in the body committed by ``merkle_root``.

    ``merkle_root`` must be the one from a verified header. ``txid``, when given,
    is the id the caller asked about: a node that answers about a different
    transaction has answered a different question.

    ``document.count`` is checked for consistency with the root rather than
    trusted: a header commits to the root, not to a body size, so a node can
    claim a longer body as long as the extra positions are the padding the tree
    would have used anyway. Nothing follows from that count except the position
    of ``txid``, which is pinned by the root.
    """
    if document.merkle_root != merkle_root:
        _fail(
            LightFailure.PROOF,
            f"proof is against merkle root {document.merkle_root}, the verified header "
            f"commits to {merkle_root}",
        )
    if txid is not None and document.txid != txid:
        _fail(
            LightFailure.PROOF,
            f"proof is for {document.txid}, this client asked about {txid}",
        )
    if not verify_body_merkle_path(
        merkle_root,
        index=document.index,
        count=document.count,
        item=document.txid,
        path=tuple(document.path),
    ):
        _fail(
            LightFailure.PROOF,
            f"{document.txid} is not at index {document.index} of the "
            f"{document.count}-item body committed by {merkle_root}",
        )


__all__ = [
    "BodyProofView",
    "StateProofBranch",
    "StateProofLeaf",
    "StateProofStep",
    "StateProofView",
    "body_proof_from",
    "state_proof_from",
    "verify_body_proof",
    "verify_state_proof",
]
