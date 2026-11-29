"""``sccp matchmaker``: the matchmaking relay."""

from __future__ import annotations

from pathlib import Path

from sccp.cli import app

from ._helpers import runner


def test_matchmaker_help_lists_run() -> None:
    result = runner.invoke(app, ["matchmaker", "--help"])
    assert result.exit_code == 0
    assert "run" in result.stdout


def test_matchmaker_run_refuses_bad_sweep_settings(tmp_path: Path) -> None:
    config = tmp_path / "relay.json"
    config.write_text("{}", encoding="utf-8")
    result = runner.invoke(
        app, ["matchmaker", "run", "--config", str(config), "--sweep-seconds", "0"]
    )
    assert result.exit_code == 2
    assert "--sweep-seconds must be positive" in result.output
