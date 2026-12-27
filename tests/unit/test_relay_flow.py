"""The FastAPI relay: a complete two-miner match over ASGI (PROTOCOL.md section 8)."""

from __future__ import annotations

import json
import logging
import stat
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sccp.config import DEVNET
from sccp.crypto.pq import hybrid_sign_domain
from sccp.errors import RelayError
from sccp.miner.matchmaker import MATCH_SEATS, Matchmaker, MatchSession, SessionStatus, create_app
from sccp.node.routes import create_app as create_node_app
from sccp.protocol.models import GameResult, Transcript
from sccp.protocol.transcript import (
    certificate_payload,
    proof_from_transcript,
    result_payload,
)
from sccp.protocol.verification import verify_win_proof
from sccp.serialization import Domain

CONTINUATION = (("white", "Qh5"), ("black", "Nf6"), ("white", "Qxf7#"))


def _engines(signed_match) -> dict[str, str]:
    return {
        account.address: f"mock-v1:{index:016d}"
        for index, account in enumerate(signed_match.accounts.values(), start=1)
    }


def _relay(signed_match, *, store: Path | None = None, clock=None, timeout: int = 300):
    relay = Matchmaker(
        signed_match.params,
        beacon=signed_match.beacon,
        roster=signed_match.roster,
        public_keys=signed_match.public_keys,
        engines=_engines(signed_match),
        book=signed_match.book,
        store=store,
        clock=clock,
        timeout_seconds=timeout,
    )
    # A relay that follows a node is told the epoch's clock-witness count on its
    # first poll; without one the pairing gate is closed by design (audit S-02).
    relay.set_witness_coverage(signed_match.params.clock_witness_quorum + MATCH_SEATS)
    return relay


def _account_for(signed_match, address: str):
    return next(account for account in signed_match.accounts.values() if account.address == address)


