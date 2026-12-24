"""Timed relay sessions (PROTOCOL.md section 8.4): clocks, receipts and flags.

These tests drive the relay over its HTTP surface with an injected millisecond
clock, so every second of a game is under the test's control. They check the
three things the earlier relay could not do: a move that the seat signed, a clock
that actually runs, and a flag that ends the game without the losing seat's
cooperation — plus the receipt bundle a timeout claim needs.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sccp.chain.state import State, WitnessRecord
from sccp.chain.tx import apply_transaction, txid, validate_transaction
from sccp.chess.engines import ScriptedEngine
from sccp.config import C960, C960_VARIANT, DEVNET, NetworkParams
from sccp.crypto.address import encode_address
from sccp.crypto.pq import (
    generate_hybrid_keypair,
    hybrid_keypair_from_seed,
    hybrid_sign_domain,
)
from sccp.errors import RelayError
from sccp.miner.engine_miner import EngineMiner, MinerConfig, RelayClient
from sccp.miner.matchmaker import MATCH_SEATS, Matchmaker, SessionStatus, create_app
from sccp.protocol.clocks import (
    FIXED_TIME_CONTROL,
    sign_move,
    time_control_for,
    verify_timeout_claim,
)
from sccp.protocol.models import (
    Beacon,
    MatchCertificate,
    MoveMessage,
    SignedMove,
    TimeoutClaim,
    Transaction,
    TxType,
)
from sccp.protocol.pairing import RosterEntry
from sccp.protocol.transcript import certificate_payload
from sccp.serialization import Domain
from sccp.transport import client_for

RELAY_SECONDS = 1_700_000_000
CONTINUATION = (("white", "Qh5"), ("black", "Nf6"), ("white", "Qxf7#"))

FLAG_CHAIN: NetworkParams = NetworkParams.model_validate(
    {
        **DEVNET.model_dump(),
        # The relay in this module runs the one-ply protocol fixture, so the
        # chain rules the flag is settled under have the same floor: a five-ply
        # forfeit is a proof here and only here -- devnet's own twenty plies and
        # testnet's forty would refuse it, and the miner would queue nothing.
        "min_plies": 1,
        "variants": [{**variant, "min_plies": 1} for variant in DEVNET.model_dump()["variants"]],
    }
)


@dataclass
class FakeTime:
    """One adjustable clock driving both the relay's clocks and its timestamps."""

    seconds: int = RELAY_SECONDS
    ms: int = 5_000_000

    def now_seconds(self) -> int:
        return self.seconds

    def now_ms(self) -> int:
        return self.ms

    def advance(self, ms: int) -> None:
        self.ms += ms

    def advance_seconds(self, seconds: int) -> None:
        self.seconds += seconds


def _engines(signed_match: Any) -> dict[str, str]:
    return {
        account.address: f"mock-v1:{index:016d}"
        for index, account in enumerate(signed_match.accounts.values(), start=1)
    }


def _relay(
    signed_match: Any,
    *,
    time: FakeTime | None = None,
    witness: Any = None,
    store: Path | None = None,
    timeout: int = 300,
) -> Matchmaker:
    clock = time or FakeTime()
    relay = Matchmaker(
        signed_match.params,
        beacon=signed_match.beacon,
        roster=signed_match.roster,
        public_keys=signed_match.public_keys,
        engines=_engines(signed_match),
        book=signed_match.book,
        store=store,
        clock=clock.now_seconds,
        clock_ms=clock.now_ms,
        timeout_seconds=timeout,
        witness_keypair=witness,
    )
    # A relay that follows a node is told the epoch's clock-witness count on its
    # first poll; without one the pairing gate is closed by design (audit S-02).
    relay.set_witness_coverage(signed_match.params.clock_witness_quorum + MATCH_SEATS)
    return relay


def _account(signed_match: Any, address: str) -> Any:
    return next(account for account in signed_match.accounts.values() if account.address == address)


def _join(client: TestClient, signed_match: Any, view: dict[str, Any], seat: str) -> dict[str, Any]:
    address = view["certificate"][seat]
    account = _account(signed_match, address)
    certificate = signed_match.certificate.__class__.model_validate(view["certificate"])
    signature = hybrid_sign_domain(
        account.keypair, Domain.CERTIFICATE, certificate_payload(certificate)
    ).hex()
    response = client.post(
        f"/v1/matches/{view['matchup']['match_id']}/join",
        json={
            "seat": address,
            "public_key": account.keypair.public_key_hex,
            "signature": signature,
        },
    )
    assert response.status_code == 200, response.text
    document: dict[str, Any] = response.json()
    return document


