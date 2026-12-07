"""The keeper that keeps the stack's standing seats registered on chain.

``deploy/keep_testnet_seats.py`` is the difference between a stack whose keyfiles
are all on chain and one with a seat that was never posted (a reset chain, a new
key). Seats are standing and bond-free, so nothing lapses; the keeper only posts a
registration that is missing.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from deploy import keep_testnet_seats as keeper

from sccp.config import DEVNET, TESTNET
from sccp.crypto.wallet import KdfParams, Wallet, create_wallet

PASSPHRASE = "correct horse battery staple"
"""Long enough for the keyfile rules, and the same one for every seat here."""


def _wallet(tmp_path: Path, name: str, seed: bytes, network=TESTNET) -> Wallet:
    """Write a keyfile for ``seed`` and return the opened wallet."""
    return create_wallet(
        tmp_path / f"{name}.key",
        network,
        PASSPHRASE,
        seed=seed,
        kdf=KdfParams(n=1024),
        created_at=1_700_000_000,
    )


def _seat(tmp_path: Path, name: str, seed: bytes) -> tuple[keeper.Seat, Wallet]:
    wallet = _wallet(tmp_path, name, seed)
    kind = keeper.seat_kind(name)
    assert kind is not None
    return keeper.Seat(name=name, kind=kind, keyfile=tmp_path / f"{name}.key"), wallet


def _account(
    wallet: Wallet,
    *,
    nonce: int = 0,
    public_key: str | None = None,
    clock_witness: bool = False,
) -> dict[str, object]:
    """An ``/v1/accounts`` body carrying only the fields the keeper reads."""
    return {
        "network": TESTNET.network_id,
        "address": wallet.address,
        "balance": 10**12,
        "immature": 0,
        "total": 10**12,
        "nonce": nonce,
        "public_key": public_key,
        "clock_witness": clock_witness,
    }


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), base_url="http://node")


def test_the_keeper_registers_only_the_seats_the_stack_names(tmp_path: Path) -> None:
    """A stack's other keyfiles are not seats, so the keeper leaves them alone."""
    for name in ("witness-1", "witness-3", "miner-2"):
        (tmp_path / f"{name}.key").write_text("{}", encoding="utf-8")
    (tmp_path / "witness-1.pub").write_text("ab", encoding="utf-8")
    (tmp_path / "faucet.key").write_text("{}", encoding="utf-8")
    (tmp_path / "role-seat.key").write_text("{}", encoding="utf-8")

    seats = keeper.discover_seats(tmp_path)

    assert [seat.name for seat in seats] == ["miner-2", "witness-1", "witness-3"]
    assert [seat.kind for seat in seats] == [keeper.MINER, keeper.WITNESS, keeper.WITNESS]
    assert keeper.seat_kind("faucet") is None
    assert keeper.seat_kind("witness-2") == keeper.WITNESS


def test_a_miner_is_registered_once_it_has_a_public_key() -> None:
    assert keeper.is_registered(keeper.MINER, {"public_key": "ab"})
    assert not keeper.is_registered(keeper.MINER, {"public_key": None})
    assert not keeper.is_registered(keeper.MINER, {"public_key": ""})


def test_a_witness_is_registered_once_it_holds_a_seat() -> None:
    assert keeper.is_registered(keeper.WITNESS, {"clock_witness": True})
    assert not keeper.is_registered(keeper.WITNESS, {"clock_witness": False})
    assert not keeper.is_registered(keeper.WITNESS, {})


def test_a_witness_registration_carries_only_its_public_key() -> None:
    payload = keeper.registration_payload(keeper.WITNESS, "ab" * 10)
    assert payload == {"public_key": "ab" * 10}


def test_a_miner_registration_declares_the_keeper_engine() -> None:
    payload = keeper.registration_payload(keeper.MINER, "cd" * 10)
    assert payload == {"public_key": "cd" * 10, "engine": keeper.DEFAULT_ENGINE}


def test_the_keeper_registers_a_missing_witness_through_the_node_api(tmp_path: Path) -> None:
    """A witness with no record yet is posted as ``register_witness`` for the fee."""
    seat, wallet = _seat(tmp_path, "witness-1", bytes([1]) * 32)
    submitted: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/v1/accounts/{wallet.address}":
            return httpx.Response(200, json=_account(wallet, nonce=3))
        if path == "/v1/tx":
            submitted.append(json.loads(request.content))
            return httpx.Response(200, json={"network": "testnet", "txid": "ab" * 32})
        raise AssertionError(f"unexpected request {request.url}")

    with _client(handler) as client:
        assert keeper.run(client, (seat,), passphrase=PASSPHRASE, rounds=1, poll_seconds=0) == 1

    assert len(submitted) == 1
    assert submitted[0]["type"] == "register_witness"
    assert submitted[0]["nonce"] == 3
    assert submitted[0]["sender"] == wallet.address
    payload = submitted[0]["payload"]
    assert isinstance(payload, dict)
    assert payload == {"public_key": wallet.signer.public_key_hex}


