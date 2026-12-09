"""What the type-check covers, pinned (audit T-02).

``mypy`` ran over ``src/sccp`` alone, so a test could call the node's API with the
wrong arity, pass a ``bytes`` where a ``str`` was expected or read an attribute
that a refactor had deleted, and the only thing that would notice was the test run
-- which is to say nothing noticed, because the test was green by asserting the
wrong thing or by not running at all.

Turning the tests on is not a one-line config change, and each of the pieces is
easy to undo by accident:

* the shared helper used to be reachable only as a bare ``import support``,
  because pytest put ``tests/`` on ``sys.path``; mypy needs a dotted name for it
  (``tests.support``), which needs a package marker in ``tests/`` and the
  repository root on the path instead;
* a ``tests/`` tree without ``__init__.py`` per suite gets bare, ambiguous module
  names, so a ``tests.*`` override matches nothing unless
  ``explicit_package_bases`` is on;
* pytest fixtures and their helpers are deliberately unannotated, so the two
  flags that would demand otherwise are relaxed -- and nothing else is.

Losing any one of those turns the suite's errors back into noise, and the natural
response to noise is to switch the check off again. So they are asserted here.

CI runs the same scope, because it is ``mypy`` with no path argument: a path
overrides ``files`` silently, and the tests half would go unchecked with nothing
failing. Both facts are pinned below -- the config that puts ``tests/`` in scope,
and the CI step that names no path -- so the scope stays a decision someone made
rather than one that drifted.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]

# `mypy` alone takes its paths from `files`; an argument overrides them, which is the
# one-character narrowing this file exists to prevent. The scope is captured from the
# same line only -- `\s` would cross the newline and read the next key as an argument.
_TYPE_CHECK = re.compile(r"^[ \t]*run:[ \t]*mypy(?:[ \t]+(?P<scope>[^\n]*))?$", re.MULTILINE)

RELAXED_IN_TESTS: dict[str, Any] = {
    "disallow_untyped_defs": False,
    "disallow_incomplete_defs": False,
    "disallow_untyped_calls": False,
}
"""The only settings a test module may be held to differently from ``src/``."""


def _pyproject() -> dict[str, Any]:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _mypy() -> dict[str, Any]:
    config: dict[str, Any] = _pyproject()["tool"]["mypy"]
    return config


def _overrides() -> list[dict[str, Any]]:
    """Every ``[[tool.mypy.overrides]]`` table, in file order."""
    found = _pyproject()["tool"]["mypy"].get("overrides", [])
    assert isinstance(found, list)
    return found


def _modules(override: dict[str, Any]) -> list[str]:
    module = override.get("module", [])
    return [module] if isinstance(module, str) else list(module)


def test_the_type_check_runs_over_the_tests_as_well_as_the_package() -> None:
    assert _mypy()["files"] == ["src/sccp", "tests"]


def test_a_test_module_gets_the_dotted_name_the_override_expects() -> None:
    """``explicit_package_bases`` is what makes ``module = ["tests.*"]`` match."""
    config = _mypy()
    assert config["explicit_package_bases"] is True
    assert "src" in config["mypy_path"]
    # `tests.support` has to be importable under that name at runtime too, which
    # is why the tree carries a package marker and pytest keeps the root on the
    # path: a distribution in site-packages ships its own top-level `tests`.
    assert (ROOT / "tests" / "__init__.py").is_file()
    assert "." in _pyproject()["tool"]["pytest"]["ini_options"]["pythonpath"]


def test_only_the_untyped_definitions_are_relaxed_for_the_tests() -> None:
    """Everything that catches a wrong call stays enforced in ``tests/``."""
    seen = {}
    for override in _overrides():
        if "tests.*" in _modules(override):
            seen = override
    assert seen, "no tests.* override: the suite would be checked at src/ strictness"
    relaxed = {key: seen[key] for key in RELAXED_IN_TESTS}
    assert relaxed == RELAXED_IN_TESTS
    # A blanket `ignore_errors` would pass a test suite over anything, including
    # the wrong-arity call the whole exercise is about.
    assert "ignore_errors" not in seen
    assert "disable_error_code" not in seen


def test_the_strictness_the_tests_are_held_to_is_the_rest_of_strict() -> None:
    """The relaxation above has to be the *only* one, or the message is a guess."""
    config = _mypy()
    assert config["strict"] is True
    assert config["warn_unreachable"] is True


def test_ci_type_checks_the_whole_configured_scope() -> None:
    """CI passes no path, so `mypy` checks `files` -- which includes the suite."""
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    scopes = [found.group("scope") for found in _TYPE_CHECK.finditer(workflow)]
    assert scopes, "no `run: mypy` step in ci.yml: nothing is type-checked in CI"
    for scope in scopes:
        assert not (scope or "").split(), (
            f"ci.yml type-checks {scope!r}. An argument overrides `[tool.mypy] files`"
            f" ({_mypy()['files']}), so the suite is only checked when CI passes no"
            " path at all. A narrower CI scope is a scope change: it needs the"
            " CHANGELOG and a new assertion here, not a quiet argument."
        )