def _signed(signed_match: Any, view: dict[str, Any], seat: str, ply: int, san: str) -> Any:
    address = view["certificate"][seat]
    account = _account(signed_match, address)
    message = MoveMessage(
        network=view["certificate"]["network"],
        match_id=view["matchup"]["match_id"],
        seat=address,
        ply=ply,
        san=san,
        clock_ms=0,
        signature="0" * 128,
    )
    return sign_move(message, account.keypair)


def _move_body(
    signed_match: Any, view: dict[str, Any], seat: str, ply: int, san: str
) -> dict[str, Any]:
    signed = _signed(signed_match, view, seat, ply, san)
    return {
        "seat": signed.seat,
        "san": signed.san,
        "network": signed.network,
        "ply": signed.ply,
        "clock_ms": 1_000,
        "signature": signed.signature,
    }


def _start(signed_match: Any, **kwargs: Any) -> tuple[Matchmaker, TestClient, dict[str, Any]]:
    """Open round 0, join both seats and return the active session."""
    state = _relay(signed_match, **kwargs)
    client = TestClient(create_app(state))
    created = client.get("/v1/matches").json()
    assert created == []
    client.post("/v1/rounds", json={"round": 0})
    view = client.get("/v1/matches").json()[0]
    for seat in ("white", "black"):
        view = _join(client, signed_match, view, seat)
    assert view["status"] == "active"
    return state, client, view


def test_activation_starts_both_clocks_at_the_fixed_control(signed_match: Any) -> None:
    state, _client, view = _start(signed_match)
    opening_plies = len(view["certificate"]["opening"]["moves"])
    assert view["time_control"] == {
        "initial_ms": FIXED_TIME_CONTROL.initial_ms,
        "increment_ms": FIXED_TIME_CONTROL.increment_ms,
        "delay_ms": FIXED_TIME_CONTROL.delay_ms,
        "first_period_moves": None,
        "periods": [],
    }
    assert view["white_ms"] == FIXED_TIME_CONTROL.initial_ms
    assert view["black_ms"] == FIXED_TIME_CONTROL.initial_ms
    assert view["turn"] == "white"
    assert view["last_ply"] == opening_plies
    assert view["receipts"] == 0
    assert view["flagged"] is None
    session = state._sessions[view["matchup"]["match_id"]]
    assert session.status is SessionStatus.ACTIVE
    assert session.clock is not None and session.clock.started


def test_a_signed_move_is_charged_and_receipted(signed_match: Any) -> None:
    time = FakeTime()
    state, client, view = _start(signed_match, time=time, witness=generate_hybrid_keypair())
    witness = state.witness
    assert witness is not None
    match_id = view["matchup"]["match_id"]
    ply = len(view["san_moves"])

    time.advance(5_000)
    response = client.post(
        f"/v1/matches/{match_id}/move",
        json=_move_body(signed_match, view, "white", ply, CONTINUATION[0][1]),
    )
    assert response.status_code == 200, response.text
    moved = response.json()

    deduction = 5_000 - DEVNET.lag_grace_ms
    assert moved["white_ms"] == FIXED_TIME_CONTROL.initial_ms - deduction
    assert moved["black_ms"] == FIXED_TIME_CONTROL.initial_ms
    assert moved["receipts"] == 1
    assert moved["turn"] == "black"

    bundle = client.get(f"/v1/matches/{match_id}/receipts").json()
    assert bundle["started"] is True
    assert bundle["last_ply"] == ply + 1
    receipt = bundle["receipts"][0]
    assert receipt["ply"] == ply
    assert receipt["san"] == CONTINUATION[0][1]
    assert receipt["seat"] == view["certificate"]["white"]
    assert receipt["white_ms"] == moved["white_ms"]
    assert [item["witness"] for item in receipt["witnesses"]] == [witness]
    assert bundle["flag"] is None


