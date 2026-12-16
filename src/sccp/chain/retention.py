"""Retention sweeps for the records the bond-free rewrite left write-only.

The rewrite added consensus records that are created once and never removed: a
resolved timeout claim lives until the end of the world, and the raw
availability/reveal entries for an epoch outlive the block that already turned
them into that epoch's roster (audit L-07). Nothing reads either once its window
has passed, so every full node carried them forever and a snapshot grew with the
chain rather than with the live set.

Both sweeps are deterministic functions of the state and the block's height --
they read no clock, no peer and no policy -- so every node drops the same keys in
the same block. Neither map is a leaf of ``state_root`` (``State.leaf_count``
counts accounts, pools, hash locks, swap commitments, tokens and the finalised
checkpoint only), so a sweep changes what a node *remembers* rather than the root
its blocks commit. What it must not do is remove a record a later block still
reads, which is what the two retention windows exist to guarantee.

``epochs`` was the third write-only map, and the reason it stayed one is that
attestations were unbounded in age: a checkpoint at any past epoch boundary could
still be attested, so ``verify_attestations`` might read an epoch record
arbitrarily far in the future, and dropping one would make a block that used to
be valid invalid. 0.76.0 closed that hole from the other end --
``NetworkParams.attestation_window_epochs`` bounds how old an attested checkpoint
may be -- which is what makes :func:`prune_epochs` safe: past the window nothing
in the protocol can name the record again. The two older sweeps keep their own
windows for the same reason, and all three are deterministic functions of the
state and the block's height.
"""

from __future__ import annotations

from typing import Final

from sccp.chain.state import State, epoch_of
from sccp.errors import StateError

EPOCH_COMMITMENT_RETENTION_EPOCHS: Final = 1
"""How long the raw ``availability``/``reveals`` entries outlive their epoch.

They are read only while their epoch is being built, so one epoch of retention
keeps the entries for the epoch that is opening now.
"""

TIMEOUT_CLAIM_RETENTION_WINDOWS: Final = 2
"""How many ``claim_window`` blocks a resolved timeout claim is kept for.

A ``time_forfeit`` proof names a claim, and a proof may only reference a game
inside the ``claim_window`` that follows it, so one window already covers every
block that can still read the claim. The second is margin for the off-by-one at
the window's edge, where a wrongly pruned record would reject a valid block.
"""


def prune_settled_timeout_claims(state: State, height: int, *, retention: int) -> int:
    """Delete timeout claims resolved at least ``retention`` blocks ago; return how many.

    A claim is read in three places: ``validate_claim`` (at most one open claim per
    match), ``timeout.validate_dispute``/``finalise_claim`` while the claim is
    live, and a ``time_forfeit`` proof that names it. Once a claim is resolved --
    disputed or finalised -- only the third can still reach it, and
    :data:`TIMEOUT_CLAIM_RETENTION_WINDOWS` outlives that window.

    An **open** claim is never pruned: it is the record that stops a second claim
    for the same match, and its deadline is the only thing a dispute can be filed
    against.
    """
    if retention < 1:
        raise StateError("the timeout claim retention must be at least one block")
    stale: list[str] = []
    for claim_id, record in state.timeout_claims.items():
        if record.dispute_bond > 0:
            # A held bond must be released (or burned) before its record can be
            # forgotten; ``release_dispute_bonds`` runs before this sweep.
            continue
        resolved = record.disputed_height
        if record.finalised_height is not None:
            resolved = record.finalised_height
        if resolved is not None and resolved + retention <= height:
            stale.append(claim_id)
    for claim_id in sorted(stale):
        del state.timeout_claims[claim_id]
    return len(stale)


def prune_epoch_commitments(
    state: State, height: int, *, retention_epochs: int = EPOCH_COMMITMENT_RETENTION_EPOCHS
) -> int:
    """Drop raw availability/reveal entries for long-opened epochs; return how many.

    ``availability`` and ``reveals`` are inputs to one moment: the block that opens
    an epoch turns them into that epoch's roster, quotas and beacon, and every
    later reader uses the record. Nothing else reads them -- an ``availability``
    transaction must target an epoch at least ``availability_lead`` ahead of the
    current one, and a ``reveal`` must be mined before its epoch begins -- so
    entries for an epoch that opened ``retention_epochs`` epochs ago are dead
    weight in every snapshot.
    """
    if retention_epochs < 1:
        raise StateError("the epoch commitment retention must be at least one epoch")
    horizon = epoch_of(height, state.params) - retention_epochs
    stale = sorted({epoch for epoch in (*state.availability, *state.reveals) if epoch <= horizon})
    for epoch in stale:
        state.availability.pop(epoch, None)
        state.reveals.pop(epoch, None)
    return len(stale)


def prune_epochs(state: State, height: int, *, retention_epochs: int) -> int:
    """Delete epoch records older than ``retention_epochs``; return how many.

    An epoch record holds the roster a checkpoint at that epoch's last height is
    verified against, the availability commitments it was built from and the
    beacon it opened with -- a few kilobytes per epoch on a live network, kept
    forever because an attestation could once name any boundary (audit L-07).
    :attr:`NetworkParams.attestation_window_epochs` is the bound that makes
    dropping them safe: ``verify_attestations`` refuses a checkpoint more than
    that many epochs old, so an older record has no reader left in the protocol.

    The horizon is ``epoch_of(height) - retention_epochs`` and the comparison is
    strict, so the record at the window's edge survives -- the same arithmetic the
    finality check does, in the same direction. Nothing else reads a record older
    than the window: ``open_epoch`` reads the previous epoch, availability is
    committed ``availability_lead`` epochs ahead of the current one, and the tip's
    own record is always the newest. ``epochs`` is not a leaf of ``state_root``, so
    the sweep changes what a node remembers rather than the root its blocks
    commit, exactly like the two sweeps above.
    """
    if retention_epochs < 1:
        raise StateError("the epoch retention must be at least one epoch")
    horizon = epoch_of(height, state.params) - retention_epochs
    stale = [epoch for epoch in state.epochs if epoch < horizon]
    for epoch in stale:
        del state.epochs[epoch]
    return len(stale)


__all__ = [
    "EPOCH_COMMITMENT_RETENTION_EPOCHS",
    "TIMEOUT_CLAIM_RETENTION_WINDOWS",
    "prune_epoch_commitments",
    "prune_epochs",
    "prune_settled_timeout_claims",
]
