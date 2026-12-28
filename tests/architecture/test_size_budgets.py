"""Size budgets: a guard on the objects that hold the specification (audit D-11).

``NodeService`` and ``State`` are the two god objects the audit names. Size is
not a bug, and no behavioural test can see it -- which is exactly why the next
five hundred lines get added by reflex. These budgets pin today's size, so
growing one is a deliberate edit to this file and a reason in the commit
message, not an accident.

They are deliberately *not* tight: the number is a tripwire, not a target.
Raising a budget is fine when the change is justified -- adding a route or a
registry entry legitimately grows both. Reaching for one twice in a row is the
signal the audit is describing.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

FILE_BUDGETS: dict[str, int] = {
    # The node service is the ingest path, the read model for nine route groups,
    # the sync engine, the finality collector and the light-client server. The
    # audit found it at 2,257 lines; step 1 of its extraction plan (the pure
    # `*View` projections) moved ~170 of them to `node/views.py`, so the budget
    # comes down with it. `node/sync.py` and `chain/registries.py` are next. The
    # allowance covered the shutdown path -- snapshotting the tip before the
    # handle goes, which is what makes a restart after a stop cheap -- and
    # nothing else; 0.80.5 moved the pin by 22 lines for the duplicate-block
    # short-circuit in `_ingest_block` (a block already stored and persisted is
    # answered without writing, re-basing or indexing it again), which is a
    # behaviour fix on the path the audit called the god object's centre, not
    # drift. The next growth here is the extraction.
    "src/sccp/node/service.py": 2_362,
    # `NodeRuntime` is the process supervisor; it is here so a second, ad-hoc
    # entry point in the CLI is a failing test rather than a habit.
    "src/sccp/node/run.py": 320,
    # State owns nineteen committed mappings, the merkle tree, the dirty-set
    # protocol, the snapshot format and the proof format. 0.80.7 moved the pin
    # down by twenty lines and one method when the variant question collapsed to
    # one predicate: only standard chess is the network's variant, every custom
    # token's proof is an unweighed extra, and ``is_network_variant`` -- the
    # ``params.variants`` list it answered from, and the isolation height that
    # switched it on -- are gone.
    "src/sccp/chain/state.py": 1_932,
    # -- the five modules the 2026-12-08 review found unbudgeted (audit P-01).
    # Each budget is the file's size at the commit that added it: a no-op ratchet,
    # because the point is not to shrink them today but to stop the next screenful
    # going unnoticed. Where the extraction should go is named per module.
    #
    # The ledger's validation, and the place every new transaction kind lands.
    # 0.76.0 moved the pin by the amount it added, deliberately: the fee ceiling
    # (the optional ``max_fee`` key on the seven value-moving types, ``_check_fee``
    # and the docstrings saying why the stated half is signed) is a rules change,
    # not drift. The extraction when this next needs room is the payload-key table
    # (``ALLOWED``), which is schema rather than ledger.
    "src/sccp/chain/tx.py": 1_880,
    # The producer's whole loop: engine session, match driving, proof assembly.
    # The seam is the match lifecycle, which is why this and `matchmaker.py` are
    # budgeted together -- one is the engine, the other the schedule.
    "src/sccp/miner/engine_miner.py": 1_710,
    # Pairing, sessions, receipts and the relay HTTP API. `create_app` and the
    # session store are the two extractions named in audit P-03's neighbourhood.
    "src/sccp/miner/matchmaker.py": 1_740,
    # Block validation: header, body, rewards, proof application. `settle_block_
    # rewards` and `open_block_view` (audit C-01/C-02) were the seams that came
    # out of the 2026-12-08 review; the next one is the body checks. 0.80.5 moved
    # the pin by 11 lines, all of them the memoised drand verifier the proof
    # checklist now shares with the header path (one pairing per round instead of
    # one per block) and the comment saying why. 0.80.7 moved it by 54 lines for
    # token isolation and then, when that rule collapsed into "weighed proofs are
    # standard chess won by the sealer", by 117 more: the bound is now one
    # predicate (``weighed_proofs``), and a custom token's mint splits between
    # the sealer, its time-forfeit witnesses and the winning proofs
    # (``token_reward_payouts``), which ``BlockRewards`` carries so the validator
    # and the builder share one arithmetic. A new consensus rule in a validation
    # module is not drift; the body checks named here are still the seam.
    "src/sccp/chain/block.py": 1_682,
    # Wallet-side signing, DEX orders and hash locks: the client half of the same
    # protocol, and the file most likely to grow with a new order type.
    "src/sccp/wallet/service.py": 1_330,
}

METHOD_BUDGETS: dict[str, int] = {
    "NodeService": 82,
    # 0.80.7 added `is_network_variant` and then removed it again when the rule
    # collapsed into `weighed_proofs` in the block module, so the budget is back
    # where it was.
    "State": 48,
    # The three classes audit P-01 named as unbudgeted. Counted the same way as
    # the two above: a method is a `def` in the class body, nested ones excluded.
    "Mempool": 32,
    "Matchmaker": 45,
    "WalletService": 38,
}


def _tree(path: str) -> ast.Module:
    return ast.parse((ROOT / path).read_text(encoding="utf-8"))


@pytest.mark.parametrize(("path", "budget"), sorted(FILE_BUDGETS.items()))
def test_a_module_holding_consensus_does_not_keep_growing(path: str, budget: int) -> None:
    """Line count, pinned so the next screenful is a decision."""
    lines = len((ROOT / path).read_text(encoding="utf-8").splitlines())
    assert lines <= budget, (
        f"{path} is {lines} lines, over its {budget}-line budget. Extracting a seam "
        "(node/views.py, node/sync.py, chain/registries.py) is the intended response; "
        "raising the budget is the other, and it should be a deliberate one."
    )


def _method_count(path: str, class_name: str) -> int:
    for node in _tree(path).body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return sum(
                isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) for item in node.body
            )
    raise AssertionError(f"{class_name} not found in {path}")


@pytest.mark.parametrize(("class_name", "budget"), sorted(METHOD_BUDGETS.items()))
def test_a_god_object_does_not_acquire_more_methods(class_name: str, budget: int) -> None:
    """Method count per class, pinned for the same reason as the line count."""
    paths = {
        "NodeService": "src/sccp/node/service.py",
        "State": "src/sccp/chain/state.py",
        "Mempool": "src/sccp/chain/mempool.py",
        "Matchmaker": "src/sccp/miner/matchmaker.py",
        "WalletService": "src/sccp/wallet/service.py",
    }
    count = _method_count(paths[class_name], class_name)
    assert count <= budget, (
        f"{class_name} has {count} methods, over its budget of {budget}. The audit's "
        "order is views -> sync -> registries; add to one of those instead."
    )