def test_the_clock_only_runs_for_the_side_to_move(signed_match: Any) -> None:
    time = FakeTime()
    _state, client, view = _start(signed_match, time=time, witness=generate_hybrid_keypair())
    match_id = view["matchup"]["match_id"]
    ply = len(view["san_moves"])

    # White thinks for four seconds, black for one: only the mover is charged.
    time.advance(4_000)
    client.post(
        f"/v1/matches/{match_id}/move",
        json=_move_body(signed_match, view, "white", ply, CONTINUATION[0][1]),
    )
    time.advance(1_000)
    response = client.post(
        f"/v1/matches/{match_id}/move",
        json=_move_body(signed_match, view, "black", ply + 1, CONTINUATION[1][1]),
    )
    assert response.status_code == 200, response.text
    moved = response.json()
    grace = DEVNET.lag_grace_ms
    assert moved["white_ms"] == FIXED_TIME_CONTROL.initial_ms - (4_000 - grace)
    assert moved["black_ms"] == FIXED_TIME_CONTROL.initial_ms - (1_000 - grace)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"ply": 0}, "next move is ply"),
        ({"network": "mainnet"}, "this relay is on"),
        ({"signature": "0" * 128}, "invalid"),
        ({"san": "Qh5+"}, "canonical SAN"),
    ],
)
def test_a_forged_or_inconsistent_move_body_is_refused(
    signed_match: Any, overrides: dict[str, Any], message: str
) -> None:
    time = FakeTime()
    _state, client, view = _start(signed_match, time=time, witness=generate_hybrid_keypair())
    match_id = view["matchup"]["match_id"]
    ply = len(view["san_moves"])
    body = _move_body(signed_match, view, "white", ply, CONTINUATION[0][1])
    body.update(overrides)
    time.advance(1_000)
    response = client.post(f"/v1/matches/{match_id}/move", json=body)
    assert response.status_code == 400, response.text
    assert message in response.json()["detail"]
    # Nothing was applied: no move, no receipt, no charge.
    current = client.get(f"/v1/matches/{match_id}").json()
    assert current["receipts"] == 0
    assert current["last_ply"] == ply


def test_a_clock_that_reaches_zero_flags_without_the_loser(signed_match: Any) -> None:
    time = FakeTime()
    state, client, view = _start(signed_match, time=time, witness=generate_hybrid_keypair())
    match_id = view["matchup"]["match_id"]
    ply = len(view["san_moves"])
    time.advance(2_000)
    client.post(
        f"/v1/matches/{match_id}/move",
        json=_move_body(signed_match, view, "white", ply, CONTINUATION[0][1]),
    )

    # Black never answers: the relay's own sweep ends the game.
    time.advance(FIXED_TIME_CONTROL.initial_ms + 1_000)
    assert state.sweep() == [match_id]

    finished = client.get(f"/v1/matches/{match_id}").json()
    assert finished["status"] == "finished"
    assert finished["flagged"] == "black"
    assert finished["result"]["termination"] == "time_forfeit"
    assert finished["result"]["result"] == "1-0"
    assert finished["white_ms"] > 0
    assert finished["black_ms"] == 0
    assert "TimeControl" in finished["pgn"]

    bundle = client.get(f"/v1/matches/{match_id}/receipts").json()
    assert bundle["flag"]["seat"] == view["certificate"]["black"]
    assert bundle["flag"]["ply"] == len(finished["san_moves"])
    assert bundle["flag"]["black_ms"] == 0
    # The winner never has to trust the relay's word: the flag is signed.
    assert bundle["flag"]["witnesses"][0]["witness"] == state.witness


def test_a_late_move_is_refused_and_the_session_flags_the_mover(signed_match: Any) -> None:
    time = FakeTime()
    _state, client, view = _start(signed_match, time=time, witness=generate_hybrid_keypair())
    match_id = view["matchup"]["match_id"]
    ply = len(view["san_moves"])
    time.advance(FIXED_TIME_CONTROL.initial_ms + 1_000)
    response = client.post(
        f"/v1/matches/{match_id}/move",
        json=_move_body(signed_match, view, "white", ply, CONTINUATION[0][1]),
    )
    assert response.status_code == 400
    assert "not accepting moves" in response.json()["detail"]
    finished = client.get(f"/v1/matches/{match_id}").json()
    assert finished["status"] == "finished"
    assert finished["flagged"] == "white"
    assert finished["result"]["termination"] == "time_forfeit"
    assert finished["result"]["result"] == "0-1"
    assert finished["san_moves"] == view["san_moves"]


