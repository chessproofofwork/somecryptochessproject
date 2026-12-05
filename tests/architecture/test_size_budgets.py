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
    # current allowance covers the shutdown path -- snapshotting the tip before
    # the handle goes, which is what makes a restart after a stop cheap -- and
    # nothing else; the next growth here is the extraction, not another twenty
    # lines.
    "src/sccp/node/service.py": 2_330,
    # `NodeRuntime` is the process supervisor; it is here so a second, ad-hoc
    # entry point in the CLI is a failing test rather than a habit.
    "src/sccp/node/run.py": 320,
    # State owns nineteen committed mappings, the merkle tree, the dirty-set
    # protocol, the snapshot format and the proof format.
    "src/sccp/chain/state.py": 1_950,
}

METHOD_BUDGETS: dict[str, int] = {
    "NodeService": 82,
    "State": 48,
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
    }
    count = _method_count(paths[class_name], class_name)
    assert count <= budget, (
        f"{class_name} has {count} methods, over its budget of {budget}. The audit's "
        "order is views -> sync -> registries; add to one of those instead."
    )
