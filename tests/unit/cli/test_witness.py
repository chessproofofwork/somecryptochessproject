"""``sccp witness``: the clock witness daemon and its on-chain seat."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sccp.cli import app
from sccp.cli import witness as cli_witness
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


def test_witness_unregister_starts_the_unbonding_a_witness_could_not_start(
    tmp_path: Path, faucet_key: Path, env: dict[str, str], recorded_node: list[Any]
) -> None:
    """The only exit a witness-only account has, and it names when it ends.

    ``unregister`` needs a miner lease, so a witness seat's bond used to be
    locked forever the moment it was registered. The command signs one
    ``unregister_witness`` and prints the height the bond frees at, because the
    second half -- ``sccp witness withdraw`` -- needs a number, not a guess.
    """
    data_dir = _chain_with_seat(tmp_path, DEVNET.clock_witness_bond)
    result = runner.invoke(
        app,
        [
            "--json",
            "--data-dir",
            str(data_dir),
            "witness",
            "unregister",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["bond"] == DEVNET.clock_witness_bond
    assert payload["unbond_delay"] == DEVNET.unbond_delay
    assert payload["withdraw_after_height"] >= DEVNET.unbond_delay
    assert [tx.type for tx in recorded_node] == ["unregister_witness"]


def test_witness_withdraw_pays_the_bond_back_to_the_seat(
    data_dir: Path,
    faucet_key: Path,
    env: dict[str, str],
    recorded_node: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second half of the release: one ``withdraw_bond`` once the delay ends.

    The chain here is a real one -- the seat is registered and then unregistered
    by the same transactions an operator would send -- and only the tip is moved
    forward to the unlock height, because mining the fifty devnet blocks in
    between (each hybrid-signed) would be a test of the miner. The delay itself
    is covered on chain, in
    ``test_unregister_witness_releases_a_witness_only_bond``.
    """
    from contextlib import contextmanager

    from sccp.chain.genesis import faucet_keypair
    from sccp.crypto.address import encode_address
    from sccp.crypto.pq import hybrid_keypair_from_seed
    from sccp.node.miner import NodeMiner
    from sccp.node.service import NodeService
    from sccp.wallet.service import WalletService

    service = NodeService.open(DEVNET)
    try:
        keypair = faucet_keypair("devnet")
        address = encode_address(keypair.public_key_bytes, DEVNET)
        # Coinbase elsewhere: a body transaction from the coinbase address is
        # refused as an imitation of it.
        sink = encode_address(hybrid_keypair_from_seed(bytes([7]) * 32).public_key_bytes, DEVNET)
        miner = NodeMiner(service, sink)
        wallet = WalletService(DEVNET, service.chain.state, chain=service.chain)
        # A dedicated witness bond is optional on a bond-free network, but an
        # operator may still lock one explicitly; this test drives the release of
        # such a bond through the real chain.
        seat_bond = 5 * 100_000_000
        service.submit_transaction(wallet.build_register_witness(keypair, bond=seat_bond))
        assert miner.mine_once() is not None
        wallet = WalletService(DEVNET, service.chain.state, chain=service.chain)
        service.submit_transaction(wallet.build_unregister_witness(keypair))
        assert miner.mine_once() is not None
        account = service.chain.state.account(address)
        assert account.bonded == seat_bond
        assert account.unbonding_height is not None
        service.chain.state.height = account.unbonding_height - 1

        @contextmanager
        def local_node(_ctx: Any, _network: str | None) -> Any:
            yield service

        monkeypatch.setattr(cli_witness, "_local_node", local_node)
        result = runner.invoke(
            app,
            [
                "--json",
                "--data-dir",
                str(data_dir),
                "witness",
                "withdraw",
                "--network",
                "devnet",
                "--key",
                str(faucet_key),
            ],
            env=env,
        )
    finally:
        service.close()
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["bond"] == seat_bond
    assert payload["witness"] == address
    assert [tx.type for tx in recorded_node] == ["withdraw_bond"]


def test_witness_withdraw_refuses_a_seat_that_is_not_unbonding(
    tmp_path: Path, faucet_key: Path, env: dict[str, str], recorded_node: list[Any]
) -> None:
    """A live seat cannot be drained in one transaction."""
    data_dir = _chain_with_seat(tmp_path, DEVNET.clock_witness_bond)
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "witness",
            "withdraw",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
        ],
        env=env,
    )
    assert result.exit_code != 0
    assert "has not started unbonding" in result.output
    assert recorded_node == []
