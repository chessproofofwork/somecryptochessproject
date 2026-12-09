"""The import graph must stay acyclic (``SYSTEM_DESIGN_AUDIT_12_3_26.md`` §2.1).

The audit extracted the package graph from the AST of all 101 modules and found
that a DFS over the *module* graph reports no cycle -- a real achievement at this
size, and one that nothing used to protect: a one-line ``import sccp.node``
inside ``chain/`` would have made the consensus layer depend on the HTTP service
and no test would have failed.

Two things make a naive extraction wrong, and both are tested here rather than
assumed:

* ``if TYPE_CHECKING:`` blocks are not import-time dependencies. ``sccp.errors``
  is the clearest case -- it names four failure classes from ``chain``, ``light``
  and ``protocol`` for annotations only, and counting those would report a cycle
  that does not exist at runtime.
* imports inside a function body are lazy. They cannot create an import cycle
  because the module is already loaded when the function runs, and several
  deliberate cycle-breakers in this tree look like that.

So the graph below is "what this module loads when it is imported", which is the
graph an import cycle actually lives in. Package-level cycles (``light`` and
``node``, ``config`` and ``chess``) are a separate, deliberately allowed question
and are not asserted here.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src" / "sccp"


def _module_name(path: Path) -> str:
    """``src/sccp/chain/block.py`` -> ``sccp.chain.block``."""
    return ".".join(path.relative_to(ROOT / "src").with_suffix("").parts)


def _is_type_checking(test: ast.expr) -> bool:
    """Whether an ``if`` test is ``TYPE_CHECKING`` or ``typing.TYPE_CHECKING``."""
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    if isinstance(test, ast.Attribute):
        return test.attr == "TYPE_CHECKING"
    return False


def _resolve(imported: str, module: str, level: int) -> str:
    """Absolute module name for ``imported``, honouring ``from .`` (``level``)."""
    if not level:
        return imported
    package = module.split(".")[:-level]
    return ".".join((*package, imported)) if imported else ".".join(package)


def _module_scope_imports(tree: ast.Module, module: str) -> set[str]:
    """Every ``sccp`` module ``tree`` imports at import time."""
    found: set[str] = set()

    def walk(nodes: list[ast.stmt]) -> None:
        for node in nodes:
            if isinstance(node, ast.If) and _is_type_checking(node.test):
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                # A class body runs at import time, but no module here loads a
                # dependency from inside one; methods are lazy either way.
                continue
            if isinstance(node, ast.Import):
                found.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                base = _resolve(node.module or "", module, node.level)
                found.add(base)
                found.update(f"{base}.{alias.name}" for alias in node.names)
            elif isinstance(node, (ast.If, ast.Try, ast.With)):
                walk(node.body)
                walk(getattr(node, "orelse", []))

    walk(tree.body)
    return {name for name in found if name == "sccp" or name.startswith("sccp.")}


def _graph() -> dict[str, set[str]]:
    """The import-time dependency graph of ``src/sccp``, import names resolved."""
    modules = {_module_name(path): path for path in SOURCE.rglob("*.py")}
    graph: dict[str, set[str]] = {}
    for name, path in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        targets: set[str] = set()
        for imported in _module_scope_imports(tree, name):
            target = imported
            while target not in modules and "." in target:
                target = target.rsplit(".", 1)[0]
            if target in modules and target != name:
                targets.add(target)
        graph[name] = targets
    return graph


def _cycles(graph: dict[str, set[str]]) -> list[list[str]]:
    """The strongly connected components that are cycles, each as a sorted list."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    counter = [0]
    found: list[list[str]] = []

    def visit(node: str) -> None:
        index[node] = low[node] = counter[0]
        counter[0] += 1
        stack.append(node)
        on_stack.add(node)
        for neighbour in sorted(graph.get(node, ())):
            if neighbour not in index:
                visit(neighbour)
                low[node] = min(low[node], low[neighbour])
            elif neighbour in on_stack:
                low[node] = min(low[node], index[neighbour])
        if low[node] == index[node]:
            component: list[str] = []
            while True:
                popped = stack.pop()
                on_stack.discard(popped)
                component.append(popped)
                if popped == node:
                    break
            if len(component) > 1:
                found.append(sorted(component))

    for node in sorted(graph):
        if node not in index:
            visit(node)
    return found


def test_the_sccp_import_graph_has_no_cycle() -> None:
    """The property the audit found, and asked to be protected (§2.1)."""
    graph = _graph()
    assert graph, "the extraction must see the package"
    cycles = _cycles(graph)
    assert cycles == [], "import cycle(s): " + "; ".join(" -> ".join(cycle) for cycle in cycles)


def test_the_errors_module_loads_nothing_of_ours() -> None:
    """``sccp.errors`` is the bottom of the graph, not a participant in a cycle.

    It names four failure classes for annotations only, so this pins the reason
    ``TYPE_CHECKING`` blocks are excluded: the file must keep importing nothing
    at runtime, and it must still be the file that has those type-only imports.
    """
    tree = ast.parse((SOURCE / "errors.py").read_text(encoding="utf-8"))
    assert _module_scope_imports(tree, "sccp.errors") == set()
    assert any(
        isinstance(node, ast.If) and _is_type_checking(node.test) for node in ast.walk(tree)
    ), "errors.py no longer has a TYPE_CHECKING block; is this test still about it?"


def test_the_cycle_detector_finds_a_cycle() -> None:
    """A detector that finds nothing would make the check above vacuous."""
    graph = {
        "sccp.a": {"sccp.b"},
        "sccp.b": {"sccp.c"},
        "sccp.c": {"sccp.a"},
        "sccp.d": {"sccp.a"},
    }
    assert _cycles(graph) == [["sccp.a", "sccp.b", "sccp.c"]]
    assert _cycles({"sccp.a": {"sccp.b"}, "sccp.b": set()}) == []
