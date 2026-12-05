"""The root callback: global options, versions and the command tree."""

from __future__ import annotations

from sccp.cli import app
from sccp.version import version_string

from ._helpers import runner


def test_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == version_string()


def test_m4_help_lists_the_new_commands() -> None:
    for group, command in (
        ("node", "run"),
        ("miner", "run"),
        ("miner", "register"),
        ("miner", "renew"),
        ("miner", "availability"),
        ("miner", "reveal"),
        ("chain", "info"),
        ("chain", "blocks"),
        ("chain", "account"),
        ("chain", "verify"),
        ("wallet", "balance"),
        ("wallet", "send"),
        ("wallet", "history"),
        ("faucet", "send"),
        ("witness", "register"),
        ("witness", "unregister"),
        ("witness", "withdraw"),
        ("witness", "run"),
    ):
        result = runner.invoke(app, [group, "--help"])
        assert result.exit_code == 0, result.output
        assert command in result.stdout, (group, command)


def test_dex_and_bridge_series_are_available_from_the_cli() -> None:
    dex = runner.invoke(app, ["dex", "--help"])
    assert dex.exit_code == 0, dex.output
    for command in (
        "create-pool",
        "add-liquidity",
        "remove-liquidity",
        "swap",
        "quote",
        "tokens",
        "register-token",
    ):
        assert command in dex.stdout

    bridge = runner.invoke(app, ["bridge", "--help"])
    assert bridge.exit_code == 0, bridge.output
    for command in (
        "sell",
        "take",
        "cancel",
        "lock",
        "claim",
        "refund",
        "eth-lock",
        "eth-claim",
        "eth-refund",
    ):
        assert command in bridge.stdout
