"""``sccp chain``: reading the chain stored in ``--data-dir``."""

from __future__ import annotations

import json
from pathlib import Path

from sccp.cli import app
from sccp.config import DEVNET

from ._helpers import runner


def test_chain_commands_read_the_local_database(
    data_dir: Path, faucet_key: Path, env: dict[str, str]
) -> None:
    info = runner.invoke(
        app, ["--json", "--data-dir", str(data_dir), "chain", "info", "--network", "devnet"]
    )
    assert info.exit_code == 0, info.output
    payload = json.loads(info.stdout)
    assert payload["network"] == "devnet"
    assert payload["height"] == 0
    assert payload["difficulty"]["wins_required"] == DEVNET.wins_required

    blocks = runner.invoke(
        app, ["--json", "--data-dir", str(data_dir), "chain", "blocks", "--network", "devnet"]
    )
    assert blocks.exit_code == 0, blocks.output
    assert json.loads(blocks.stdout)[0]["height"] == 0

    address = runner.invoke(app, ["wallet", "address", "--key", str(faucet_key)])
    account = runner.invoke(
        app,
        [
            "--json",
            "--data-dir",
            str(data_dir),
            "chain",
            "account",
            address.stdout.strip(),
            "--network",
            "devnet",
        ],
    )
    assert account.exit_code == 0, account.output
    assert json.loads(account.stdout)["total"] > 0

    verify = runner.invoke(
        app, ["--data-dir", str(data_dir), "chain", "verify", "--network", "devnet"]
    )
    assert verify.exit_code == 0, verify.output
    assert "ok: 1 blocks replay to height 0" in verify.stdout


def test_chain_commands_need_a_database(tmp_path: Path) -> None:
    result = runner.invoke(app, ["--data-dir", str(tmp_path / "empty"), "chain", "info"])
    assert result.exit_code == 1
    output = " ".join(result.output.split())
    assert "no chain database" in output
    assert f"run `sccp --data-dir {tmp_path / 'empty'} node run --network testnet` first" in output