def test_a_flag_below_the_proof_floor_is_abandoned_not_won(signed_match: Any) -> None:
    """The relay will not award a win the chain could never pay out.

    Every decisive proof needs the settled variant's ``min_plies`` half-moves,
    time forfeits included, so a flag that arrives before them ends the game as
    a no-show: the flagged seat is charged with it and there is no result, no
    flag receipt and no timeout claim for anyone to file.
    """
    time = FakeTime()
    document = signed_match.params.model_dump()
    document["min_plies"] = 10
    document["variants"] = [{**variant, "min_plies": 10} for variant in document["variants"]]
    raised = replace(signed_match, params=NetworkParams.model_validate(document))
    state, client, view = _start(raised, time=time, witness=generate_hybrid_keypair())
    match_id = view["matchup"]["match_id"]
    ply = len(view["san_moves"])
    time.advance(2_000)
    client.post(
        f"/v1/matches/{match_id}/move",
        json=_move_body(raised, view, "white", ply, CONTINUATION[0][1]),
    )
    played = client.get(f"/v1/matches/{match_id}").json()
    assert len(played["san_moves"]) == ply + 1 < 10

    # Black never answers: black's clock reaches zero five plies in, short of
    # the ten-ply floor, so the sweep abandons the game instead of flagging it.
    time.advance(FIXED_TIME_CONTROL.initial_ms + 1_000)
    state.sweep()

    abandoned = client.get(f"/v1/matches/{match_id}").json()
    assert abandoned["status"] == "abandoned"
    assert abandoned["flagged"] is None
    assert abandoned["result"] is None
    assert abandoned["pgn"] is None
    assert state.reputation() == {view["certificate"]["black"]: 1}
    assert client.get(f"/v1/matches/{match_id}/receipts").json()["flag"] is None


def test_the_relay_flag_settles_as_a_verifiable_timeout_claim(signed_match: Any) -> None:
    time = FakeTime()
    witness_keypair = generate_hybrid_keypair()
    state, client, view = _start(signed_match, time=time, witness=witness_keypair)
    witness = state.witness
    assert witness is not None
    match_id = view["matchup"]["match_id"]
    ply = len(view["san_moves"])
    time.advance(2_000)
    last = _signed(signed_match, view, "white", ply, CONTINUATION[0][1])
    played = client.post(
        f"/v1/matches/{match_id}/move",
        json=_move_body(signed_match, view, "white", ply, CONTINUATION[0][1]),
    )
    assert played.status_code == 200, played.text

    time.advance(FIXED_TIME_CONTROL.initial_ms + 1_000)
    state.sweep()
    finished = client.get(f"/v1/matches/{match_id}").json()
    bundle = client.get(f"/v1/matches/{match_id}/receipts").json()
    claim = TimeoutClaim.model_validate(
        {
            "network": finished["certificate"]["network"],
            "match_id": match_id,
            "certificate": finished["certificate"],
            "last_move": SignedMove.model_validate(
                {
                    key: value
                    for key, value in last.model_dump(mode="json").items()
                    if key != "clock_ms"
                }
            ).model_dump(mode="json"),
            "clock_evidence": {
                "time_control": bundle["time_control"],
                "final": bundle["flag"],
                "receipts": bundle["receipts"],
                "checkpoint": bundle["checkpoint"],
            },
        }
    )
    witness_key = witness_keypair.public_key_hex
    winner = verify_timeout_claim(
        claim,
        certificate=claim.certificate,
        san_moves=finished["san_moves"],
        public_keys={**dict(signed_match.public_keys), witness: witness_key},
        quorum=DEVNET.clock_witness_quorum,
        max_plies=DEVNET.max_plies,
        lag_grace_ms=DEVNET.lag_grace_ms,
    )
    assert winner == "white"


def test_a_relay_without_a_witness_key_still_runs_the_clock(signed_match: Any) -> None:
    time = FakeTime()
    state, client, view = _start(signed_match, time=time)
    assert state.witness is None
    match_id = view["matchup"]["match_id"]
    ply = len(view["san_moves"])
    time.advance(3_000)
    moved = client.post(
        f"/v1/matches/{match_id}/move",
        json=_move_body(signed_match, view, "white", ply, CONTINUATION[0][1]),
    ).json()
    assert moved["white_ms"] == FIXED_TIME_CONTROL.initial_ms - (3_000 - DEVNET.lag_grace_ms)
    bundle = client.get(f"/v1/matches/{match_id}/receipts").json()
    assert bundle["receipts"][0]["witnesses"] == []


def test_a_live_clocked_session_is_never_reaped_for_inactivity(signed_match: Any) -> None:
    time = FakeTime()
    state, _client, view = _start(signed_match, time=time, timeout=1)
    match_id = view["matchup"]["match_id"]
    time.advance_seconds(10_000)
    assert state.expire() == []
    assert state.get(match_id).status == "active"
    assert state.reputation() == {}


def test_a_silent_join_is_still_reaped(signed_match: Any) -> None:
    time = FakeTime()
    state = _relay(signed_match, time=time, timeout=1)
    client = TestClient(create_app(state))
    client.post("/v1/rounds", json={"round": 0})
    view = client.get("/v1/matches").json()[0]
    _join(client, signed_match, view, "white")
    time.advance_seconds(10_000)
    assert state.expire() == [view["matchup"]["match_id"]]
    assert state.reputation() == {view["certificate"]["black"]: 1}


