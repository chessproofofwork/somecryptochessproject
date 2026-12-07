"""The keeper that renews the stack's leased seats before they lapse.

``deploy/keep_testnet_seats.py`` is the difference between a fleet that lapses on
a schedule and one that keeps playing: every seat on this chain is a lease of
``registration_epochs``, and nothing extends one by itself.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
from deploy import keep_testnet_seats as keeper

from sccp.chain.genesis import faucet_keypair
from sccp.chain.state import epoch_of
from sccp.config import TESTNET
from sccp.crypto.address import encode_address
from sccp.crypto.pq import hybrid_keypair_from_seed
from sccp.crypto.wallet import KdfParams, Wallet, create_wallet, load_wallet
from sccp.node.miner import NodeMiner
from sccp.node.service import NodeService
from sccp.protocol.models import TxType

PASSPHRASE = "correct horse battery staple"
"""Long enough for the keyfile rules, and the same one for every seat here."""

SINK_SEED = bytes([7]) * 32
"""Seed of the address these tests pay their coinbases to, away from the seats."""


@pytest.fixture
def node() -> Iterator[NodeService]:
    """A fresh in-process testnet node at height 0, funded faucet included."""
    service = NodeService.open(TESTNET)
    try:
        yield service
    finally:
        service.close()


def _wallet(tmp_path: Path, name: str, seed: bytes) -> Wallet:
    """Write a testnet keyfile for ``seed`` and return the opened wallet."""
    return create_wallet(
        tmp_path / f"{name}.key",
        TESTNET,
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


def _mine(node: NodeService) -> None:
    """Mine one block whose coinbase is neither the faucet nor a seat."""
    address = encode_address(hybrid_keypair_from_seed(SINK_SEED).public_key_bytes, TESTNET)
    assert NodeMiner(node, address).mine_once() is not None


def test_the_keeper_renews_only_the_seats_the_stack_names(tmp_path: Path) -> None:
    """A stack's other keyfiles are not seats, and a seat is a lease to renew.

    The role miners the traffic container creates sign for themselves and the
    faucet's key is not a seat at all: renewing either would be the keeper
    reaching past the fixed roster it was pointed at.
    """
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


def test_a_lease_is_due_inside_the_lead_and_not_before() -> None:
    """The keeper renews on a margin, and a lapsed or absent lease is due now."""
    assert not keeper.renewal_due(20, 0, keeper.LEAD_EPOCHS)
    assert not keeper.renewal_due(20, 14, keeper.LEAD_EPOCHS)
    assert keeper.renewal_due(20, 15, keeper.LEAD_EPOCHS)
    assert keeper.renewal_due(20, 20, keeper.LEAD_EPOCHS)
    # Past its end, and never held at all: both need a renewal.
    assert keeper.renewal_due(20, 25, keeper.LEAD_EPOCHS)
    assert keeper.renewal_due(None, 0, keeper.LEAD_EPOCHS)


def test_the_two_kinds_of_seat_read_their_lease_from_different_fields() -> None:
    """A miner lease is on the account and a witness seat is a record of its own.

    Reading ``registered_until_epoch`` for a witness would always say "no lease"
    and renew the seat every round until the account ran out of fees.
    """
    account = {"registered_until_epoch": 12, "witness_until_epoch": 30}
    assert keeper.seat_lease(keeper.MINER, account) == 12
    assert keeper.seat_lease(keeper.WITNESS, account) == 30
    assert keeper.seat_lease(keeper.WITNESS, {"registered_until_epoch": 12}) is None
    with pytest.raises(keeper.KeeperError):
        keeper.seat_lease(keeper.MINER, {"registered_until_epoch": "twelve"})


def test_a_witness_renewal_carries_the_bond_the_seat_already_holds(
    tmp_path: Path, node: NodeService
) -> None:
    """Re-registering costs the fee and nothing else, which is why it is cheap.

    The bond the seat holds is what the renewal asks for: sending the network
    minimum instead would be a shrinking renewal the chain refuses, and locking
    the bond a second time would stake one seat twice.
    """
    seat, wallet = _seat(tmp_path, "witness-1", faucet_keypair("testnet").seed)
    topped_up = TESTNET.clock_witness_bond * 2
    keypair = load_wallet(seat.keyfile, PASSPHRASE).signer
    registration = keeper.renewal_transaction(
        seat, wallet, TESTNET, nonce=0, payload={"bond": topped_up}
    )
    assert node.submit_transaction(registration).accepted
    _mine(node)

    account = node.account(wallet.address).model_dump()
    assert keeper.seat_lease(keeper.WITNESS, account) == TESTNET.registration_epochs
    assert keeper.renewal_payload(seat, account, TESTNET) == {"bond": topped_up}
    assert account["bonded"] == topped_up
    epoch = epoch_of(node.chain.height, TESTNET)
    assert not keeper.renewal_due(keeper.seat_lease(keeper.WITNESS, account), epoch, 5)

    renewal = keeper.renewal_transaction(
        seat,
        wallet,
        TESTNET,
        nonce=account["nonce"],
        payload=keeper.renewal_payload(seat, account, TESTNET),
    )
    assert renewal.type is TxType.REGISTER_WITNESS
    assert renewal.payload["public_key"] == keypair.public_key_hex
    assert node.submit_transaction(renewal).accepted
    _mine(node)

    renewed = node.account(wallet.address).model_dump()
    assert renewed["bonded"] == topped_up  # carried, not staked twice
    # Both blocks are in epoch 0, so the lease this renewal grants is the same
    # twenty epochs the first one did -- what the keeper guarantees is that it is
    # re-armed from now, not that the number grew.
    assert renewed["witness_until_epoch"] == (
        epoch_of(node.chain.height, TESTNET) + TESTNET.registration_epochs
    )


def _account(
    wallet: Wallet,
    *,
    nonce: int = 0,
    miner_lease: int | None = None,
    miner_bond: int | None = None,
    witness_until: int | None = None,
    witness_bond: int | None = None,
) -> dict[str, object]:
    """One ``GET /v1/accounts`` answer, with the seat fields the keeper reads."""
    bonded = witness_bond if witness_bond is not None else miner_bond
    return {
        "network": TESTNET.network_id,
        "address": wallet.address,
        "balance": TESTNET.clock_witness_bond * 10,
        "immature": 0,
        "bonded": bonded if bonded is not None else 0,
        "total": TESTNET.clock_witness_bond * 10,
        "nonce": nonce,
        "registered_until_epoch": miner_lease,
        "witness_bond": witness_bond,
        "witness_until_epoch": witness_until,
        "unbonding_height": None,
    }


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), base_url="http://node")


def test_the_keeper_renews_a_due_seat_through_the_node_api(tmp_path: Path) -> None:
    """The round is one status read, one account read per seat, one renewal.

    A miner seat whose lease still has epochs on it is left alone: renewing every
    seat every round would spend the fleet's balance on fees it does not owe.
    """
    due, due_wallet = _seat(tmp_path, "witness-1", bytes([1]) * 32)
    idle, idle_wallet = _seat(tmp_path, "miner-1", bytes([2]) * 32)
    submitted: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/status":
            return httpx.Response(200, json={"height": 100, "mempool": {"transactions": 0}})
        if path == f"/v1/accounts/{due_wallet.address}":
            return httpx.Response(
                200,
                json=_account(
                    due_wallet,
                    nonce=3,
                    witness_until=22,
                    witness_bond=TESTNET.clock_witness_bond,
                ),
            )
        if path == f"/v1/accounts/{idle_wallet.address}":
            return httpx.Response(
                200, json=_account(idle_wallet, miner_lease=200, miner_bond=TESTNET.min_bond)
            )
        if path == "/v1/tx":
            submitted.append(json.loads(request.content))
            return httpx.Response(200, json={"network": "testnet", "txid": "ab" * 32})
        raise AssertionError(f"unexpected request {request.url}")

    with _client(handler) as client:
        assert keeper.run(client, (due, idle), passphrase=PASSPHRASE, rounds=1, poll_seconds=0) == 1

    assert len(submitted) == 1
    assert submitted[0]["type"] == "register_witness"
    assert submitted[0]["nonce"] == 3
    assert submitted[0]["sender"] == due_wallet.address
    payload = submitted[0]["payload"]
    assert isinstance(payload, dict)
    assert payload["bond"] == TESTNET.clock_witness_bond
    assert payload["public_key"] == due_wallet.signer.public_key_hex


def test_the_keeper_asks_a_miner_seat_for_an_extension_not_a_registration(
    tmp_path: Path,
) -> None:
    """A miner lease moves with ``update_registration``, which costs no bond."""
    seat, wallet = _seat(tmp_path, "miner-1", bytes([3]) * 32)
    submitted: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/status":
            return httpx.Response(200, json={"height": 95, "mempool": {"transactions": 0}})
        if path == f"/v1/accounts/{wallet.address}":
            return httpx.Response(
                200, json=_account(wallet, miner_lease=21, miner_bond=TESTNET.min_bond)
            )
        if path == "/v1/tx":
            submitted.append(json.loads(request.content))
            return httpx.Response(200, json={"network": "testnet", "txid": "cd" * 32})
        raise AssertionError(f"unexpected request {request.url}")

    with _client(handler) as client:
        assert keeper.run(client, (seat,), passphrase=PASSPHRASE, rounds=1, poll_seconds=0) == 1

    assert [tx["type"] for tx in submitted] == ["update_registration"]
    payload = submitted[0]["payload"]
    assert isinstance(payload, dict)
    assert payload["extend_epochs"] == TESTNET.registration_epochs
    # The bond is healthy, so the extension is the whole transaction.
    assert "bond" not in payload


def test_the_keeper_tops_up_a_miner_bond_that_fell_below_the_floor(
    tmp_path: Path,
) -> None:
    """A registered seat under ``min_bond`` cannot be matched, so it is topped up.

    ``update_registration`` moves the lease but leaves the bond, so a slash (or a
    renewal capped at a partial top-up) can leave a seat registered and
    under-bonded: the chain refuses its availability, so it never reaches a
    roster and the epoch is left unmatched. The keeper restores the bond even
    while the lease still has epochs on it -- and sends only the top-up, not an
    extension it does not owe.
    """
    seat, wallet = _seat(tmp_path, "miner-1", bytes([8]) * 32)
    held = TESTNET.min_bond - 300_000
    submitted: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/status":
            return httpx.Response(200, json={"height": 100, "mempool": {"transactions": 0}})
        if path == f"/v1/accounts/{wallet.address}":
            return httpx.Response(200, json=_account(wallet, miner_lease=200, miner_bond=held))
        if path == "/v1/tx":
            submitted.append(json.loads(request.content))
            return httpx.Response(200, json={"network": "testnet", "txid": "aa" * 32})
        raise AssertionError(f"unexpected request {request.url}")

    with _client(handler) as client:
        assert keeper.run(client, (seat,), passphrase=PASSPHRASE, rounds=1, poll_seconds=0) == 1

    assert [tx["type"] for tx in submitted] == ["update_registration"]
    payload = submitted[0]["payload"]
    assert isinstance(payload, dict)
    assert payload["bond"] == TESTNET.min_bond - held
    # The lease still runs, so the top-up must not also re-arm it.
    assert "extend_epochs" not in payload


def test_the_keeper_reports_a_refused_seat_and_keeps_the_others(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One seat the node will not take must not stop the rest of the fleet.

    A lapsed fleet is exactly the state this runs in, and a witness that cannot
    pay its fee must not take the miners' renewals down with it.
    """
    first, first_wallet = _seat(tmp_path, "witness-1", bytes([4]) * 32)
    second, second_wallet = _seat(tmp_path, "witness-2", bytes([5]) * 32)
    accepted: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/status":
            return httpx.Response(200, json={"height": 100, "mempool": {"transactions": 0}})
        if path == f"/v1/accounts/{first_wallet.address}":
            return httpx.Response(200, json=_account(first_wallet, witness_until=21))
        if path == f"/v1/accounts/{second_wallet.address}":
            return httpx.Response(200, json=_account(second_wallet, witness_until=21))
        if path == "/v1/tx":
            body = json.loads(request.content)
            if body["sender"] == first_wallet.address:
                return httpx.Response(400, json={"error": "balance 0 cannot cover the fee"})
            accepted.append(body)
            return httpx.Response(200, json={"network": "testnet", "txid": "ef" * 32})
        raise AssertionError(f"unexpected request {request.url}")

    with _client(handler) as client:
        assert (
            keeper.run(client, (first, second), passphrase=PASSPHRASE, rounds=1, poll_seconds=0)
            == 1
        )

    assert [tx["sender"] for tx in accepted] == [second_wallet.address]
    captured = capsys.readouterr()
    assert "the node refused the witness-1 renewal" in captured.err
    assert "renewed the witness seat witness-2" in captured.out


