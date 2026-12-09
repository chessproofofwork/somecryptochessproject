"""The test tree, addressable as a package.

The suites themselves are still imported by *path*: pytest's default ``prepend``
import mode names a test module after the first directory above it that has no
``__init__.py``, which is what keeps duplicate basenames apart, so the suite
directories stay without one.

What this file buys is the shared helper. A distribution in ``site-packages`` can
ship its own top-level ``tests`` package -- this venv has one -- and a regular
package there shadows a namespace directory here, so a bare ``import support``
only worked because pytest also put ``tests/`` on ``sys.path``. ``from
tests.support import ...`` is unambiguous at runtime, and ``tests.support`` is
also the name mypy infers for the module, which is what the ``tests.*`` override
in ``pyproject.toml`` matches.
"""
