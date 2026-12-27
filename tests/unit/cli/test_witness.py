"""``sccp witness``: the clock witness daemon and its standing on-chain seat."""

from __future__ import annotations

from pathlib import Path
from threading import Event
from typing import Any

import pytest

from sccp.cli import app
from sccp.cli.witness import _poll_forever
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


class _StubWitness:
    """A witness service whose poll counts rounds and can fail or stop the loop."""

    def __init__(self, stop: Event, *, rounds: int, fail: int = 0) -> None:
        self.stop = stop
        self.rounds = rounds
        self.fail = fail
        self.polls = 0
        self.variants: dict[str, object] = {}

    def poll(self) -> tuple[str, ...]:
        self.polls += 1
        if self.polls >= self.rounds:
            self.stop.set()
        if self.polls <= self.fail:
            raise RuntimeError("a witness bug")
        return ("m1",)


def test_a_witness_poll_bug_does_not_end_the_witness(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An exception in one round is logged and the next round still runs.

    ``WitnessService.poll`` swallows relay trouble itself, so anything reaching
    the loop is a bug; letting it end the thread leaves the API up and answering
    ``/v1/status`` with nothing ever signed again. The first round also runs
    before the first wait, so a 30 s poll period does not delay the bind.
    """
    stop = Event()
    service = _StubWitness(stop, rounds=3, fail=1)

    _poll_forever(service, stop, 30.0)  # type: ignore[arg-type]

    assert service.polls == 3
    captured = capsys.readouterr()
    assert "witness poll failed: a witness bug" in captured.err
    assert [line for line in captured.err.splitlines() if "signed receipts" in line] == [
        "signed receipts for m1",
        "signed receipts for m1",
    ]


def test_a_witness_retries_a_missing_token_registry_until_it_reads_one() -> None:
    """A node that is replaying its chain is retried, not fatal.

    The registry is what teaches the witness a custom token's time control. The
    read used to run before the API bound its port, so a node that could not
    answer ended the process and the container restarted in a loop -- reported
    by its healthcheck as nothing but `connection refused`.
    """
    stop = Event()
    service = _StubWitness(stop, rounds=4)
    calls: list[int] = []

    def learn() -> bool:
        calls.append(len(calls))
        service.variants = {"token-0960": object()}
        return len(calls) > 2

    _poll_forever(service, stop, 0.0, learn=learn, learn_seconds=0.0)  # type: ignore[arg-type]

    assert service.polls == 4
    assert len(calls) == 3, "the registry is read until it lands, and then not again"


def test_a_witness_does_not_re_read_the_registry_on_every_poll() -> None:
    """A node that is down for minutes is asked every 30 s, not every 2."""
    stop = Event()
    service = _StubWitness(stop, rounds=3)
    calls: list[int] = []

    def learn() -> bool:
        calls.append(len(calls))
        return False

    _poll_forever(service, stop, 0.0, learn=learn, learn_seconds=3600.0)  # type: ignore[arg-type]

    assert service.polls == 3
    assert len(calls) == 1
