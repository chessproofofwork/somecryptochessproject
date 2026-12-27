"""Miner and relay resilience: failover, restarts, stale sessions, duplicates."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient

from sccp.chess.engines import ScriptedEngine
from sccp.config import DEVNET
from sccp.crypto.pq import hybrid_sign_domain
from sccp.errors import RelayError, RelayNotFound, RelayUnavailable
from sccp.miner.clients import is_gone
from sccp.miner.engine_miner import EngineMiner, MinerConfig, RelayClient, RelayPool
from sccp.miner.matchmaker import MATCH_SEATS, Matchmaker, create_app
from sccp.protocol.transcript import certificate_payload
from sccp.serialization import Domain
from sccp.transport import client_for


def _relay(signed_match: Any) -> Matchmaker:
    engines = {
        account.address: f"mock-v1:{index:016d}"
        for index, account in enumerate(signed_match.accounts.values(), start=1)
    }
    relay = Matchmaker(
        signed_match.params,
        beacon=signed_match.beacon,
        roster=signed_match.roster,
        public_keys=signed_match.public_keys,
        engines=engines,
        book=signed_match.book,
        timeout_seconds=300,
    )
    # A relay that follows a node is told the epoch's clock-witness count on its
    # first poll; without one the pairing gate is closed by design (audit S-02).
    relay.set_witness_coverage(signed_match.params.clock_witness_quorum + MATCH_SEATS)
    return relay


def _account(signed_match: Any, address: str) -> Any:
    return next(account for account in signed_match.accounts.values() if account.address == address)


def _join(
    client: TestClient, signed_match: Any, view: Mapping[str, Any], seat: str
) -> dict[str, Any]:
    address = view["certificate"][seat]
    account = _account(signed_match, address)
    signature = hybrid_sign_domain(
        account.keypair,
        Domain.CERTIFICATE,
        certificate_payload(signed_match.certificate),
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


class _ScriptedRelay:
    """A relay endpoint with a scripted answer, for pool tests."""

    def __init__(
        self, *, matches: list[Any] | None = None, failure: Exception | None = None
    ) -> None:
        self.matches_value = [] if matches is None else matches
        self.failure = failure
        self.calls = 0
        self.closed = 0

    def matches(self, *, status: Sequence[str] | None = None) -> list[Any]:
        self.calls += 1
        if self.failure is not None:
            raise self.failure
        return self.matches_value

    def close(self) -> None:
        self.closed += 1


def _pool(*endpoints: _ScriptedRelay, urls: tuple[str, ...]) -> RelayPool:
    by_url = dict(zip(urls, endpoints, strict=True))
    return RelayPool(urls, client_factory=lambda url: cast("RelayClient", by_url[url]))


def test_a_dead_endpoint_moves_the_pool_and_the_move_sticks() -> None:
    dead = _ScriptedRelay(failure=RelayUnavailable("connection refused"))
    live = _ScriptedRelay(matches=[{"match": 1}])
    pool = _pool(dead, live, urls=("http://a", "http://b"))
    assert pool.base_url == "http://a"
    assert cast("Any", pool.matches()) == [{"match": 1}]
    assert pool.base_url == "http://b"
    assert dead.calls == 1
    # The next call goes straight to the endpoint that answered.
    assert cast("Any", pool.matches()) == [{"match": 1}]
    assert live.calls == 2
    assert dead.calls == 1


def test_a_rejected_request_does_not_fail_over() -> None:
    rejected = _ScriptedRelay(failure=RelayError("move 7 -> 409: not your turn"))
    fallback = _ScriptedRelay(matches=[])
    pool = _pool(rejected, fallback, urls=("http://a", "http://b"))
    with pytest.raises(RelayError, match="not your turn"):
        pool.matches()
    assert pool.base_url == "http://a"
    assert fallback.calls == 0


def test_the_pool_reports_every_endpoint_when_none_answer() -> None:
    pool = _pool(
        _ScriptedRelay(failure=RelayUnavailable("a down")),
        _ScriptedRelay(failure=RelayUnavailable("b down")),
        urls=("http://a", "http://b"),
    )
    with pytest.raises(RelayUnavailable, match="no relay endpoint answered") as raised:
        pool.matches()
    assert "http://a" in str(raised.value)
    assert "http://b" in str(raised.value)


def test_the_pool_normalises_endpoints_and_needs_one() -> None:
    pool = RelayPool(("http://a/", "http://a", "http://b/"))
    assert pool.urls == ("http://a", "http://b")
    with pytest.raises(RelayError, match="at least one relay endpoint"):
        RelayPool(())
    with pytest.raises(RelayError, match="at least one relay endpoint"):
        RelayPool(("",))


def test_closing_the_pool_closes_every_endpoint() -> None:
    first = _ScriptedRelay(failure=RelayUnavailable("down"))
    second = _ScriptedRelay()
    pool = _pool(first, second, urls=("http://a", "http://b"))
    pool.matches()
    pool.close()
    assert first.closed == 1
    assert second.closed == 1


def _miner(
    signed_match: Any,
    *,
    address: str,
    relay: Any,
    script: tuple[str, ...] = (),
    clock_ms: Any = None,
) -> EngineMiner:
    config = MinerConfig(
        params=DEVNET,
        keypair=_account(signed_match, address).keypair,
        submit_timeout_claims=False,
    )
    return EngineMiner(
        config,
        engine=ScriptedEngine(list(script)),
        relay=relay,
        clock_ms=clock_ms or (lambda: 0),
    )


def _dead_transport(url: str) -> RelayClient:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    return RelayClient(
        url,
        client=httpx.Client(transport=httpx.MockTransport(refuse)),
        retries=1,
        backoff=lambda attempt: None,
    )


def test_the_relay_client_requests_only_open_matches() -> None:
    """The miner's poll must carry the status filter the relay can apply."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[])

    relay = RelayClient(
        "http://relay",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        retries=1,
        backoff=lambda attempt: None,
    )
    assert relay.matches(status=("pending", "active")) == []
    assert seen[0].url.path == "/v1/matches"
    assert seen[0].url.query.decode() == "status=pending&status=active"


