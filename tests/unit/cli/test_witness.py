"""``sccp witness``: the clock witness daemon and its on-chain seat."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sccp.cli import app
from sccp.config import DEVNET

from ._helpers import runner


def _chain_with_seat(tmp_path: Path, bond: int) -> Path:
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
    service.submit_transaction(wallet.build_register_witness(keypair, bond=bond))
    assert NodeMiner(service, wallet.address_for(keypair)).mine_once() is not None
    storage = Storage(data_dir / "chain.sqlite")
    try:
        persist_chain(service.chain, storage)
    finally:
        storage.close()
        service.close()
    return data_dir


def test_witness_register_creates_a_seat_the_chain_does_not_have(
    data_dir: Path, faucet_key: Path, env: dict[str, str], recorded_node: list[Any]
) -> None:
    """A witness-only account has no miner lease, so this is its only way in.

    ``witness run`` needs a key the chain already trusts: a receipt signed by an
    address in no ``WitnessRecord`` is evidence of nothing. The seat is one
    ``register_witness`` transaction locking the network's ``clock_witness_bond``.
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
    assert recorded_node[0].payload["bond"] == DEVNET.clock_witness_bond


def test_witness_register_renews_a_seat_the_chain_already_holds(
    tmp_path: Path, faucet_key: Path, env: dict[str, str], recorded_node: list[Any]
) -> None:
    """Re-registering is a renewal, so the command has to read the seat first.

    The chain carries the bond a seat already holds, so the default ``--bond``
    for an existing seat is that bond -- not the network minimum. A command that
    always sent the minimum would be refused for shrinking a topped-up seat, and
    the fleet would keep a seat it could not renew.
    """
    topped_up = DEVNET.clock_witness_bond * 2
    data_dir = _chain_with_seat(tmp_path, topped_up)
    result = runner.invoke(
        app,
        [
            "--json",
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
    payload = json.loads(result.stdout)
    assert payload["renewal"] is True
    assert payload["carried_bond"] == topped_up
    assert payload["bond"] == topped_up
    assert payload["registration_epochs"] == DEVNET.registration_epochs
    assert [tx.type for tx in recorded_node] == ["register_witness"]
    assert recorded_node[0].payload["bond"] == topped_up