def test_a_relay_restart_re_bases_the_live_clock(signed_match: Any, tmp_path: Path) -> None:
    store = tmp_path / "relay.json"
    time = FakeTime()
    witness = generate_hybrid_keypair()
    _state, client, view = _start(signed_match, time=time, witness=witness, store=store)
    match_id = view["matchup"]["match_id"]
    ply = len(view["san_moves"])
    time.advance(4_000)
    moved = client.post(
        f"/v1/matches/{match_id}/move",
        json=_move_body(signed_match, view, "white", ply, CONTINUATION[0][1]),
    ).json()
    assert store.exists()

    # Six hours later a new process loads the store: the old monotonic
    # timestamps mean nothing, so the side to move gets its turn again.
    later = FakeTime(ms=time.ms + 6 * 60 * 60 * 1_000)
    reloaded = _relay(signed_match, time=later, witness=generate_hybrid_keypair(), store=store)
    resumed = reloaded.get(match_id)
    assert resumed.status == "active"
    session = reloaded._sessions[match_id]
    assert session.clock is not None and session.clock.ply == ply + 1
    assert resumed.white_ms == moved["white_ms"]
    assert resumed.black_ms == FIXED_TIME_CONTROL.initial_ms
    assert resumed.receipts == 1
    assert resumed.turn == "black"
    later.advance(60_000)
    running = reloaded.get(match_id)
    assert running.black_ms == FIXED_TIME_CONTROL.initial_ms - (60_000 - DEVNET.lag_grace_ms)
    assert running.white_ms == resumed.white_ms


def test_the_round_schedule_opens_one_round_per_interval(signed_match: Any) -> None:
    time = FakeTime()
    state = _relay(signed_match, time=time)
    # Each round number is read into a local: narrowing of ``state.current_round``
    # survives the ``schedule`` calls below, which would make the next assertion
    # look false to mypy and the rest of the test dead code.
    round_number = state.current_round
    assert round_number is None
    assert state.schedule(round_seconds=60.0)
    round_number = state.current_round
    assert round_number == 0
    assert state.schedule(round_seconds=60.0) is None
    time.advance_seconds(61)
    assert state.schedule(round_seconds=60.0)
    round_number = state.current_round
    assert round_number == 1
    # A zero interval disables the schedule; a positive one still works.
    time.advance_seconds(61)
    assert state.schedule(round_seconds=0.0) is None
    round_number = state.current_round
    assert round_number == 1
    assert state.schedule(round_seconds=60.0)
    round_number = state.current_round
    assert round_number == 2
    # rounds_per_epoch caps the schedule.
    time.advance_seconds(61)
    assert state.schedule(round_seconds=60.0) is None
    round_number = state.current_round
    assert round_number == 2


def test_a_relay_config_document_carries_the_witness_and_schedule(
    signed_match: Any, tmp_path: Path
) -> None:
    witness = generate_hybrid_keypair()
    document = {
        "network": DEVNET.network_id,
        "beacon": signed_match.beacon.model_dump(mode="json"),
        "roster": {
            address: {
                "public_key": signed_match.public_keys[address],
                "engine": f"mock-v1:{index:016d}",
                "max_games": 3,
            }
            for index, address in enumerate(signed_match.roster, start=1)
        },
        "timeout_seconds": 60,
        "round_seconds": 900,
        # The schedule opens round 0 at startup, before any node poll, so the
        # epoch's witness count has to come from the document (audit S-02).
        "witness_coverage": DEVNET.clock_witness_quorum + MATCH_SEATS,
    }
    state = Matchmaker.from_document(
        document,
        params=DEVNET,
        store=tmp_path / "relay.json",
        witness_keypair=witness,
        clock_ms=lambda: 1_000,
    )
    assert state.witness == encode_address(witness.public_key_bytes, DEVNET)
    assert state.round_seconds == 900.0
    assert state.witness_coverage == DEVNET.clock_witness_quorum + MATCH_SEATS
    # A schedule with no explicit open_round opens round 0 at startup.
    assert state.current_round == 0
    assert [view.status for view in state.matches()] == ["pending"]


def _miner(
    signed_match: Any,
    address: str,
    app: Any,
    script: tuple[str, ...],
    time: FakeTime,
    witness_keys: tuple[tuple[str, str], ...] = (),
    *,
    node: Any = None,
    submit_timeout_claims: bool = True,
    params: NetworkParams = DEVNET,
) -> EngineMiner:
    account = _account(signed_match, address)
    config = MinerConfig(
        params=params,
        keypair=account.keypair,
        witness_keys=witness_keys,
        submit_timeout_claims=submit_timeout_claims,
    )
    return EngineMiner(
        config,
        engine=ScriptedEngine(list(script)),
        relay=RelayClient("http://relay", client=client_for(app, base_url="http://relay")),
        node=node,
        clock_ms=time.now_ms,
    )


