"""The complexity ratchet's scores, recounted (audit Y-02).

``pyproject.toml`` states the convention precisely: "The functions that were
already above it carry a ``# noqa: C901`` with their score, so the debt is
visible at the definition and cannot grow unnoticed." ``ruff`` makes the
*existence* of the noqa a lint error when it is unused, but nothing checks the
number: a function recorded at 20 can be edited to 45, the comment silently
becomes a lie, and the lint stays green because the noqa is still doing its job.

So this test recounts. The count comes from ``ruff`` itself (``--ignore-noqa`` is
what makes a suppressed function report at all) rather than from a second
implementation of the mccabe rules, which would eventually disagree with the tool
the comment exists to satisfy.

Two failure modes are covered:

* a recorded score *below* the real one -- the lie;
* a function above the bar with no recorded score -- the silent addition.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = "src"

BAR = 20
"""``[tool.ruff.lint.mccabe] max-complexity``: functions above it must say so."""

RECORDED = re.compile(r"#\s*noqa:\s*C901\s+complexity\s+(?P<score>\d+)")
REPORTED = re.compile(r"is too complex \((?P<score>\d+) > \d+\)")


def _recorded_scores() -> dict[tuple[str, int], int]:
    """``(path, line) -> score`` for every ``# noqa: C901  complexity N`` in ``src``."""
    found: dict[tuple[str, int], int] = {}
    for path in sorted((ROOT / SRC).rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for number, line in enumerate(text.splitlines(), 1):
            match = RECORDED.search(line)
            if match is not None:
                found[(str(path.relative_to(ROOT)), number)] = int(match.group("score"))
    return found


def _measured_scores() -> dict[tuple[str, int], int]:
    """``(path, line) -> complexity`` for every function ``ruff`` counts above ``BAR``."""
    ruff = shutil.which("ruff")
    if ruff is None:  # pragma: no cover - CI lints with ruff, so it is always installed
        pytest.skip("ruff is not installed, so the recorded scores cannot be recounted")
    result = subprocess.run(
        [
            ruff,
            "check",
            "--select",
            "C901",
            "--ignore-noqa",
            "--config",
            f"lint.mccabe.max-complexity={BAR}",
            "--output-format",
            "json",
            SRC,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode in (0, 1), f"ruff failed to run: {result.stderr.strip()}"
    measured: dict[tuple[str, int], int] = {}
    for diagnostic in json.loads(result.stdout or "[]"):
        match = REPORTED.search(diagnostic.get("message", ""))
        if match is None:  # pragma: no cover - any other C901 message shape
            continue
        location = diagnostic["location"]
        path = str(Path(diagnostic["filename"]).resolve().relative_to(ROOT))
        measured[(path, location["row"])] = int(match.group("score"))
    return measured


def test_a_recorded_complexity_score_is_not_below_the_real_one() -> None:
    """The number beside the ``noqa`` must be the number ruff counts."""
    recorded = _recorded_scores()
    assert recorded, "no `# noqa: C901  complexity N` in src: the convention lost its scores"
    measured = _measured_scores()
    stale: list[str] = []
    for (path, line), score in sorted(recorded.items()):
        actual = measured.get((path, line))
        if actual is None:
            stale.append(
                f"{path}:{line} records complexity {score}, but ruff counts nothing above "
                f"{BAR} there: drop the noqa or lower the score"
            )
        elif actual > score:
            stale.append(
                f"{path}:{line} records complexity {score}, ruff counts {actual}: "
                "the score is a lie, and the debt grew unnoticed"
            )
    assert not stale, "complexity scores are stale (audit Y-02):\n  " + "\n  ".join(stale)


def test_every_function_above_the_bar_records_its_score() -> None:
    """A new function over ``BAR`` has to declare its debt, not just suppress it."""
    recorded = _recorded_scores()
    missing = [
        f"{path}:{line} is complexity {score}"
        for (path, line), score in sorted(_measured_scores().items())
        if (path, line) not in recorded
    ]
    assert not missing, (
        f"functions above the complexity bar of {BAR} without a `# noqa: C901  "
        "complexity N` score (audit Y-02):\n  " + "\n  ".join(missing)
    )
