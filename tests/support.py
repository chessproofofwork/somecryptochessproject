"""Helpers shared by the unit suites (not fixtures; see ``conftest.py``).

Kept separate from ``conftest.py`` because a plain function is easier to import
from a test module than a fixture is to borrow, and because some fixtures want
the same helper.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sccp.config import DEVNET, NetworkParams

GENESIS_DIR = Path(__file__).resolve().parent.parent / "genesis"


def default_params() -> NetworkParams:
    """Devnet with a one-ply proof threshold, as its own rule set (audit D-14).

    ``model_copy`` would leave the embedded variant records at their production
    thresholds, so the document is revalidated: every variant has to agree with
    the one-ply schedule, or short test proofs built from a variant's own
    ``min_plies`` would be refused.

    The genesis pin is cleared because a different ``min_plies`` is a different
    rule set: its genesis header -- and therefore its genesis hash -- differs
    from the shipped devnet one, which is what the pin names.
    """
    document = DEVNET.model_dump()
    document["min_plies"] = 1
    document["variants"] = [{**variant, "min_plies": 1} for variant in document["variants"]]
    document["genesis_hash"] = None
    return NetworkParams.model_validate(document)


def load_test_genesis(path: Path, params: NetworkParams) -> tuple[Any, Any]:
    """Load a genesis document for a *modified* rule set (audit D-14).

    The document's allocations and timestamp are unchanged; what no longer
    applies is its declared hash and the network's pin, both of which name the
    shipped rule set.
    """
    from sccp.chain.genesis import parse_genesis_document

    document = json.loads(path.read_text(encoding="utf-8"))
    document.pop("hash", None)
    return parse_genesis_document(params.model_copy(update={"genesis_hash": None}), document)


def open_test_node(params: NetworkParams | None = None) -> Any:
    """A node on the test rule set, with a genesis that is rebuilt, not pinned.

    ``NodeService.open`` reads the shipped document and checks its declared
    hash; that document names the shipped rule set, so a test network has to
    build its own height-0 block (audit D-14). Everything else is the real
    service.
    """
    from sccp.chain.chain import Chain
    from sccp.chain.mempool import Mempool
    from sccp.node.service import NodeService

    resolved = params or default_params()
    block, state = load_test_genesis(GENESIS_DIR / "devnet.json", resolved)
    chain = Chain(params=resolved, genesis_block=block, genesis_state=state)
    return NodeService(
        params=resolved,
        chain=chain,
        mempool=Mempool(params=resolved, tip_state=state),
    )


def load_genesis_ignoring_declared_hash(path: Any, network: Any) -> tuple[Any, Any]:
    """``load_genesis`` for a rule set the shipped document was not written for.

    A genesis file declares its own hash, which names the *shipped* rule set. A
    test profile (drand off, one-ply proofs, an activation height) has a
    different genesis, so the declaration is dropped; the network's pin is
    checked as usual when one exists (audit D-14).
    """
    from sccp.chain.genesis import parse_genesis_document
    from sccp.config import get_network

    document = json.loads(Path(path).read_text(encoding="utf-8"))
    document.pop("hash", None)
    return parse_genesis_document(get_network(network), document)