def test_a_404_from_the_relay_is_final_and_not_retried() -> None:
    """A pruned session answers 404 once: it is gone, and not worth retrying.

    The client raised a plain ``RelayError`` for a 404, so a forgotten match
    cost its retries before the miner could decide anything, and nothing but the
    error's text told the caller the id would never answer again. It now raises
    :class:`~sccp.errors.RelayNotFound` on the first answer, which is what the
    miner and the witness key off to close the match.
    """
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(404, json={"detail": "unknown match"})

    relay = RelayClient(
        "http://relay",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        retries=3,
        backoff=lambda attempt: None,
    )
    with pytest.raises(RelayNotFound, match="unknown match") as raised:
        relay.match("ab" * 32)
    assert len(seen) == 1
    assert is_gone(raised.value)
    # A client of a miner's own that raises a plain RelayError still counts.
    assert is_gone(RelayError("GET /v1/matches/ab -> 404: unknown match"))


def test_a_miner_joins_and_plays_through_a_fallback_relay(signed_match: Any) -> None:
    relay = _relay(signed_match)
    client = TestClient(create_app(relay))
    client.post("/v1/rounds", json={"round": 0})
    view = client.get("/v1/matches").json()[0]
    white = view["certificate"]["white"]
    pool = RelayPool(
        ("http://dead", "http://live"),
        client_factory=lambda url: (
            _dead_transport(url)
            if url == "http://dead"
            else RelayClient(url, client=client_for(create_app(relay), base_url=url))
        ),
    )
    miner = _miner(signed_match, address=white, relay=pool, script=("Qh5",))
    tick = miner.run_once()
    assert tick.joined == (view["matchup"]["match_id"],)
    assert not tick.refusals
    assert pool.base_url == "http://live"


