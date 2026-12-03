"""The stable reasons a light client refuses something it was served.

A light client has no ledger, so it cannot re-run a block; it can only re-check
what a header, a state proof and a body proof *prove by themselves*. Each of
those checks fails for one of a handful of reasons, and a caller (or a test)
should be able to branch on the reason rather than parse a sentence.
"""

from __future__ import annotations

from enum import StrEnum


class LightFailure(StrEnum):
    """Why a light client refused a header or a proof."""

    TRANSPORT = "transport"
    """The endpoint could not be read, or answered with a different shape."""
    NETWORK = "network"
    """The header or document is for another network."""
    GENESIS = "genesis"
    """The height-0 header does not hash to the network's pinned genesis."""
    VERSION = "version"
    """The header version is not the one this client implements."""
    HEIGHT = "height"
    """A header did not carry the height after the last one verified."""
    LINK = "link"
    """``prev_hash`` does not name the header this client verified before it."""
    EPOCH = "epoch"
    """``epoch`` is not ``height // epoch_length``."""
    TIMESTAMP = "timestamp"
    """The timestamp is not after the median time past."""
    DIFFICULTY = "difficulty"
    """``wins_required``/``seal_bits`` are not what the retarget schedule says."""
    SEAL = "seal"
    """The header hash does not meet the seal target it declares."""
    FINALITY = "finality"
    """A finality set names a checkpoint that contradicts this client's chain."""
    INCOMPLETE = "incomplete"
    """This client has not verified up to the height that was asked about."""
    PROOF = "proof"
    """A state or body proof does not verify against the trusted root."""


__all__ = ["LightFailure"]
