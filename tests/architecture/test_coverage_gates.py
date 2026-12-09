"""The coverage gates, pinned (audit T-01).

``--cov-fail-under`` is a number inside a workflow line. Nothing about it is typed,
imported or exercised: raising a floor is a code change anyone can review, but
*lowering* one turns the gate into decoration in a single-character diff that looks
like a tidy-up. Finding T-01 asked for the consensus core's own floor because the
aggregate bar hides a well-covered module losing ground while the total stays green,
and the answer to "the gate is a ratchet that only moves up" has to be a test, not a
comment in the YAML.

Each gate is asserted three ways: that CI still runs it, that its floor is at least
the value recorded below, and that a Makefile target reproduces it -- a gate that
cannot be run locally is one a developer meets for the first time when a PR goes red.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

GATES: dict[frozenset[str], int] = {
    # Whole package: breadth, and the floor every module counts towards.
    frozenset({"sccp"}): 85,
    # Crypto and serialization: a single wrong branch here is a forged signature or
    # a digest that disagrees with another implementation.
    frozenset({"sccp.crypto", "sccp.serialization"}): 95,
    # The consensus core (T-01): whether a block is valid. Measured 86.9% when the
    # gate landed, and 92.4% once the refusal suites were written -- genesis
    # documents, `check_proof`'s rule set, the timeout/dispute/slash evidence, the
    # beacon, the clocks, pairing, opening refs and the state-tree proofs. The
    # 92% target the finding named is now the floor, not a hope.
    frozenset({"sccp.chain", "sccp.protocol"}): 92,
}

_COVERAGE = re.compile(r"--cov=(?P<scope>[^\s]+)")
_FLOOR = re.compile(r"--cov-fail-under=(?P<floor>\d+)")


def _ci_gates() -> dict[frozenset[str], int]:
    """Every step in ``ci.yml`` that gates on coverage, keyed by the scopes it measures."""
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    gates: dict[frozenset[str], int] = {}
    for line in workflow.splitlines():
        floor = _FLOOR.search(line)
        if floor is None:
            continue
        gates[frozenset(_COVERAGE.findall(line))] = int(floor.group("floor"))
    return gates


def _makefile_targets() -> dict[str, str]:
    """Target name -> body, with continuations joined so a split command still matches."""
    text = (ROOT / "Makefile").read_text(encoding="utf-8").replace("\\\n", " ")
    return {
        block.split(":", 1)[0].strip(): block
        for block in re.split(r"^(?=[A-Za-z0-9_-]+:)", text, flags=re.MULTILINE)
        if re.match(r"^[A-Za-z0-9_-]+:", block)
    }


def _runs(body: str, flag: str) -> bool:
    """Does this recipe pass ``flag`` exactly -- ``--cov=sccp`` is not ``--cov=sccp.chain``."""
    return re.search(rf"{re.escape(flag)}(?:\s|$)", body) is not None


def test_ci_still_runs_every_gate() -> None:
    gates = _ci_gates()
    for scopes in GATES:
        assert scopes in gates, (
            f"ci.yml no longer gates coverage over {sorted(scopes)}. A gate that was"
            " removed is a finding reopened; if the scope moved, update the map here."
        )


def test_no_gate_was_lowered() -> None:
    gates = _ci_gates()
    lowered = {
        sorted(scopes): (gates[scopes], floor)
        for scopes, floor in GATES.items()
        if scopes in gates and gates[scopes] < floor
    }
    assert not lowered, (
        f"ci.yml lowered a coverage floor: {lowered} (measured, recorded). The gates"
        " are ratchets: they hold the measured value and only ever move up, so raising"
        " one needs a green run at the higher number and lowering one needs the"
        " decision written down (CHANGELOG + audit appendix), not just this number."
    )


def test_every_gate_is_reproducible_locally() -> None:
    targets = _makefile_targets()
    for scopes, floor in GATES.items():
        flag = f"--cov-fail-under={floor}"
        matching = [
            name
            for name, body in targets.items()
            if _runs(body, flag) and all(_runs(body, f"--cov={scope}") for scope in scopes)
        ]
        assert matching, (
            f"no Makefile target runs the {sorted(scopes)} gate at {floor}%: CI would be"
            " the first place a developer meets it. Add one next to `cov` and `cov-gate`."
        )