@dataclass
class _ClaimNode:
    """The node calls a timeout claim makes: account, submit, status, proof."""

    balance: int = 100 * 100_000_000
    nonce: int = 0
    height: int = 20
    mined: bool = False
    submitted: list[Transaction] = field(default_factory=list)
    proofs: list[Any] = field(default_factory=list)

    def status(self) -> dict[str, object]:
        return {"height": self.height}

    def account(self, address: str) -> dict[str, object]:
        return {
            "network": DEVNET.network_id,
            "address": address,
            "balance": self.balance,
            "immature": 0,
            "total": self.balance,
            "nonce": self.nonce,
        }

    def submit_transaction(self, tx: Transaction) -> dict[str, object]:
        self.submitted.append(tx)
        return {"network": DEVNET.network_id, "txid": txid(tx)}

    def transaction(self, digest: str) -> dict[str, object]:
        if not any(txid(tx) == digest for tx in self.submitted):
            raise RelayError(f"GET /v1/transactions/{digest} -> 404: unknown transaction")
        if self.mined:
            return {"network": DEVNET.network_id, "txid": digest, "height": self.height}
        return {"network": DEVNET.network_id, "txid": digest, "in_mempool": True}

    def announce_proof(self, proof: Any) -> dict[str, object]:
        self.proofs.append(proof)
        return {"network": DEVNET.network_id, "proof_id": proof.proof_id}

    def close(self) -> None:
        return None


def test_a_miner_settles_a_relay_flag_from_the_relay_receipts(signed_match: Any) -> None:
    time = FakeTime()
    witness = generate_hybrid_keypair()
    state = _relay(signed_match, time=time, witness=witness)
    app = create_app(state)
    client = TestClient(app)
    client.post("/v1/rounds", json={"round": 0})
    view = client.get("/v1/matches").json()[0]
    match_id = view["matchup"]["match_id"]
    witness_address = state.witness
    assert witness_address is not None
    keys = ((witness_address, witness.public_key_hex),)

    white = _miner(signed_match, view["certificate"]["white"], app, ("Qh5",), time, keys)
    black = _miner(signed_match, view["certificate"]["black"], app, (), time, keys)
    assert white.run_once().joined == (match_id,)
    assert black.run_once().joined == (match_id,)
    played = white.run_once()
    assert played.moves == (f"{match_id}:Qh5",)

    # Black stops answering. The relay flags it on its own clock, and the winner
    # turns the relay's signed receipts into a locally verified claim.
    time.advance(FIXED_TIME_CONTROL.initial_ms + 5_000)
    settled = white.run_once()
    assert settled.claims == (match_id,)
    assert white.refusals == []

    claim = white.claims[match_id]
    finished = client.get(f"/v1/matches/{match_id}").json()
    assert finished["flagged"] == "black"
    assert claim.clock_evidence.final == white.matches[match_id].relay_flag
    winner = verify_timeout_claim(
        claim,
        certificate=claim.certificate,
        san_moves=finished["san_moves"],
        public_keys={**dict(signed_match.public_keys), **dict(keys)},
        quorum=DEVNET.clock_witness_quorum,
        max_plies=DEVNET.max_plies,
        lag_grace_ms=DEVNET.lag_grace_ms,
    )
    assert winner == "white"


