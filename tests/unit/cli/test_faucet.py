"""``sccp faucet``: sending testnet coins."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sccp.cli import app
from sccp.config import DEVNET
from sccp.crypto.address import encode_address

from ._helpers import MINER_ADDRESS, account_document, runner


def test_faucet_send_is_limited_to_test_networks(
    data_dir: Path, env: dict[str, str], recorded_node: list[Any]
) -> None:
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "faucet",
            "send",
            "--network",
            "devnet",
            "--to",
            MINER_ADDRESS,
            "--amount",
            "1000",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert "faucet sent 1000.00000000" in result.stdout
    assert recorded_node[0].payload["amount"] == 100_000_000_000

    rejected = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "faucet", "send", "--network", "mainnet", "--to", "x"],
        env=env,
    )
    assert rejected.exit_code == 2
    assert "has no faucet" in rejected.output


def test_faucet_send_reads_the_faucet_account_from_the_node(
    tmp_path: Path,
    env: dict[str, str],
    node_accounts: dict[str, dict[str, object]],
    recorded_node: list[Any],
) -> None:
    from sccp.chain.genesis import faucet_keypair

    sender = encode_address(faucet_keypair(DEVNET.network_id).public_key_bytes, DEVNET)
    node_accounts[sender] = account_document(sender, spendable=500_000_000_000, nonce=5)
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(tmp_path / "no-chain-here"),
            "faucet",
            "send",
            "--network",
            "devnet",
            "--to",
            MINER_ADDRESS,
            "--amount",
            "10",
            "--node",
            "http://node.test:8645",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert "faucet sent 10.00000000" in result.stdout
    assert recorded_node[0].nonce == 5, "the nonce must be the one the node reported"
    assert recorded_node[0].sender == sender


def test_faucet_send_cites_the_node_that_reported_no_coins(
    data_dir: Path,
    env: dict[str, str],
    node_accounts: dict[str, dict[str, object]],
    recorded_node: list[Any],
) -> None:
    from sccp.chain.genesis import faucet_keypair

    sender = encode_address(faucet_keypair(DEVNET.network_id).public_key_bytes, DEVNET)
    node_accounts[sender] = account_document(sender, spendable=0, nonce=0)
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "faucet",
            "send",
            "--network",
            "devnet",
            "--to",
            MINER_ADDRESS,
            "--amount",
            "10",
            "--node",
            "http://node.test:8645",
        ],
        env=env,
    )
    assert result.exit_code == 1
    assert "0.00000000 spendable" in result.output
    assert "this balance came from the node at http://node.test:8645" in result.output
    assert "genesis block" not in result.output, "a node answered, so --data-dir is not at fault"
    assert recorded_node == []
