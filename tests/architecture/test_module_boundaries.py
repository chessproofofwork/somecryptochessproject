"""Import-boundary contracts that a passing behavioural suite cannot see.

The audit's layering findings were not bugs: nothing in the suite fails when the
parameter layer loads a chess engine (D-09) or when a wire type is defined inside
a web application (D-12). They are checked here, as contracts, so the next
import that crosses a boundary is a failing test rather than a convention nobody
noticed.

Run with ``pytest tests/architecture``. Each check shells out to a fresh
interpreter because ``sys.modules`` is process-global: a test that imported
``sccp.chess`` earlier would make every later assertion vacuous.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _modules_after_import(module: str) -> set[str]:
    """The top-level modules a fresh interpreter holds after ``import <module>``."""
    code = (
        "import sys, json\n"
        f"import {module}\n"
        "print(json.dumps(sorted({name.split('.')[0] for name in sys.modules})))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    import json

    return set(json.loads(completed.stdout))


def test_the_parameter_layer_imports_without_chess() -> None:
    """``sccp.config`` is the layer everything else is written against (D-09).

    It needs a variant registry, not a board: the ruleset *implementations*
    (python-chess board factories, opening book) live in :mod:`sccp.chess` and
    register themselves there. Importing the parameter layer must not load a
    game engine, because 49 of the package's modules import it -- the CLI help
    path, token note rendering and the witness included.
    """
    imported = _modules_after_import("sccp.config")
    assert "chess" not in imported


def test_the_match_models_import_without_a_web_framework() -> None:
    """``MatchView`` and ``ClockBundle`` are protocol, not relay internals (D-12).

    Both are serialised into witness-signed artefacts and parsed by consensus
    code. The standalone witness needs them and an Ed25519 key, not FastAPI.
    """
    imported = _modules_after_import("sccp.protocol.match")
    assert "fastapi" not in imported
    assert "starlette" not in imported


def test_the_witness_does_not_depend_on_the_miner_package() -> None:
    """A relay and a witness are sibling roles, not layers (D-12).

    The witness used to import two wire models from ``sccp.miner.matchmaker``,
    which made the relay application part of the witness's import graph. The
    models moved to :mod:`sccp.protocol.match`; this keeps them there.
    """
    import ast

    offenders: list[str] = []
    for path in sorted((ROOT / "src" / "sccp" / "witness").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("sccp.miner"):
                offenders.append(f"{path.name}: from {node.module} import ...")
            elif isinstance(node, ast.Import):
                offenders.extend(
                    f"{path.name}: import {alias.name}"
                    for alias in node.names
                    if alias.name.startswith("sccp.miner")
                )
    assert offenders == []