def test_a_miner_submits_a_flag_claim_and_queues_its_proof(signed_match: Any) -> None:
    """Auto-submission is the default: a flag becomes a signed transaction."""
    time = FakeTime()
    witness = generate_hybrid_keypair()
    state = _relay(signed_match, time=time, witness=witness)
    app = create_app(state)
    client = TestClient(app)
    client.post("/v1/rounds", json={"round": 0})
    view = client.get("/v1/matches").json()[0]
    match_id = view["matchup"]["match_id"]
    witness_address = state.witness
    assert witness_address is not None
    keys = ((witness_address, witness.public_key_hex),)
    node = _ClaimNode()

    white = _miner(
        signed_match,
        view["certificate"]["white"],
        app,
        ("Qh5",),
        time,
        keys,
        node=node,
        params=FLAG_CHAIN,
    )
    black = _miner(
        signed_match, view["certificate"]["black"], app, (), time, keys, params=FLAG_CHAIN
    )
    assert white.run_once().joined == (match_id,)
    assert black.run_once().joined == (match_id,)
    assert white.run_once().moves == (f"{match_id}:Qh5",)

    time.advance(FIXED_TIME_CONTROL.initial_ms + 5_000)
    settled = white.run_once()

    assert settled.claims == (match_id,)
    assert len(node.submitted) == 1
    transaction = node.submitted[0]
    assert transaction.type is TxType.TIMEOUT_CLAIM
    assert transaction.sender == white.address
    assert transaction.nonce == 0
    assert transaction.payload["match_id"] == match_id
    assert settled.claim_submissions[0].txid == txid(transaction)
    assert settled.claim_submissions[0].included is False
    assert white.refusals == []

    # The transaction the miner just sent is the one the chain validates: the
    # certificate signatures, claimant, flag receipt and bond all survive the
    # same checks a block would apply.
    certificate = signed_match.certificate
    chain_state = State(params=FLAG_CHAIN, height=node.height)
    for address in (certificate.white, certificate.black):
        account = chain_state.ensure(address)
        account.public_key = signed_match.public_keys[address]
        account.balance = 100 * 100_000_000
    chain_state.witnesses[witness_address] = WitnessRecord(
        public_key=witness.public_key_hex,
        registered_at_height=0,
    )
    validate_transaction(transaction, FLAG_CHAIN, chain_state, height=node.height)
    apply_transaction(chain_state, transaction, height=node.height)
    record = chain_state.timeout_claims[txid(transaction)]
    assert record.claimant == white.address
    assert record.match_id == match_id

    # Once the node reports the claim in a block, the miner builds the
    # ``time_forfeit`` proof that references it and queues it for its dispute
    # window to close. The re-check is part of the miner's own node bookkeeping,
    # which runs on its cadence rather than on every relay poll, so the clock
    # moves on by that interval first.
    node.mined = True
    time.advance(int(white.config.chain_interval_seconds * 1000))
    settled = white.run_once()
    assert settled.proofs
    assert node.proofs
    proof = node.proofs[-1]
    assert proof.termination == "time_forfeit"
    assert proof.timeout_claim_id == txid(transaction)
    assert proof.winner == white.address


def test_no_submit_timeout_claims_keeps_the_claim_local(signed_match: Any) -> None:
    """``--no-submit-timeout-claims`` is the explicit observation-only mode."""
    time = FakeTime()
    witness = generate_hybrid_keypair()
    state = _relay(signed_match, time=time, witness=witness)
    app = create_app(state)
    client = TestClient(app)
    client.post("/v1/rounds", json={"round": 0})
    view = client.get("/v1/matches").json()[0]
    match_id = view["matchup"]["match_id"]
    witness_address = state.witness
    assert witness_address is not None
    keys = ((witness_address, witness.public_key_hex),)
    node = _ClaimNode()

    white = _miner(
        signed_match,
        view["certificate"]["white"],
        app,
        ("Qh5",),
        time,
        keys,
        node=node,
        submit_timeout_claims=False,
    )
    black = _miner(signed_match, view["certificate"]["black"], app, (), time, keys)
    white.run_once()
    black.run_once()
    white.run_once()
    time.advance(FIXED_TIME_CONTROL.initial_ms + 5_000)
    settled = white.run_once()

    assert settled.claims == (match_id,)
    assert settled.claim_submissions == ()
    assert node.submitted == []
    assert white.pending_claims == {}


def test_a_miner_without_witness_keys_refuses_the_flag(signed_match: Any) -> None:
    time = FakeTime()
    state = _relay(signed_match, time=time, witness=generate_hybrid_keypair())
    app = create_app(state)
    client = TestClient(app)
    client.post("/v1/rounds", json={"round": 0})
    view = client.get("/v1/matches").json()[0]
    match_id = view["matchup"]["match_id"]
    white = _miner(signed_match, view["certificate"]["white"], app, ("Qh5",), time)
    black = _miner(signed_match, view["certificate"]["black"], app, (), time)
    white.run_once()
    black.run_once()
    white.run_once()
    time.advance(FIXED_TIME_CONTROL.initial_ms + 5_000)
    settled = white.run_once()
    assert settled.claims == ()
    assert match_id not in white.claims
    assert any("does not verify" in reason for reason in white.refusals)


