"""``sccp witness``: the clock witness daemon and its standing on-chain seat."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sccp.cli import app
from sccp.config import DEVNET

from ._helpers import runner


def _chain_with_seat(tmp_path: Path) -> Path:
    """A devnet ``--data-dir`` whose first block registers the faucet as a witness."""
    from sccp.chain.genesis import faucet_keypair
    from sccp.chain.storage import Storage, persist_chain
    from sccp.node.miner import NodeMiner
    from sccp.node.service import NodeService
    from sccp.wallet.service import WalletService

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    keypair = faucet_keypair("devnet")
    service = NodeService.open(DEVNET)
    wallet = WalletService(DEVNET, service.chain.state, chain=service.chain)
    service.submit_transaction(wallet.build_register_witness(keypair))
    assert NodeMiner(service, wallet.address_for(keypair)).mine_once() is not None
    storage = Storage(data_dir / "chain.sqlite")
    try:
        persist_chain(service.chain, storage)
    finally:
        storage.close()
        service.close()
    return data_dir


def test_witness_register_creates_a_standing_seat(
    data_dir: Path, faucet_key: Path, env: dict[str, str], recorded_node: list[Any]
) -> None:
    """A witness-only account registers a standing, bond-free seat.

    ``witness run`` needs a key the chain already trusts: a receipt signed by an
    address in no ``WitnessRecord`` is evidence of nothing. The seat is one
    ``register_witness`` transaction that locks no capital and never expires
    (docs/design/NO_BOND.md §3).
    """
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "witness",
            "register",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert "registered" in result.stdout
    assert [tx.type for tx in recorded_node] == ["register_witness"]
    assert "bond" not in recorded_node[0].payload


def test_witness_register_refreshes_an_existing_seat(
    tmp_path: Path, faucet_key: Path, env: dict[str, str], recorded_node: list[Any]
) -> None:
    """Registering the same key again refreshes the standing record for the fee."""
    data_dir = _chain_with_seat(tmp_path)
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "witness",
            "register",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert "registered" in result.stdout
    assert [tx.type for tx in recorded_node] == ["register_witness"]
    assert "bond" not in recorded_node[0].payload
