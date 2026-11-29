"""``python -m sccp.cli`` and the ``sccp`` console script both land on the app."""

from __future__ import annotations

from . import app

if __name__ == "__main__":  # pragma: no cover - console-script parity
    app()