def _join_seat(client: TestClient, signed_match, view: dict[str, Any], seat: str) -> dict[str, Any]:
    address = view["certificate"][seat]
    account = _account_for(signed_match, address)
    certificate = signed_match.certificate.__class__.model_validate(view["certificate"])
    signature = hybrid_sign_domain(
        account.keypair,
        Domain.CERTIFICATE,
        certificate_payload(certificate),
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


def _join(client: TestClient, signed_match, view: dict[str, Any]) -> dict[str, Any]:
    for seat in ("white", "black"):
        view = _join_seat(client, signed_match, view, seat)
    return view


def _play(client: TestClient, signed_match, view: dict[str, Any]) -> dict[str, Any]:
    certificate = view["certificate"]
    for seat, san in CONTINUATION:
        response = client.post(
            f"/v1/matches/{view['matchup']['match_id']}/move",
            json={"seat": certificate[seat], "san": san},
        )
        assert response.status_code == 200, response.text
    played: dict[str, Any] = client.get(f"/v1/matches/{view['matchup']['match_id']}").json()
    return played


def _sign_result(client: TestClient, signed_match, view: dict[str, Any]) -> dict[str, Any]:
    result = GameResult.model_validate(view["result"])
    for seat in ("white", "black"):
        address = view["certificate"][seat]
        account = _account_for(signed_match, address)
        signature = hybrid_sign_domain(account.keypair, Domain.RESULT, result_payload(result)).hex()
        response = client.post(
            f"/v1/matches/{view['matchup']['match_id']}/result",
            json={"seat": address, "signature": signature},
        )
        assert response.status_code == 200, response.text
    signed: dict[str, Any] = client.get(f"/v1/matches/{view['matchup']['match_id']}").json()
    return signed


def test_a_complete_match_produces_a_verifiable_proof(signed_match) -> None:
    state = _relay(signed_match)
    views = state.open_round(0)
    assert len(views) == 1
    match_id = views[0].matchup.match_id
    client = TestClient(create_app(state))

    status = client.get("/v1/status").json()
    assert status["network"] == signed_match.params.network_id
    assert status["matches"] == 1
    assert status["open"] == 1

    view = client.get(f"/v1/matches/{match_id}").json()
    assert view["status"] == SessionStatus.PENDING.value
    view = _join(client, signed_match, view)
    assert view["status"] == SessionStatus.ACTIVE.value
    assert set(view["certificate"]["start_signatures"]) == {"white", "black"}

    view = _play(client, signed_match, view)
    assert view["status"] == SessionStatus.FINISHED.value
    assert view["result"]["result"] == "1-0"
    assert view["result"]["termination"] == "checkmate"
    assert view["result"]["plies"] == len(view["san_moves"])

    view = _sign_result(client, signed_match, view)
    assert set(view["result"]["result_signatures"]) == {"white", "black"}

    transcript = Transcript.model_validate(client.get(f"/v1/matches/{match_id}/transcript").json())
    proof = proof_from_transcript(transcript, params=signed_match.params)
    verified = verify_win_proof(proof, signed_match.context)
    assert verified.parsed.game_hash == transcript.result.game_hash
    assert verified.proof.winner in (
        signed_match.certificate.white,
        signed_match.certificate.black,
    )


def test_match_list_filters_by_status(signed_match) -> None:
    """The relay can return only the sessions a live page needs.

    Repeating ``status`` selects several states in one request, so a consumer
    asks for the pending and active sessions without downloading every finished
    one. The unfiltered list stays the default.
    """
    state = _relay(signed_match)
    view = state.open_round(0)[0]
    client = TestClient(create_app(state))
    match_id = view.matchup.match_id
    view = client.get(f"/v1/matches/{match_id}").json()

    assert len(client.get("/v1/matches").json()) == 1
    pending = client.get("/v1/matches?status=pending").json()
    assert [item["matchup"]["match_id"] for item in pending] == [match_id]
    assert client.get("/v1/matches?status=active").json() == []

    view = _join(client, signed_match, view)
    assert view["status"] == SessionStatus.ACTIVE.value
    assert client.get("/v1/matches?status=pending").json() == []
    active = client.get("/v1/matches?status=active").json()
    assert [item["matchup"]["match_id"] for item in active] == [match_id]

    both = client.get("/v1/matches?status=pending&status=active").json()
    assert [item["matchup"]["match_id"] for item in both] == [match_id]
    assert client.get("/v1/matches?status=finished").json() == []
    assert client.get("/v1/matches?status=nonsense").status_code == 422


def test_filtered_listing_does_not_render_excluded_sessions(
    signed_match, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A filtered poll and the status healthcheck skip finished views.

    Rendering every finished game is what made a relay with thousands of
    sessions answer a miner poll with tens of megabytes and a healthcheck with
    a timeout. The filter is applied to sessions before ``view`` is built.
    """
    state = _relay(signed_match)
    view = state.open_round(0)[0].model_dump(mode="json")
    match_id = view["matchup"]["match_id"]
    client = TestClient(create_app(state))
    view = _join(client, signed_match, view)
    white = view["certificate"]["white"]
    response = client.post(f"/v1/matches/{match_id}/resign", json={"seat": white})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "finished"

    rendered: list[str] = []
    original = MatchSession.view

    def spy(self: MatchSession, now_ms: int) -> Any:
        rendered.append(self.matchup.match_id)
        return original(self, now_ms)

    monkeypatch.setattr(MatchSession, "view", spy)

    assert client.get("/v1/matches?status=pending&status=active").json() == []
    assert rendered == []
    status = client.get("/v1/status").json()
    assert status["matches"] == 1
    assert status["open"] == 0
    assert rendered == []

    assert len(client.get("/v1/matches").json()) == 1
    assert rendered == [match_id]


def test_relay_rejects_bad_requests(signed_match) -> None:
    state = _relay(signed_match)
    view = state.open_round(0)[0]
    match_id = view.matchup.match_id
    client = TestClient(create_app(state))

    assert client.get("/v1/matches/" + "00" * 32).status_code == 404
    assert client.get(f"/v1/matches/{match_id}/transcript").status_code == 404
    assert (
        client.post(
            "/v1/matches/" + "00" * 32 + "/join",
            json={
                "seat": view.matchup.white,
                "public_key": "00" * 1985,
                "signature": "00" * 3374,
            },
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"/v1/matches/{match_id}/move",
            json={"seat": view.matchup.white, "san": "e4"},
        ).status_code
        == 400
    )
    with pytest.raises(RelayError):
        state.open_round(0)

    certificate = view.certificate
    joined = _join_seat(client, signed_match, view.model_dump(mode="json"), "white")
    assert joined["status"] == SessionStatus.PENDING.value

    response = client.post(
        f"/v1/matches/{match_id}/move",
        json={"seat": certificate.white, "san": "Qh5"},
    )
    assert response.status_code == 400
    assert "not accepting moves" in response.json()["detail"]

    joined = _join_seat(client, signed_match, joined, "black")
    response = client.post(
        f"/v1/matches/{match_id}/move",
        json={"seat": certificate.black, "san": "e5"},
    )
    assert response.status_code == 400
    assert "turn" in response.json()["detail"]

    response = client.post(
        f"/v1/matches/{match_id}/move",
        json={"seat": certificate.white, "san": "Qh9"},
    )
    assert response.status_code == 400
    assert "legal move" in response.json()["detail"]


def test_relay_restart_preserves_pending_matches_and_transcripts(
    signed_match, tmp_path: Path
) -> None:
    store = tmp_path / "relay.json"
    state = _relay(signed_match, store=store)
    view = state.open_round(0)[0].model_dump(mode="json")
    match_id = view["matchup"]["match_id"]

    first = TestClient(create_app(state))
    view = _join_seat(first, signed_match, view, "white")
    assert view["status"] == SessionStatus.PENDING.value

    restarted = _relay(signed_match, store=store)
    second = TestClient(create_app(restarted))
    # The store carries live sessions and receipts: private to the service account.
    assert stat.S_IMODE(store.stat().st_mode) == 0o600
    pending = second.get(f"/v1/matches/{match_id}").json()
    assert pending["status"] == SessionStatus.PENDING.value
    assert set(pending["certificate"]["start_signatures"]) == {"white"}

    pending = _join_seat(second, signed_match, pending, "black")
    assert pending["status"] == SessionStatus.ACTIVE.value
    pending = _play(second, signed_match, pending)
    pending = _sign_result(second, signed_match, pending)
    transcript = Transcript.model_validate(second.get(f"/v1/matches/{match_id}/transcript").json())
    assert len(transcript.result.result_signatures) == 2

    third = TestClient(create_app(_relay(signed_match, store=store)))
    again = Transcript.model_validate(third.get(f"/v1/matches/{match_id}/transcript").json())
    assert again == transcript
    assert third.get("/v1/status").json()["open"] == 0


def test_relay_store_keeps_only_a_bounded_closed_history(
    signed_match, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store is rewritten per mutation, so finished history must be bounded.

    Keeping every finished session made each join, move and result rewrite the
    whole JSON store under the relay lock. On testnet thousands of games grew
    that dump to tens of megabytes, and by the time a move landed the clock had
    run out. The newest closed sessions stay reachable; older ones are dropped
    even from an oversized store loaded at startup.
    """
    import sccp.miner.relay_store as relay_store_module

    monkeypatch.setattr(relay_store_module, "CLOSED_SESSION_HISTORY", 2)
    store = tmp_path / "relay.json"
    state = _relay(signed_match, store=store)
    client = TestClient(create_app(state))
    finished: list[str] = []
    for round_number in range(3):
        views = state.open_round(round_number)
        assert len(views) == 1
        match_id = views[0].matchup.match_id
        finished.append(match_id)
        view = client.get(f"/v1/matches/{match_id}").json()
        view = _join(client, signed_match, view)
        view = _play(client, signed_match, view)
        view = _sign_result(client, signed_match, view)
    document = json.loads(store.read_text(encoding="utf-8"))
    kept = {item["matchup"]["match_id"] for item in document["sessions"]}
    assert kept == set(finished[-2:])
    assert client.get(f"/v1/matches/{finished[-1]}/transcript").status_code == 200
    assert client.get(f"/v1/matches/{finished[0]}").status_code == 404

    # A restart over a store that now exceeds the window compacts it at load.
    monkeypatch.setattr(relay_store_module, "CLOSED_SESSION_HISTORY", 1)
    reloaded = _relay(signed_match, store=store)
    document = json.loads(store.read_text(encoding="utf-8"))
    assert [item["matchup"]["match_id"] for item in document["sessions"]] == [finished[-1]]
    assert [view.matchup.match_id for view in reloaded.matches()] == [finished[-1]]


def test_closed_history_pruning_never_drops_an_open_session(
    signed_match, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only finished or abandoned sessions count against the history window."""
    import sccp.miner.relay_store as relay_store_module

    monkeypatch.setattr(relay_store_module, "CLOSED_SESSION_HISTORY", 1)
    state = _relay(signed_match, store=tmp_path / "relay.json")
    client = TestClient(create_app(state))

    first = state.open_round(0)[0].model_dump(mode="json")
    first = _join(client, signed_match, first)
    first = _play(client, signed_match, first)
    _sign_result(client, signed_match, first)
    pending_id = state.open_round(1)[0].matchup.match_id
    last = state.open_round(2)[0].model_dump(mode="json")
    last = _join(client, signed_match, last)
    last = _play(client, signed_match, last)
    _sign_result(client, signed_match, last)

    statuses = {view.matchup.match_id: view.status for view in state.matches()}
    assert statuses == {
        pending_id: SessionStatus.PENDING.value,
        last["matchup"]["match_id"]: SessionStatus.FINISHED.value,
    }


def test_relay_expires_silent_matches_and_records_no_shows(signed_match, tmp_path: Path) -> None:
    clock = {"now": 1_000}
    store = tmp_path / "relay.json"
    state = _relay(
        signed_match,
        store=store,
        clock=lambda: clock["now"],
        timeout=10,
    )
    view = state.open_round(0)[0]
    match_id = view.matchup.match_id

    clock["now"] = 1_009
    assert state.expire() == []
    clock["now"] = 1_011
    assert state.expire() == [match_id]
    assert state.get(match_id).status == SessionStatus.ABANDONED.value
    reputation = state.reputation()
    assert reputation == {
        signed_match.certificate.white: 1,
        signed_match.certificate.black: 1,
    }

    restarted = _relay(signed_match, store=store, clock=lambda: clock["now"], timeout=10)
    assert restarted.get(match_id).status == SessionStatus.ABANDONED.value
    assert restarted.reputation() == reputation


def test_relay_config_document_opens_a_round(signed_match, tmp_path: Path) -> None:
    document = {
        "network": signed_match.params.network_id,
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
        "open_round": 0,
        # A relay that opens a round from its document has to know the epoch's
        # witness count first: the pairing gate is fail-closed (audit S-02).
        "witness_coverage": signed_match.params.clock_witness_quorum + MATCH_SEATS,
    }
    state = Matchmaker.from_document(
        document,
        params=signed_match.params,
        store=tmp_path / "relay.json",
    )
    assert len(state.matches()) == 1
    assert state.matches()[0].status == SessionStatus.PENDING.value

    with pytest.raises(RelayError, match="witness_coverage must be a non-negative integer"):
        Matchmaker.from_document(dict(document, witness_coverage=-1), params=signed_match.params)

    broken = dict(document)
    broken["roster"] = {
        address: {"public_key": signed_match.public_keys[address]}
        for address in signed_match.roster
    }
    with pytest.raises(RelayError, match="engine fingerprint"):
        Matchmaker.from_document(broken, params=signed_match.params)


def test_the_relay_refuses_to_pair_without_clock_witnesses(
    signed_match, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Coverage must clear the quorum *plus* the match's own two seats.

    A roster seat is a witness of its epoch, but neither seat of a match may
    witness that match (audit H-03), so the two witnesses a pairing consumes are
    not available to it: the gate compares the reported count with
    ``clock_witness_quorum + MATCH_SEATS`` (PROTOCOL.md 8.4, 10.4).

    An *unknown* count is refused too, and logged once (audit S-02): a relay that
    cannot read the node's ``witnesses`` field used to pair exactly the matches
    whose flags could never be settled. Only ``require_witnesses = False`` -- the
    ``--allow-unwitnessed-rounds`` escape hatch -- opens the gate without a count.
    """
    document: dict[str, object] = {
        "network": signed_match.params.network_id,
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
    }
    quorum = signed_match.params.clock_witness_quorum
    needed = quorum + MATCH_SEATS
    assert quorum >= 1

    unknown = Matchmaker.from_document(document, params=signed_match.params)
    assert unknown.witness_coverage is None, "a relay that does not follow a node cannot know"
    assert unknown.witness_coverage_ok is False, "unknown coverage is not coverage (S-02)"
    with caplog.at_level(logging.WARNING, logger="sccp.miner.matchmaker"):
        with pytest.raises(RelayError, match="no reported clock-witness count"):
            unknown.open_round(0)
        # Said once per epoch, not once per attempt: the second refusal is silent.
        with pytest.raises(RelayError, match="no reported clock-witness count"):
            unknown.open_round(0)
    assert unknown.matches() == []
    assert len([r for r in caplog.records if "clock-witness count" in r.getMessage()]) == 1
    # The escape hatch is the only way past a gate with no count to compare.
    assert unknown.set_witness_coverage(needed) is True
    assert unknown.open_round(0)

    short = Matchmaker.from_document(document, params=signed_match.params)
    assert short.set_witness_coverage(needed - 1) is False
    with pytest.raises(RelayError, match=f"needs {needed}; refusing to pair"):
        short.open_round(0)
    assert short.matches() == []
    # The quorum alone is no longer enough: the match's two seats are in that
    # count and cannot attest for each other (audit H-03).
    assert short.set_witness_coverage(quorum) is (quorum >= needed)

    covered = Matchmaker.from_document(document, params=signed_match.params)
    assert covered.set_witness_coverage(needed) is True
    assert covered.witness_coverage_ok is True
    assert covered.open_round(0)

    devnet = Matchmaker.from_document(
        dict(document, require_witnesses=False), params=signed_match.params
    )
    assert devnet.set_witness_coverage(0) is True, "--allow-unwitnessed-rounds pairs anyway"
    assert devnet.open_round(0)

    store = tmp_path / "relay.json"
    with pytest.raises(RelayError, match="non-negative integer"):
        short.set_witness_coverage(-1)
    with pytest.raises(RelayError, match="non-negative integer"):
        short.set_witness_coverage(True)
    with pytest.raises(RelayError, match="require_witnesses must be true or false"):
        Matchmaker.from_document(
            dict(document, require_witnesses="yes"), params=signed_match.params, store=store
        )


def test_relay_restarts_over_its_own_store(signed_match, tmp_path: Path) -> None:
    """A relay that restarts must reuse the round it already opened on disk."""
    document = {
        "network": signed_match.params.network_id,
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
        "round_seconds": 60,
        # A scheduled round pairs from the document before the first node poll, so
        # it needs the epoch's witness count (audit S-02).
        "witness_coverage": signed_match.params.clock_witness_quorum + MATCH_SEATS,
    }
    store = tmp_path / "relay.json"
    first = Matchmaker.from_document(document, params=signed_match.params, store=store)
    assert len(first.matches()) == 1
    match_id = first.matches()[0].matchup.match_id

    second = Matchmaker.from_document(document, params=signed_match.params, store=store)
    assert [view.matchup.match_id for view in second.matches()] == [match_id]
    assert second.has_round(0)


def test_node_stub_shares_protocol_models(signed_match) -> None:
    # The stub app only has to answer reads, so it runs on the shipped network:
    # the match's own params are a one-ply rule set whose genesis is a different
    # chain, and ``create_app`` reads the shipped genesis file (audit D-14).
    app = create_node_app(
        DEVNET,
        beacons={signed_match.beacon.epoch: signed_match.beacon},
    )
    client = TestClient(app)
    assert client.get("/v1/status").json()["network"] == DEVNET.network_id
    params = client.get("/v1/params").json()
    assert params["network_id"] == DEVNET.network_id
    beacon = client.get(f"/v1/epochs/{signed_match.beacon.epoch}/beacon").json()
    assert beacon["hash"] == signed_match.beacon.hash
    assert client.get("/v1/epochs/999/beacon").status_code == 404
    assert client.get(f"/v1/matches/{signed_match.certificate.match_id}").status_code == 404


def test_rounds_endpoint_and_join_validation(signed_match) -> None:
    state = _relay(signed_match)
    client = TestClient(create_app(state))
    rounds = client.post("/v1/rounds", json={"round": 0})
    assert rounds.status_code == 200, rounds.text
    view = rounds.json()[0]
    match_id = view["matchup"]["match_id"]
    certificate = view["certificate"]
    assert client.post("/v1/rounds", json={"round": 0}).status_code == 400

    carol = signed_match.accounts["carol"]
    response = client.post(
        f"/v1/matches/{match_id}/join",
        json={
            "seat": certificate["white"],
            "public_key": carol.keypair.public_key_hex,
            "signature": "00" * 3374,
        },
    )
    assert response.status_code == 400
    assert "registered key" in response.json()["detail"]

    response = client.post(
        f"/v1/matches/{match_id}/join",
        json={
            "seat": carol.address,
            "public_key": carol.keypair.public_key_hex,
            "signature": "00" * 3374,
        },
    )
    assert response.status_code == 400
    assert "not a seat" in response.json()["detail"]

    joined = _join_seat(client, signed_match, view, "white")
    response = client.post(
        f"/v1/matches/{match_id}/join",
        json={
            "seat": certificate["white"],
            "public_key": signed_match.public_keys[certificate["white"]],
            "signature": joined["certificate"]["start_signatures"]["white"],
        },
    )
    assert response.status_code == 400
    assert "already joined" in response.json()["detail"]


def test_a_join_for_a_seat_the_relay_has_no_key_for_is_a_refusal(signed_match) -> None:
    """A seat whose key the relay never got is a 400, not a crash.

    The join indexed its public-key map directly, so a session naming an address
    outside the registry raised KeyError and the API answered 500: the drip
    logged exactly that on 2026-12-27 while the guest was under stress.
    """
    state = _relay(signed_match)
    view = state.open_round(0)[0]
    match_id = view.matchup.match_id
    white = view.matchup.white
    account = _account_for(signed_match, white)
    state._public_keys.pop(white)
    client = TestClient(create_app(state))

    response = client.post(
        f"/v1/matches/{match_id}/join",
        json={
            "seat": white,
            "public_key": account.keypair.public_key_hex,
            "signature": "00" * 3374,
        },
    )

    assert response.status_code == 400
    assert "is not registered" in response.json()["detail"]


def test_resignation_over_http_also_verifies(signed_match) -> None:
    state = _relay(signed_match)
    view = state.open_round(0)[0].model_dump(mode="json")
    match_id = view["matchup"]["match_id"]
    client = TestClient(create_app(state))
    view = _join(client, signed_match, view)

    white = view["certificate"]["white"]
    response = client.post(f"/v1/matches/{match_id}/resign", json={"seat": white})
    assert response.status_code == 200, response.text
    view = response.json()
    assert view["result"]["termination"] == "resignation"
    assert view["result"]["result"] == "0-1"

    view = _sign_result(client, signed_match, view)
    transcript = Transcript.model_validate(client.get(f"/v1/matches/{match_id}/transcript").json())
    proof = proof_from_transcript(transcript, params=signed_match.params)
    assert verify_win_proof(proof, signed_match.context).proof.match_id == match_id


def test_corrupt_relay_store_is_rejected(signed_match, tmp_path: Path) -> None:
    malformed = tmp_path / "bad.json"
    malformed.write_text("{not json", encoding="utf-8")
    with pytest.raises(RelayError, match="cannot read relay store"):
        _relay(signed_match, store=malformed)

    wrong_network = tmp_path / "wrong.json"
    wrong_network.write_text(
        '{"format": 1, "network": "testnet", "sessions": [], "no_shows": {}}',
        encoding="utf-8",
    )
    with pytest.raises(RelayError, match="belongs to network"):
        _relay(signed_match, store=wrong_network)

    bad_session = tmp_path / "session.json"
    bad_session.write_text(
        '{"format": 1, "network": "devnet", "sessions": [{}], "no_shows": {}}',
        encoding="utf-8",
    )
    with pytest.raises(RelayError, match="stored match session is invalid"):
        _relay(signed_match, store=bad_session)