def test_a_restarted_relay_re_bases_the_match(signed_match: Any) -> None:
    """A wiped relay store re-opens the schedule: the miner re-bases, not dies."""
    relay = _relay(signed_match)
    client = TestClient(create_app(relay))
    client.post("/v1/rounds", json={"round": 0})
    view = client.get("/v1/matches").json()[0]
    white = view["certificate"]["white"]
    miner = _miner(
        signed_match,
        address=white,
        relay=RelayClient("http://relay", client=client_for(create_app(relay))),
        script=("Qh5",),
    )
    # Both seats join through the live relay, then the miner plays our move.
    for seat in ("white", "black"):
        view = _join(client, signed_match, view, seat)
    tick = miner.run_once()
    assert tick.moves == (f"{view['matchup']['match_id']}:Qh5",)
    assert miner.matches[view["matchup"]["match_id"]].san_moves[-1] == "Qh5"

    # The relay restarts with an empty store: same deterministic session, no
    # moves, no joins. The miner must re-base its view instead of refusing.
    restarted = create_app(_relay(signed_match))
    restarted_client = TestClient(restarted)
    restarted_client.post("/v1/rounds", json={"round": 0})
    miner.relay = RelayClient("http://relay", client=client_for(restarted))
    tick = miner.run_once()
    assert not tick.refusals
    fresh = restarted_client.get("/v1/matches").json()[0]
    assert miner.matches[view["matchup"]["match_id"]].san_moves == fresh["san_moves"]
    assert tick.joined == (view["matchup"]["match_id"],)


def test_a_stale_session_is_a_refusal_not_a_crash(signed_match: Any) -> None:
    relay = _relay(signed_match)
    client = TestClient(create_app(relay))
    client.post("/v1/rounds", json={"round": 0})
    view = client.get("/v1/matches").json()[0]
    white = view["certificate"]["white"]

    class _Stale:
        """Lists the match but has forgotten the session, like a wiped store."""

        def matches(self) -> list[Any]:
            return [relay.matches()[0]]

        def join(self, *args: object, **kwargs: object) -> None:
            raise RelayError(f"match {view['matchup']['match_id']} -> 404: unknown match")

    miner = _miner(signed_match, address=white, relay=_Stale())
    tick = miner.run_once()
    assert any("404" in refusal for refusal in tick.refusals)
    assert tick.joined == ()


def test_a_clock_correction_does_not_stop_the_miner(signed_match: Any) -> None:
    relay = _relay(signed_match)
    client = TestClient(create_app(relay))
    client.post("/v1/rounds", json={"round": 0})
    view = client.get("/v1/matches").json()[0]
    match_id = view["matchup"]["match_id"]
    white = view["certificate"]["white"]
    black = view["certificate"]["black"]
    for seat in ("white", "black"):
        view = _join(client, signed_match, view, seat)
    clock = {"now": 1_000_000}
    miner = _miner(
        signed_match,
        address=white,
        relay=RelayClient("http://relay", client=client_for(create_app(relay))),
        script=("Qh5", "Qxf7#"),
        clock_ms=lambda: clock["now"],
    )
    tick = miner.run_once()
    assert tick.moves[-1].endswith(":Qh5")
    # A local clock step backwards (an NTP correction) must not wedge the miner:
    # the relay owns the clock and keeps accepting legal moves.
    clock["now"] -= 600_000
    assert (
        client.post(f"/v1/matches/{match_id}/move", json={"seat": black, "san": "Nf6"}).status_code
        == 200
    )
    tick = miner.run_once()
    assert tick.moves[-1].endswith(":Qxf7#")
    assert not tick.refusals


def test_a_duplicate_join_or_move_is_refused(signed_match: Any) -> None:
    relay = _relay(signed_match)
    client = TestClient(create_app(relay))
    client.post("/v1/rounds", json={"round": 0})
    view = client.get("/v1/matches").json()[0]
    match_id = view["matchup"]["match_id"]
    white = view["certificate"]["white"]
    view = _join(client, signed_match, view, "white")
    duplicate_join = client.post(
        f"/v1/matches/{match_id}/join",
        json={"seat": white, "public_key": "0" * 3970, "signature": "0" * 128},
    )
    assert duplicate_join.status_code in (400, 409, 422)
    view = _join(client, signed_match, view, "black")
    assert (
        client.post(f"/v1/matches/{match_id}/move", json={"seat": white, "san": "Qh5"}).status_code
        == 200
    )
    replay = client.post(f"/v1/matches/{match_id}/move", json={"seat": white, "san": "Qh5"})
    assert replay.status_code in (400, 409, 422)
    assert client.get(f"/v1/matches/{match_id}").json()["san_moves"].count("Qh5") == 1
