"""A light client: headers from genesis, then merkle proofs against them.

The client trusts one string, the genesis hash in
:class:`~sccp.config.NetworkParams`, and re-derives everything else: it verifies
each header's linkage, epoch, timestamp, difficulty and seal itself
(:mod:`sccp.light.headers`), then checks a ledger leaf or a transaction's place
in a block against the roots in a header it verified
(:mod:`sccp.light.proofs`, :mod:`sccp.light.client`).

What it cannot do is re-run a block, so it holds no ledger and weighs no bonds.
It is the right shape for a wallet -- "what does my address hold, and is this
payment in a block?" -- not for validating the network (PROTOCOL.md section
14.7).
"""

from __future__ import annotations

from sccp.light.client import (
    DEFAULT_PAGE,
    MAX_PAGES,
    HttpLightTransport,
    LightClient,
    LightTransport,
)
from sccp.light.failures import LightFailure
from sccp.light.headers import HeaderChain, HeaderPage, LightHeader
from sccp.light.proofs import (
    BodyProofView,
    StateProofBranch,
    StateProofLeaf,
    StateProofStep,
    StateProofView,
    body_proof_from,
    state_proof_from,
    verify_body_proof,
    verify_state_proof,
)

__all__ = [
    "DEFAULT_PAGE",
    "MAX_PAGES",
    "BodyProofView",
    "HeaderChain",
    "HeaderPage",
    "HttpLightTransport",
    "LightClient",
    "LightFailure",
    "LightHeader",
    "LightTransport",
    "StateProofBranch",
    "StateProofLeaf",
    "StateProofStep",
    "StateProofView",
    "body_proof_from",
    "state_proof_from",
    "verify_body_proof",
    "verify_state_proof",
]