def _chess960_relay(
    *,
    time: FakeTime,
    witness: Any,
    store: Path | None = None,
) -> tuple[Matchmaker, dict[str, Any]]:
    keypairs = [hybrid_keypair_from_seed(bytes([60 + index]) * 32) for index in range(2)]
    addresses = [encode_address(keypair.public_key_bytes, DEVNET) for keypair in keypairs]
    roster = [
        RosterEntry(address=address, max_games=3, variant=C960_VARIANT) for address in addresses
    ]
    public_keys = {
        address: keypair.public_key_hex
        for address, keypair in zip(addresses, keypairs, strict=True)
    }
    engines = {address: "mock-v1:test" for address in addresses}
    beacon = Beacon(
        network=DEVNET.network_id,
        epoch=3,
        hash="ef" * 32,
        block_hash="12" * 32,
    )
    relay = Matchmaker(
        DEVNET,
        beacon=beacon,
        roster=roster,
        public_keys=public_keys,
        engines=engines,
        variants={C960_VARIANT: C960},
        store=store,
        clock=time.now_seconds,
        clock_ms=time.now_ms,
        timeout_seconds=300,
        witness_keypair=witness,
    )
    relay.set_witness_coverage(DEVNET.clock_witness_quorum + MATCH_SEATS)
    return relay, {address: keypair for address, keypair in zip(addresses, keypairs, strict=True)}


def _open_chess960_session(
    client: TestClient, relay: Matchmaker, keypairs: dict[str, Any]
) -> dict[str, Any]:
    assert relay.open_round(0)
    view: dict[str, Any] = client.get("/v1/matches").json()[0]
    assert view["certificate"]["variant"] == C960_VARIANT
    assert view["san_moves"] == []
    match_id = view["matchup"]["match_id"]
    for seat in ("white", "black"):
        address = view["certificate"][seat]
        keypair = keypairs[address]
        certificate = MatchCertificate.model_validate(view["certificate"])
        signature = hybrid_sign_domain(
            keypair, Domain.CERTIFICATE, certificate_payload(certificate)
        ).hex()
        response = client.post(
            f"/v1/matches/{match_id}/join",
            json={
                "seat": address,
                "public_key": keypair.public_key_hex,
                "signature": signature,
            },
        )
        assert response.status_code == 200, response.text
        view = response.json()
    assert view["status"] == "active"
    return view


def test_a_chess960_flag_before_the_first_move_is_a_no_show(tmp_path: Path) -> None:
    """A zero-ply clock expiry must not crash the relay or poison its store.

    Chess960's opening is empty, so a seat can lose on time before any move
    exists. GameResult requires at least one ply, so a flag here cannot become
    a time-forfeit result: it abandons the game as a no-show. Before the fix
    the flag receipt was attached, GameResult validation raised, and every
    later read of the relay failed in the same place.
    """
    time = FakeTime()
    witness = generate_hybrid_keypair()
    store = tmp_path / "relay.json"
    relay, keypairs = _chess960_relay(time=time, witness=witness, store=store)
    client = TestClient(create_app(relay))
    view = _open_chess960_session(client, relay, keypairs)
    match_id = view["matchup"]["match_id"]
    white = view["certificate"]["white"]

    # Resigning before moving is not a representable result either, and must
    # be refused without leaving the session half-finished.
    resigned = client.post(f"/v1/matches/{match_id}/resign", json={"seat": white})
    assert resigned.status_code == 400
    assert "before any move" in resigned.json()["detail"]
    assert client.get(f"/v1/matches/{match_id}").json()["status"] == "active"

    # The certificate carries the shipped C960 token's own clock -- ten minutes
    # sudden death, the same control every network's standard event plays now
    # that testnet's one-release twenty minutes is gone -- so the flag lands on
    # the deadline the token declared.
    initial_ms = view["certificate"]["time_control"]["initial_ms"]
    assert initial_ms == time_control_for(C960).initial_ms
    assert initial_ms == FIXED_TIME_CONTROL.initial_ms
    time.advance(initial_ms + 1_000)
    assert relay.sweep() == []

    abandoned = client.get(f"/v1/matches/{match_id}").json()
    assert abandoned["status"] == "abandoned"
    assert abandoned["flagged"] is None
    assert abandoned["result"] is None
    assert abandoned["pgn"] is None
    assert relay.reputation() == {white: 1}
    assert client.get("/v1/status").status_code == 200

    # The abandoned zero-ply session is persisted and must reload cleanly.
    restarted, _ = _chess960_relay(time=time, witness=witness, store=store)
    restarted_client = TestClient(create_app(restarted))
    assert restarted.sweep() == []
    assert restarted_client.get("/v1/status").status_code == 200
    reloaded = restarted_client.get(f"/v1/matches/{match_id}").json()
    assert reloaded["status"] == "abandoned"
    assert reloaded["result"] is None
