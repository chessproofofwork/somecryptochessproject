"""``sccp bridge``: ETH/ZQWX orders and HTLCs."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from sccp.cli import app
from sccp.cli import bridge as cli_bridge
from sccp.crypto.wallet import read_header

from ._helpers import _eth_key_file, _new, runner


def test_bridge_secret_prints_a_matching_pair() -> None:
    result = runner.invoke(app, ["--json", "bridge", "secret"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert len(payload["preimage"]) == 64
    assert len(payload["hashlock"]) == 64
    assert payload["hashlock"] != payload["preimage"]


def test_bridge_cancel_posts_the_maker_s_own_signature(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel is authorised by the maker's key, not by an operator credential."""
    from sccp.bridge import Cancel, cancel_id, verify_cancel
    from sccp.config import get_network

    created = _new(tmp_path, env, "--network", "devnet")
    assert created.exit_code == 0, created.output
    key = tmp_path / "wallet.key"
    maker = read_header(key).address
    order = "ab" * 32
    posted: list[tuple[str, dict[str, Any]]] = []

    def fake_node(node: str | None, path: str, document: Any = None) -> dict[str, Any]:
        if document is None:
            return {"network": "devnet", "order": {"order_id": order, "maker_sccp": maker}}
        posted.append((path, document))
        return {"network": "devnet", "order_id": order, "removed": True}

    monkeypatch.setattr(cli_bridge, "_node_document", fake_node)
    result = runner.invoke(
        app,
        ["bridge", "cancel", "--key", str(key), "--order-id", order, "--network", "devnet"],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert [path for path, _ in posted] == [f"/v1/orders/{order}/cancels"]
    cancel = Cancel.model_validate(posted[0][1])
    assert cancel.maker_sccp == maker
    assert verify_cancel(cancel, get_network("devnet")) == cancel_id(cancel)
    assert f"withdrew order {order}" in result.stdout


def test_bridge_cancel_refuses_an_order_someone_else_made(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:

    created = _new(tmp_path, env, "--network", "devnet")
    assert created.exit_code == 0, created.output
    key = tmp_path / "wallet.key"
    order = "cd" * 32
    posted: list[dict[str, Any]] = []

    def fake_node(node: str | None, path: str, document: Any = None) -> dict[str, Any]:
        if document is None:
            return {"network": "devnet", "order": {"order_id": order, "maker_sccp": "sccpt1other"}}
        posted.append(document)
        return {"removed": True}

    monkeypatch.setattr(cli_bridge, "_node_document", fake_node)
    result = runner.invoke(
        app,
        ["bridge", "cancel", "--key", str(key), "--order-id", order, "--network", "devnet"],
        env=env,
    )
    assert result.exit_code == 1
    assert "is not the maker of order" in result.stderr
    assert posted == []


def test_bridge_take_refuses_an_eth_lock_past_the_cap(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock the node would refuse is refused before anything is signed or sent."""
    from sccp.bridge.orders import MAX_ETH_TIMELOCK

    created = _new(tmp_path, env, "--network", "devnet")
    assert created.exit_code == 0, created.output
    key = tmp_path / "wallet.key"
    asked: list[str] = []

    def fake_node(node: str | None, path: str, document: Any = None) -> dict[str, Any]:
        asked.append(path)
        return {}

    monkeypatch.setattr(cli_bridge, "_node_document", fake_node)
    result = runner.invoke(
        app,
        [
            "bridge",
            "take",
            "--key",
            str(key),
            "--order-id",
            "ab" * 32,
            "--eth-address",
            f"0x{'12' * 20}",
            "--hashlock",
            "11" * 32,
            "--eth-timelock",
            str(int(time.time()) + MAX_ETH_TIMELOCK + 60),
            "--eth-tx-hash",
            f"0x{'34' * 32}",
            "--network",
            "devnet",
        ],
        env=env,
    )
    assert result.exit_code == 1
    assert "more than" in result.stderr
    assert str(MAX_ETH_TIMELOCK) in result.stderr
    assert asked == []


def test_bridge_take_posts_one_inside_the_cap(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cap check rejects only what the node would: a lock inside it goes out."""

    created = _new(tmp_path, env, "--network", "devnet")
    assert created.exit_code == 0, created.output
    key = tmp_path / "wallet.key"
    order = "ab" * 32
    posted: list[str] = []

    def fake_node(node: str | None, path: str, document: Any = None) -> dict[str, Any]:
        if document is not None:
            posted.append(path)
            return {"network": "devnet", "take_id": "cd" * 32, "accepted": True}
        if path.endswith("/status"):
            return {"network": "devnet", "height": 50}
        return {
            "network": "devnet",
            "order": {"order_id": order, "maker_sccp": "sccpt1other", "min_sccp_timelock": 0},
        }

    monkeypatch.setattr(cli_bridge, "_node_document", fake_node)
    result = runner.invoke(
        app,
        [
            "bridge",
            "take",
            "--key",
            str(key),
            "--order-id",
            order,
            "--eth-address",
            f"0x{'12' * 20}",
            "--hashlock",
            "11" * 32,
            "--eth-timelock",
            str(int(time.time()) + 3_600),
            "--eth-tx-hash",
            f"0x{'34' * 32}",
            "--network",
            "devnet",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert posted == [f"/v1/orders/{order}/takes"]


def test_bridge_eth_lock_signs_locally_when_given_a_key_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The RPC only has to broadcast; it never holds the paying key."""
    from sccp.bridge.evm import eth_address

    key_file = _eth_key_file(tmp_path)
    captured: dict[str, Any] = {}

    def fake_endpoint(*_args: Any, **_kwargs: Any) -> tuple[Any, str, str, int]:
        return None, "http://rpc.test:8545", "0x" + "22" * 20, 3

    def fake_lock(*_args: Any, **kwargs: Any) -> tuple[str, str]:
        captured.update(kwargs)
        return "0x" + "33" * 32, "0x" + "44" * 32

    monkeypatch.setattr(cli_bridge, "_eth_endpoint", fake_endpoint)
    monkeypatch.setattr(cli_bridge, "lock_eth", fake_lock)
    result = runner.invoke(
        app,
        [
            "bridge",
            "eth-lock",
            "--hashlock",
            "ab" * 32,
            "--timelock",
            "1800000000",
            "--beneficiary",
            "0x" + "55" * 20,
            "--value-wei",
            "1000",
            "--eth-key-file",
            str(key_file),
        ],
    )
    assert result.exit_code == 0, result.output
    expected = int("11" * 32, 16)
    assert captured["private_key"] == expected
    assert captured["sender"] == eth_address(expected)
    assert captured["value"] == 1000
    assert captured["confirmations"] == 3
    assert isinstance(captured["now"], int)
    assert f"lock: 0x{'44' * 32}" in result.stdout


def test_bridge_eth_lock_refuses_a_key_that_is_not_the_from_address(tmp_path: Path) -> None:
    """A key file and ``--from`` that disagree would pay from the wrong account."""
    key_file = _eth_key_file(tmp_path)
    result = runner.invoke(
        app,
        [
            "bridge",
            "eth-lock",
            "--hashlock",
            "ab" * 32,
            "--timelock",
            "1800000000",
            "--beneficiary",
            "0x" + "55" * 20,
            "--value-wei",
            "1000",
            "--eth-key-file",
            str(key_file),
            "--from",
            "0x" + "99" * 20,
        ],
    )
    assert result.exit_code == 2
    assert "controls 0x" in result.stderr
    assert "not --from 0x" + "99" * 20 in result.stderr


def test_bridge_eth_lock_needs_a_key_file_or_an_unlocked_account() -> None:
    result = runner.invoke(
        app,
        [
            "bridge",
            "eth-lock",
            "--hashlock",
            "ab" * 32,
            "--timelock",
            "1800000000",
            "--beneficiary",
            "0x" + "55" * 20,
            "--value-wei",
            "1000",
        ],
    )
    assert result.exit_code == 2
    assert "--eth-key-file" in result.stderr


def test_bridge_eth_claim_and_refund_pass_the_local_key_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sccp.bridge.evm import eth_address

    key_file = _eth_key_file(tmp_path)
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_endpoint(*_args: Any, **_kwargs: Any) -> tuple[Any, str, str, int]:
        return None, "http://rpc.test:8545", "0x" + "22" * 20, 2

    def fake_claim(*_args: Any, **kwargs: Any) -> str:
        calls.append(("claim", kwargs))
        return "0x" + "66" * 32

    def fake_refund(*_args: Any, **kwargs: Any) -> str:
        calls.append(("refund", kwargs))
        return "0x" + "77" * 32

    monkeypatch.setattr(cli_bridge, "_eth_endpoint", fake_endpoint)
    monkeypatch.setattr(cli_bridge, "claim_eth", fake_claim)
    monkeypatch.setattr(cli_bridge, "refund_eth", fake_refund)

    claim = runner.invoke(
        app,
        [
            "bridge",
            "eth-claim",
            "--lock-id",
            "0x" + "88" * 32,
            "--preimage",
            "cd" * 32,
            "--eth-key-file",
            str(key_file),
        ],
    )
    assert claim.exit_code == 0, claim.output
    refund = runner.invoke(
        app,
        ["bridge", "eth-refund", "--lock-id", "0x" + "88" * 32, "--eth-key-file", str(key_file)],
    )
    assert refund.exit_code == 0, refund.output

    expected = int("11" * 32, 16)
    assert [name for name, _ in calls] == ["claim", "refund"]
    for _, kwargs in calls:
        assert kwargs["private_key"] == expected
        assert kwargs["sender"] == eth_address(expected)
        assert kwargs["confirmations"] == 2