def test_the_keeper_survives_a_node_that_is_not_ready_yet(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A restarting node answers 503; the keeper waits, it does not exit."""
    seat, wallet = _seat(tmp_path, "witness-1", bytes([6]) * 32)
    attempts = {"status": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/status":
            attempts["status"] += 1
            if attempts["status"] == 1:
                return httpx.Response(503, text="starting up")
            return httpx.Response(200, json={"height": 100, "mempool": {"transactions": 0}})
        if path == f"/v1/accounts/{wallet.address}":
            return httpx.Response(200, json=_account(wallet, witness_until=21))
        return httpx.Response(200, json={"network": "testnet", "txid": "12" * 32})

    with _client(handler) as client:
        assert keeper.run(client, (seat,), passphrase=PASSPHRASE, rounds=2, poll_seconds=0) == 1

    assert "HTTP 503" in capsys.readouterr().err


def test_the_keeper_leaves_a_seat_that_is_unbonding_alone(tmp_path: Path) -> None:
    """``sccp witness unregister`` is a decision, and the keeper is not its reviewer.

    A seat that has started ``unbond_delay`` is on its way out; renewing it would
    quietly re-seat a witness the operator retired, and the next withdrawal would
    take the bond back out from under the renewal.
    """
    seat, wallet = _seat(tmp_path, "witness-1", bytes([9]) * 32)
    submitted: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/status":
            return httpx.Response(200, json={"height": 100, "mempool": {"transactions": 0}})
        if path == f"/v1/accounts/{wallet.address}":
            return httpx.Response(
                200,
                json={
                    **_account(wallet, witness_until=20, witness_bond=TESTNET.clock_witness_bond),
                    "unbonding_height": 190,
                },
            )
        if path == "/v1/tx":
            submitted.append(json.loads(request.content))
            return httpx.Response(200, json={"network": "testnet", "txid": "34" * 32})
        raise AssertionError(f"unexpected request {request.url}")

    with _client(handler) as client:
        assert keeper.run(client, (seat,), passphrase=PASSPHRASE, rounds=1, poll_seconds=0) == 0

    assert submitted == []


def test_the_keeper_refuses_a_keyfile_from_another_network(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A devnet key cannot sign a testnet renewal, and naming the mismatch is the fix."""
    from sccp.config import DEVNET

    path = tmp_path / "witness-1.key"
    create_wallet(
        path,
        DEVNET,
        PASSPHRASE,
        seed=bytes([8]) * 32,
        kdf=KdfParams(n=1024),
        created_at=1_700_000_000,
    )
    seat = keeper.Seat(name="witness-1", kind=keeper.WITNESS, keyfile=path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/status":
            return httpx.Response(200, json={"height": 100, "mempool": {"transactions": 0}})
        raise AssertionError(f"unexpected request {request.url}")

    with _client(handler) as client:
        assert keeper.run(client, (seat,), passphrase=PASSPHRASE, rounds=1, poll_seconds=0) == 0

    assert "belongs to devnet, not testnet" in capsys.readouterr().err
