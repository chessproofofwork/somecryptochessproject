"""Fixtures shared by the CLI tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from sccp.cli import PASSPHRASE_ENV
from sccp.cli import _node_client as cli_node_client
from sccp.cli import _support as cli_support
from sccp.cli import dex as cli_dex
from sccp.config import DEVNET

from ._helpers import _RecordingNode


@pytest.fixture()
def env(passphrase: str) -> dict[str, str]:
    return {PASSPHRASE_ENV: passphrase}


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    """A ``--data-dir`` holding a genesis-only devnet chain."""
    from sccp.chain.storage import Storage, persist_chain
    from sccp.node.service import NodeService

    path = tmp_path / "data"
    path.mkdir()
    service = NodeService.open(DEVNET)
    storage = Storage(path / "chain.sqlite")
    try:
        persist_chain(service.chain, storage)
    finally:
        storage.close()
        service.close()
    return path


@pytest.fixture()
def faucet_key(tmp_path: Path, passphrase: str) -> Path:
    """A keyfile for the devnet faucet, which the genesis funds."""
    from sccp.chain.genesis import faucet_keypair
    from sccp.crypto.wallet import KdfParams, create_wallet

    path = tmp_path / "faucet.key"
    create_wallet(
        path,
        "devnet",
        passphrase,
        seed=faucet_keypair("devnet").seed,
        kdf=KdfParams(n=1024),
        created_at=1_700_000_000,
    )
    return path


@pytest.fixture()
def recorded_node(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Patch the node client the CLI submits through and return its receipts."""

    _RecordingNode.submitted = []
    _RecordingNode.accounts = {}
    # ``NodeClient`` is constructed in two places now: ``_local_node`` for reads and
    # ``_submit_transaction`` for broadcasts, so the stand-in has to replace both.
    monkeypatch.setattr(cli_node_client, "NodeClient", _RecordingNode)
    monkeypatch.setattr(cli_support, "NodeClient", _RecordingNode)
    monkeypatch.setattr(cli_dex, "NodeClient", _RecordingNode)
    return _RecordingNode.submitted


@pytest.fixture()
def node_accounts(recorded_node: list[Any]) -> dict[str, dict[str, object]]:
    """The accounts the stand-in node answers ``/v1/accounts`` with."""
    assert recorded_node == []
    return _RecordingNode.accounts