def test_the_keeper_registers_a_missing_miner_through_the_node_api(tmp_path: Path) -> None:
    """A miner with no registered key is posted as ``register`` with the keeper engine."""
    seat, wallet = _seat(tmp_path, "miner-1", bytes([2]) * 32)
    submitted: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/v1/accounts/{wallet.address}":
            return httpx.Response(200, json=_account(wallet, nonce=0))
        if path == "/v1/tx":
            submitted.append(json.loads(request.content))
            return httpx.Response(200, json={"network": "testnet", "txid": "cd" * 32})
        raise AssertionError(f"unexpected request {request.url}")

    with _client(handler) as client:
        assert keeper.run(client, (seat,), passphrase=PASSPHRASE, rounds=1, poll_seconds=0) == 1

    assert [tx["type"] for tx in submitted] == ["register"]
    payload = submitted[0]["payload"]
    assert isinstance(payload, dict)
    assert payload["engine"] == keeper.DEFAULT_ENGINE
    assert payload["public_key"] == wallet.signer.public_key_hex


def test_the_keeper_leaves_an_already_registered_seat_alone(tmp_path: Path) -> None:
    """A registered miner and a seated witness cost nothing on a healthy round."""
    miner, miner_wallet = _seat(tmp_path, "miner-1", bytes([3]) * 32)
    witness, witness_wallet = _seat(tmp_path, "witness-1", bytes([4]) * 32)
    submitted: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/v1/accounts/{miner_wallet.address}":
            return httpx.Response(200, json=_account(miner_wallet, public_key="ab"))
        if path == f"/v1/accounts/{witness_wallet.address}":
            return httpx.Response(200, json=_account(witness_wallet, clock_witness=True))
        if path == "/v1/tx":
            submitted.append(json.loads(request.content))
            return httpx.Response(200, json={"network": "testnet", "txid": "ef" * 32})
        raise AssertionError(f"unexpected request {request.url}")

    with _client(handler) as client:
        rounds = keeper.run(
            client, (miner, witness), passphrase=PASSPHRASE, rounds=1, poll_seconds=0
        )
    assert rounds == 0
    assert submitted == []


def test_the_keeper_reports_a_refused_seat_and_keeps_the_others(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One seat the node will not take must not stop the rest of the fleet."""
    first, first_wallet = _seat(tmp_path, "witness-1", bytes([5]) * 32)
    second, second_wallet = _seat(tmp_path, "witness-2", bytes([6]) * 32)
    accepted: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/v1/accounts/{first_wallet.address}":
            return httpx.Response(200, json=_account(first_wallet))
        if path == f"/v1/accounts/{second_wallet.address}":
            return httpx.Response(200, json=_account(second_wallet))
        if path == "/v1/tx":
            body = json.loads(request.content)
            if body["sender"] == first_wallet.address:
                return httpx.Response(400, json={"error": "balance 0 cannot cover the fee"})
            accepted.append(body)
            return httpx.Response(200, json={"network": "testnet", "txid": "ef" * 32})
        raise AssertionError(f"unexpected request {request.url}")

    with _client(handler) as client:
        total = keeper.run(client, (first, second), passphrase=PASSPHRASE, rounds=1, poll_seconds=0)
    assert total == 1
    assert [tx["sender"] for tx in accepted] == [second_wallet.address]
    captured = capsys.readouterr()
    assert "the node refused the witness-1 registration" in captured.err
    assert "registered the witness seat witness-2" in captured.out


def test_the_keeper_survives_a_node_that_is_not_ready_yet(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A restarting node answers 503; the keeper waits, it does not exit."""
    seat, wallet = _seat(tmp_path, "witness-1", bytes([7]) * 32)
    attempts = {"account": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/v1/accounts/{wallet.address}":
            attempts["account"] += 1
            if attempts["account"] == 1:
                return httpx.Response(503, text="starting up")
            return httpx.Response(200, json=_account(wallet))
        if path == "/v1/tx":
            return httpx.Response(200, json={"network": "testnet", "txid": "12" * 32})
        raise AssertionError(f"unexpected request {request.url}")

    with _client(handler) as client:
        assert keeper.run(client, (seat,), passphrase=PASSPHRASE, rounds=2, poll_seconds=0) == 1

    assert "HTTP 503" in capsys.readouterr().err


def test_the_keeper_refuses_a_keyfile_from_another_network(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A devnet key cannot sign a testnet registration, and naming the mismatch is the fix."""
    _wallet(tmp_path, "witness-1", bytes([8]) * 32, network=DEVNET)
    seats = keeper.discover_seats(tmp_path)
    assert len(seats) == 1

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never sent
        raise AssertionError(f"unexpected request {request.url}")

    with _client(handler) as client:
        assert keeper.run(client, seats, passphrase=PASSPHRASE, rounds=1, poll_seconds=0) == 0

    assert "belongs to devnet, not testnet" in capsys.readouterr().err
