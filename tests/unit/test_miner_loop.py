"""The unattended engine miner, driven by a stub relay."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, cast

import pytest

from sccp.chess.engines import ScriptedEngine
from sccp.chess.openings import book_for
from sccp.chess.pgn import validate_pgn
from sccp.chess.rulesets import chess960_start_fen, ruleset_for
from sccp.chess.variants import board_for_variant
from sccp.config import C960, DEVNET
from sccp.errors import EpochPipelineError, MinerError, RelayError, RelayNotFound, RelayUnavailable
from sccp.miner.engine_miner import (
    CHAIN_INTERVAL_SECONDS,
    FOLLOW_UP_BACKOFF_SECONDS,
    PROOF_RETRY_ATTEMPTS,
    EngineMiner,
    MinerConfig,
    NodeClient,
    RelayClient,
)
from sccp.miner.epoch_pipeline import PipelineAction
from sccp.miner.matchmaker import MatchView
from sccp.protocol.clocks import time_control_for
from sccp.protocol.models import Color, GameResult, Matchup, Transcript, WinProof
from sccp.protocol.transcript import (
    create_certificate,
    create_result,
    expected_from_certificate,
    render_transcript_pgn,
    sign_certificate,
    sign_result,
    start_opening_ref,
)

MATCH_ID = "ab" * 32
OPENING = tuple(book_for(DEVNET).select(bytes(32), MATCH_ID).moves)
SECRET = "22" * 32
"""A valid 32-byte hex availability nonce for the pipeline wiring tests."""


@dataclass
class _StubRelay:
    """A relay that records what the miner did and can be scripted to answer."""

    view: MatchView
    transcript_doc: Any = None
    calls: list[tuple[str, ...]] = field(default_factory=list)
    fail: str | None = None
    closed: bool = False
    filter_open: bool = False
    status_queries: list[tuple[str, ...] | None] = field(default_factory=list)
    match_error: Exception | None = None
    transcript_error: Exception | None = None
    follow_ups: list[str] = field(default_factory=list)

    def _guard(self) -> None:
        if self.fail is not None:
            raise RelayError(self.fail)

    def matches(self, *, status: Sequence[str] | None = None) -> list[MatchView]:
        self._guard()
        self.status_queries.append(None if status is None else tuple(status))
        if self.filter_open and status is not None and self.view.status not in status:
            return []
        return [self.view]

    def match(self, match_id: str) -> MatchView:
        self._guard()
        assert match_id == self.view.matchup.match_id
        self.follow_ups.append(match_id)
        if self.match_error is not None:
            raise self.match_error
        return self.view

    def join(self, match_id: str, *, seat: str, public_key: str, signature: str) -> MatchView:
        self._guard()
        self.calls.append(("join", seat))
        colour: Color = "white" if seat == self.view.matchup.white else "black"
        signatures = dict(self.view.certificate.start_signatures)
        signatures[colour] = signature
        certificate = self.view.certificate.model_copy(update={"start_signatures": signatures})
        both = set(signatures) == {"white", "black"}
        status = "active" if both else "pending"
        self.view = self.view.model_copy(update={"status": status, "certificate": certificate})
        return self.view

    def move(
        self,
        match_id: str,
        *,
        seat: str,
        san: str,
        network: str | None = None,
        ply: int | None = None,
        clock_ms: int | None = None,
        signature: str | None = None,
    ) -> MatchView:
        self._guard()
        self.calls.append(("move", seat, san))
        if signature is not None:
            self.calls.append(("signed", str(ply), str(network)))
        self.view = self.view.model_copy(update={"san_moves": (*self.view.san_moves, san)})
        return self.view

    def receipts(self, match_id: str) -> Any:
        """No timed sessions in the stub: the miner falls back to local receipts."""
        self._guard()
        return None

    def result(self, match_id: str, *, seat: str, signature: str) -> MatchView:
        self._guard()
        self.calls.append(("result", seat))
        return self.view

    def resign(self, match_id: str, *, seat: str) -> MatchView:
        """Record a resignation and finish the session from the mover's side."""
        self._guard()
        self.calls.append(("resign", seat))
        white_moved = len(self.view.san_moves) % 2 == 0
        loser = self.view.matchup.white if white_moved else self.view.matchup.black
        winner: Literal["0-1", "1-0"] = "0-1" if loser == self.view.matchup.white else "1-0"
        result = GameResult(
            network=self.view.matchup.network,
            match_id=self.view.matchup.match_id,
            move_commitment="00" * 32,
            game_hash="ef" * 32,
            result=winner,
            termination="resignation",
            plies=len(self.view.san_moves),
            result_signatures={},
        )
        self.view = self.view.model_copy(update={"status": "finished", "result": result})
        return self.view

    def close(self) -> None:
        self.closed = True

    def transcript(self, match_id: str) -> Any:
        self._guard()
        if self.transcript_error is not None:
            raise self.transcript_error
        if self.transcript_doc is None:
            raise RelayError("no transcript")
        return self.transcript_doc


def _matchup(white: str, black: str) -> Matchup:
    return Matchup(
        network=DEVNET.network_id, match_id=MATCH_ID, epoch=3, round=0, white=white, black=black
    )


def _view(
    white: str,
    black: str,
    *,
    status: str = "pending",
    moves: tuple[str, ...] = OPENING,
    result: GameResult | None = None,
) -> MatchView:
    matchup = _matchup(white, black)
    certificate = create_certificate(
        matchup,
        _line(matchup),
        engine_white="mock-v1:aaaaaaaaaaaaaaaa",
        engine_black="mock-v1:bbbbbbbbbbbbbbbb",
    )
    return MatchView(
        matchup=matchup,
        status=status,
        san_moves=moves,
        certificate=certificate,
        result=result,
    )


def _line(matchup: Matchup) -> Any:
    from sccp.chess.openings import book_for

    book = book_for(DEVNET)
    return book.select(bytes(32), matchup.match_id)


def _miner(
    accounts: Any,
    relay: _StubRelay,
    script: tuple[str, ...] = ("Nf3",),
    clock: Callable[[], int] = lambda: 0,
    *,
    resign_after_plies: int | None = None,
    node: Any = None,
) -> EngineMiner:
    alice = accounts["alice"]
    config = MinerConfig(
        params=DEVNET, keypair=alice.keypair, resign_after_plies=resign_after_plies
    )
    return EngineMiner(
        config,
        engine=ScriptedEngine(list(script)),
        relay=relay,  # type: ignore[arg-type]
        node=node,
        clock_ms=clock,
    )


def _c960_finished_game(accounts: Any) -> tuple[Any, dict[str, Any], MatchView, Transcript]:
    """A finished C960 token game whose transcript both seats signed."""
    token = C960.model_copy(update={"min_plies": 1})
    variants = {token.name: token}
    alice, bob = accounts["alice"], accounts["bob"]
    matchup = Matchup(
        network=DEVNET.network_id,
        match_id=MATCH_ID,
        epoch=3,
        round=0,
        white=alice.address,
        black=bob.address,
        variant=token.name,
    )
    rules = ruleset_for(token.ruleset or token.name)
    opening = start_opening_ref(token.name, rules, start_fen=chess960_start_fen(0))
    certificate = create_certificate(
        matchup,
        opening,
        engine_white="mock-v1:aaaaaaaaaaaaaaaa",
        engine_black="mock-v1:bbbbbbbbbbbbbbbb",
        time_control=time_control_for(token),
        variants=variants,
    )
    certificate = sign_certificate(certificate, "white", alice.keypair)
    certificate = sign_certificate(certificate, "black", bob.keypair)
    board = board_for_variant(
        token.ruleset or token.name,
        opening.start_fen,
        token_start_fen=token.start_fen,
    )
    move = next(iter(board.legal_moves))
    san = board.san(move)
    board.push(move)
    pgn = render_transcript_pgn(
        certificate,
        board,
        result="1-0",
        termination="resignation",
        variants=variants,
    )
    parsed = validate_pgn(
        pgn,
        params=DEVNET,
        expected=expected_from_certificate(certificate),
        require_win=True,
        variants=variants,
    )
    result = create_result(certificate, parsed)
    result = sign_result(result, certificate, "white", alice.keypair)
    result = sign_result(result, certificate, "black", bob.keypair)
    transcript = Transcript(certificate=certificate, result=result, pgn=pgn)
    view = MatchView(
        matchup=matchup,
        status="finished",
        san_moves=(san,),
        certificate=certificate,
        result=result,
    )
    return token, variants, view, transcript


def test_config_exposes_network_address_and_limit(protocol_accounts: Any) -> None:
    alice = protocol_accounts["alice"]
    config = MinerConfig.for_network("devnet", alice.keypair, nodes_per_move=1234)
    assert config.network == "devnet"
    assert config.address == alice.address
    assert config.limit.nodes == 1234
    deeper = MinerConfig.for_network("devnet", alice.keypair, depth=3)
    assert deeper.limit.depth == 3


def test_a_registered_token_winner_builds_its_proof(protocol_accounts: Any) -> None:
    """The normal win path carries chain-registered variants into proof validation."""
    token, variants, view, transcript = _c960_finished_game(protocol_accounts)
    relay = _StubRelay(view, transcript_doc=transcript)
    miner = EngineMiner(
        MinerConfig(
            params=DEVNET,
            keypair=protocol_accounts["alice"].keypair,
            variant=token.name,
            variants=variants,
        ),
        engine=ScriptedEngine([]),
        relay=relay,  # type: ignore[arg-type]
        clock_ms=lambda: 0,
    )

    tick = miner.run_once()

    assert tick.refusals == ()
    assert tick.proofs
    proof = miner.proofs[tick.proofs[0]]
    assert proof.variant == token.name


def test_relay_outage_is_recorded_as_a_refusal(protocol_accounts: Any) -> None:
    alice = protocol_accounts["alice"]
    relay = _StubRelay(_view(alice.address, "sccpt1peerpeerpeer"), fail="connection refused")
    miner = _miner(protocol_accounts, relay)
    tick = miner.run_once()
    assert tick.observed == 0
    assert tick.refusals and "relay unavailable" in tick.refusals[0]


def test_a_refusal_is_logged_the_first_time_the_reason_appears(
    protocol_accounts: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A refusal is logged, not only recorded, so a frozen seat is visible.

    When every availability submission was refused the miner recorded it and kept
    polling, so the fleet looked healthy while the testnet stopped playing. The
    first of each distinct refusal is the line an operator needs; repeating it on
    every poll would bury the one that matters.
    """
    alice = protocol_accounts["alice"]
    relay = _StubRelay(_view(alice.address, "sccpt1peerpeerpeer"), fail="connection refused")
    miner = _miner(protocol_accounts, relay)

    with caplog.at_level(logging.WARNING, logger="sccp.miner.engine_miner"):
        miner.run_once()
        miner.run_once()

    logged = [
        record.getMessage() for record in caplog.records if record.name == "sccp.miner.engine_miner"
    ]
    assert logged.count("miner refused: relay unavailable: connection refused") == 1


def test_matches_we_are_not_seated_in_are_ignored(protocol_accounts: Any) -> None:
    relay = _StubRelay(_view("sccpt1otherotherother", "sccpt1otherotherothe2"))
    miner = _miner(protocol_accounts, relay)
    tick = miner.run_once()
    assert tick.observed == 0
    assert relay.calls == []


def test_pending_match_is_joined_and_then_played(protocol_accounts: Any) -> None:
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address))
    miner = _miner(protocol_accounts, relay)
    first = miner.run_once()
    assert first.joined == (MATCH_ID,)
    assert relay.calls == [("join", alice.address)]

    # The opponent joins, so the relay activates the session and it is our move.
    relay.view = relay.view.model_copy(update={"status": "active"})
    second = miner.run_once()
    assert second.moves and relay.calls[1] == ("move", alice.address, "Nf3")
    assert miner.matches[MATCH_ID].san_moves == [*OPENING, "Nf3"]


def test_a_pending_match_is_not_joined_twice(protocol_accounts: Any) -> None:
    """A seat that is waiting for its opponent must not re-join every poll."""
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address))
    miner = _miner(protocol_accounts, relay)
    first = miner.run_once()
    second = miner.run_once()
    assert first.joined == (MATCH_ID,)
    assert second.joined == ()
    assert second.refusals == ()
    assert [call for call in relay.calls if call[0] == "join"] == [("join", alice.address)]
    assert set(relay.view.certificate.start_signatures) == {"white"}


def test_the_miner_waits_when_it_is_not_to_move(protocol_accounts: Any) -> None:
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address, status="finished"))
    relay.view = relay.view.model_copy(update={"status": "active", "san_moves": (*OPENING, "Nf3")})
    miner = _miner(protocol_accounts, relay)
    miner.run_once()
    before = len(relay.calls)
    second = miner.run_once()
    assert second.moves == ()
    assert len(relay.calls) == before


def test_a_stalled_game_is_resigned_on_our_turn(protocol_accounts: Any) -> None:
    """A drawn-out game must end decisively, or it never yields a proof."""
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address, status="active"))
    miner = _miner(protocol_accounts, relay, resign_after_plies=len(OPENING))
    tick = miner.run_once()
    assert tick.resignations == (MATCH_ID,)
    assert tick.moves == ()
    assert ("resign", alice.address) in relay.calls
    assert relay.view.status == "finished"
    assert relay.view.result is not None
    assert relay.view.result.termination == "resignation"
    assert relay.view.result.result == "0-1"  # White (alice) resigned


def test_a_game_below_the_ply_limit_is_played_on(protocol_accounts: Any) -> None:
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address, status="active"))
    miner = _miner(protocol_accounts, relay, resign_after_plies=len(OPENING) + 2)
    tick = miner.run_once()
    assert tick.resignations == ()
    assert tick.moves == (f"{MATCH_ID}:Nf3",)
    assert not [call for call in relay.calls if call[0] == "resign"]


def test_a_miner_never_resigns_when_it_is_not_to_move(protocol_accounts: Any) -> None:
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address, status="active"))
    miner = _miner(protocol_accounts, relay, resign_after_plies=len(OPENING))
    # A relay report that adds a ply leaves Black to move, so White must not resign.
    relay.view = relay.view.model_copy(update={"san_moves": (*OPENING, "a6")})
    tick = miner.run_once()
    assert tick.resignations == ()
    assert not [call for call in relay.calls if call[0] == "resign"]


def test_resignation_is_off_by_default(protocol_accounts: Any) -> None:
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address, status="active"))
    miner = _miner(protocol_accounts, relay)
    assert miner.config.resign_after_plies is None
    tick = miner.run_once()
    assert tick.resignations == ()
    assert tick.moves == (f"{MATCH_ID}:Nf3",)


def test_unreproducible_results_are_refused(protocol_accounts: Any) -> None:
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    result = GameResult(
        network=DEVNET.network_id,
        match_id=MATCH_ID,
        move_commitment="00" * 32,
        game_hash="cd" * 32,
        result="0-1",
        termination="checkmate",
        plies=99,
        result_signatures={},
    )
    relay = _StubRelay(_view(alice.address, bob.address, status="finished", result=result))
    miner = _miner(protocol_accounts, relay, script=())
    tick = miner.run_once()
    assert tick.proofs == ()
    assert any("unreproducible" in reason for reason in tick.refusals)


def test_timeout_claims_need_local_state_and_a_flagged_clock(protocol_accounts: Any) -> None:
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address))
    miner = _miner(protocol_accounts, relay)
    assert miner.build_timeout_claim(relay.view) is None
    assert any("no local state" in reason for reason in miner.refusals)
    miner.run_once()
    assert miner.build_timeout_claim(relay.view, witnesses=()) is None


def test_plan_builders_sign_real_transactions(live_chain: Any) -> None:
    alice = live_chain.accounts["alice"]
    params = live_chain.chain.params
    miner = EngineMiner(
        MinerConfig(params=params, keypair=alice.keypair),
        engine=ScriptedEngine([]),
        relay=cast(
            "RelayClient", _StubRelay(_view(alice.address, live_chain.accounts["bob"].address))
        ),
        clock_ms=lambda: 0,
    )
    state = live_chain.chain.state
    secret = live_chain.nonce_secrets["alice"]
    availability = miner.plan_availability(state, nonce_secret=secret)
    reveal = miner.plan_reveal(state, nonce_secret=secret)
    register = miner.plan_register(state)
    assert availability.type == "availability"
    assert reveal.type == "reveal"
    assert register.type == "register"
    assert register.payload["engine"] == miner.engine.fingerprint


def test_receipts_are_kept_per_match(protocol_accounts: Any) -> None:
    alice = protocol_accounts["alice"]
    miner = _miner(protocol_accounts, _StubRelay(_view(alice.address, "sccpt1peerpeerpeer")))
    assert miner.receipts_for("unknown") == ()
    assert miner.books == {}


def test_timeout_claims_need_witness_receipts(protocol_accounts: Any) -> None:
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    now = {"ms": 0}
    relay = _StubRelay(_view(alice.address, bob.address))
    miner = _miner(protocol_accounts, relay, clock=lambda: now["ms"])
    miner.run_once()  # join
    relay.view = relay.view.model_copy(update={"status": "active"})
    miner.run_once()  # one signed move, so a claim has evidence to attach
    now["ms"] = 10**9  # both clocks are long gone
    assert miner.build_timeout_claim(relay.view) is None
    assert miner.claims == {}
    assert any("witness receipts" in reason for reason in miner.refusals)


def _proof(proof_id: str = "ab" * 32, epoch: int = 3) -> Any:
    """A proof shell: the announcement tests only need the id."""
    return WinProof.model_construct(network=DEVNET.network_id, proof_id=proof_id, epoch=epoch)


@dataclass
class _StubNode:
    """A node whose proof admission and finality checkpoint the test scripts."""

    error: str | None = None
    attempts: list[str] = field(default_factory=list)
    accepted: list[str] = field(default_factory=list)
    checkpoint: dict[str, object] | None = None
    attestations: list[Any] = field(default_factory=list)
    finality_queries: int = 0
    finality_error: str | None = None

    def announce_proof(self, proof: Any) -> dict[str, object]:
        self.attempts.append(proof.proof_id)
        if self.error is not None:
            raise RelayError(self.error)
        self.accepted.append(proof.proof_id)
        return {"network": DEVNET.network_id, "proof_id": proof.proof_id}

    def finality(self) -> dict[str, object]:
        self.finality_queries += 1
        if self.finality_error is not None:
            raise RelayError(self.finality_error)
        return {"network": DEVNET.network_id, "finalized_height": 0, "checkpoint": self.checkpoint}

    def submit_finality_attestation(self, attestation: Any) -> dict[str, object]:
        self.attestations.append(attestation)
        return {"network": DEVNET.network_id, "signer": attestation.signer, "accepted": True}


def test_the_miner_signs_a_checkpoint_once_and_moves_to_the_next(
    protocol_accounts: Any,
) -> None:
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    now = {"ms": 0}
    node = _StubNode(checkpoint={"height": 3, "block_hash": "ab" * 32})
    miner = _miner(
        protocol_accounts,
        _StubRelay(_view(alice.address, bob.address)),
        clock=lambda: now["ms"],
        node=node,
    )

    miner._attest_finality()
    assert len(node.attestations) == 1
    attestation = node.attestations[0]
    assert attestation.network == DEVNET.network_id
    assert attestation.height == 3
    assert attestation.block_hash == "ab" * 32
    assert attestation.signer == alice.address

    now["ms"] += int(miner.config.finality_interval_seconds * 1000)
    miner._attest_finality()
    assert len(node.attestations) == 1, "the same checkpoint must not be re-signed on every poll"

    node.checkpoint = {"height": 4, "block_hash": "cd" * 32}
    now["ms"] += int(miner.config.finality_interval_seconds * 1000)
    miner._attest_finality()
    assert len(node.attestations) == 2
    assert node.attestations[1].height == 4


def test_the_finality_checkpoint_is_read_once_an_interval(protocol_accounts: Any) -> None:
    """The node's costliest read is not made on every relay poll.

    ``GET /v1/finality`` walks the epoch boundaries: measured on the deployed
    testnet node at 1.9 s a call, against 0.1 s for a relay session. Six miners
    at two polls a second asked for it twelve times a second, the node saturated,
    and the queue that built up was charged to a sudden-death clock by seats that
    were only waiting for their own turn. The poll cadence therefore no longer
    sets the cadence of the checkpoint read.
    """
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    now = {"ms": 0}
    node = _StubNode(checkpoint={"height": 3, "block_hash": "ab" * 32})
    miner = _miner(
        protocol_accounts,
        _StubRelay(_view(alice.address, bob.address)),
        clock=lambda: now["ms"],
        node=node,
    )
    interval_ms = int(miner.config.finality_interval_seconds * 1000)
    assert interval_ms == 15_000

    for _ in range(20):  # twenty polls inside one interval
        now["ms"] += 500
        miner.run_once()
    assert node.finality_queries == 1
    assert len(node.attestations) == 1

    now["ms"] += interval_ms
    miner.run_once()
    assert node.finality_queries == 2

    # A read that failed is retried at that cadence too: a node that is already
    # struggling is not hammered every half second by a miner whose poll failed.
    busy = _StubNode(finality_error="node is busy")
    failing = _miner(
        protocol_accounts,
        _StubRelay(_view(alice.address, bob.address)),
        clock=lambda: now["ms"],
        node=busy,
    )
    failing.run_once()
    now["ms"] += 500
    failing.run_once()
    assert busy.finality_queries == 1
    assert "finality: node is busy" in failing.refusals


def test_a_zero_interval_reads_the_checkpoint_on_every_poll(protocol_accounts: Any) -> None:
    """``0`` is the pre-throttle behaviour, for a node that is cheap to ask."""
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    node = _StubNode(checkpoint={"height": 3, "block_hash": "ab" * 32})
    relay = _StubRelay(_view(alice.address, bob.address))
    miner = EngineMiner(
        MinerConfig(
            params=DEVNET,
            keypair=alice.keypair,
            finality_interval_seconds=0.0,
            chain_interval_seconds=0.0,
        ),
        engine=ScriptedEngine([]),
        relay=relay,  # type: ignore[arg-type]
        node=node,  # type: ignore[arg-type]
        clock_ms=lambda: 0,
    )

    miner.run_once()
    miner.run_once()

    assert node.finality_queries == 2


def test_a_proof_announced_before_its_epoch_ends_is_retried(protocol_accounts: Any) -> None:
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address))
    node = _StubNode(
        error=(
            "proof references epoch 3, which ends at height 19; settlement starts at height "
            "20 and the next block is 19"
        )
    )
    miner = _miner(protocol_accounts, relay, node=node)
    proof = _proof()
    assert not miner._announce_proof(proof)
    assert list(miner.pending_proofs) == [proof.proof_id]
    assert miner.refusals == []

    node.error = None
    tick = miner.run_once()
    assert node.accepted == [proof.proof_id]
    assert tick.proofs == (proof.proof_id,)
    assert miner.pending_proofs == {}


def test_a_proof_past_its_claim_window_is_dropped(protocol_accounts: Any) -> None:
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address))
    node = _StubNode(error="win from height 19 is older than the 16-block claim window")
    miner = _miner(protocol_accounts, relay, node=node)
    proof = _proof()
    assert not miner._announce_proof(proof)
    assert miner.pending_proofs == {}
    assert miner._flush_proofs() == []


def test_a_proof_the_node_already_holds_is_not_retried(protocol_accounts: Any) -> None:
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address))
    node = _StubNode(error="game already has a pending proof")
    miner = _miner(protocol_accounts, relay, node=node)
    proof = _proof()
    assert miner._announce_proof(proof)
    assert miner.pending_proofs == {}
    assert miner._flush_proofs() == []


def test_a_closed_match_is_followed_up_by_id_when_the_relay_lists_only_open(
    protocol_accounts: Any,
) -> None:
    """The open-match filter must not hide a game that just finished.

    The relay's filtered list omits finished sessions, so the miner asks for
    those by id once they disappear; otherwise it would never co-sign the
    result, build the proof or see the flag of the last game in an epoch.
    """
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    result = GameResult(
        network=DEVNET.network_id,
        match_id=MATCH_ID,
        move_commitment="00" * 32,
        game_hash="ef" * 32,
        result="0-1",
        termination="time_forfeit",
        plies=len(OPENING) + 1,
        result_signatures={},
    )
    relay = _StubRelay(_view(alice.address, bob.address), filter_open=True)
    miner = _miner(protocol_accounts, relay)
    assert miner.run_once().joined == (MATCH_ID,)
    relay.view = relay.view.model_copy(
        update={"status": "finished", "san_moves": (*OPENING, "Nf3"), "result": result}
    )

    tick = miner.run_once()

    assert relay.status_queries[-1] == ("pending", "active")
    assert tick.observed == 1
    assert miner.matches[MATCH_ID].finished


def test_a_flagged_loss_is_recorded_without_signing_anything(protocol_accounts: Any) -> None:
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    result = GameResult(
        network=DEVNET.network_id,
        match_id=MATCH_ID,
        move_commitment="00" * 32,
        game_hash="ef" * 32,
        result="0-1",
        termination="time_forfeit",
        plies=len(OPENING) + 1,
        result_signatures={},
    )
    relay = _StubRelay(_view(alice.address, bob.address))
    miner = _miner(protocol_accounts, relay)
    miner.run_once()  # join
    relay.view = relay.view.model_copy(
        update={"status": "finished", "san_moves": (*OPENING, "Nf3"), "result": result}
    )
    tick = miner.run_once()
    assert tick.claims == ()
    assert tick.results == ()
    assert miner.matches[MATCH_ID].finished
    assert miner.claims == {}
    assert any("lost on time" in reason for reason in miner.refusals)
    assert [call for call in relay.calls if call[0] == "result"] == []


def test_close_releases_the_transports(protocol_accounts: Any) -> None:
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address))
    miner = _miner(protocol_accounts, relay)
    miner.close()
    assert relay.closed


@dataclass
class _StubPipeline:
    """A pipeline whose submissions and failures the test scripts."""

    actions: tuple[PipelineAction, ...] = ()
    fail: str | None = None
    steps: int = 0

    def step(self) -> tuple[PipelineAction, ...]:
        self.steps += 1
        if self.fail is not None:
            raise EpochPipelineError(self.fail)
        return self.actions


def _pipeline_action(kind: str = "availability", epoch: int = 5) -> PipelineAction:
    return PipelineAction(kind=kind, epoch=epoch, nonce=0, txid="ab" * 32)


def test_the_pipeline_needs_a_node_and_availability_needs_a_secret(protocol_accounts: Any) -> None:
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address))
    secret = MinerConfig(params=DEVNET, keypair=alice.keypair, nonce_secret=SECRET)
    no_secret = MinerConfig(params=DEVNET, keypair=alice.keypair)

    with_node = EngineMiner(
        secret,
        engine=ScriptedEngine([]),
        relay=relay,  # type: ignore[arg-type]
        node=NodeClient("http://127.0.0.1:1"),
        clock_ms=lambda: 0,
    )
    without_node = EngineMiner(
        secret,
        engine=ScriptedEngine([]),
        relay=relay,  # type: ignore[arg-type]
        clock_ms=lambda: 0,
    )
    unconfigured = EngineMiner(
        no_secret,
        engine=ScriptedEngine([]),
        relay=relay,  # type: ignore[arg-type]
        node=NodeClient("http://127.0.0.1:1"),
        clock_ms=lambda: 0,
    )

    assert with_node.pipeline is not None
    assert with_node.pipeline.address == alice.address
    assert with_node.pipeline.max_games == secret.max_games_per_epoch
    assert with_node.pipeline.nonce_secret == SECRET
    assert without_node.pipeline is None
    # A node is enough for timeout claims; only availability needs the secret.
    assert unconfigured.pipeline is not None
    assert unconfigured.pipeline.nonce_secret is None
    with_node.close()
    without_node.close()
    unconfigured.close()


def test_a_tick_reports_the_pipeline_actions(protocol_accounts: Any) -> None:
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address))
    action = _pipeline_action()
    pipeline = _StubPipeline(actions=(action,))
    miner = EngineMiner(
        MinerConfig(params=DEVNET, keypair=alice.keypair),
        engine=ScriptedEngine([]),
        relay=relay,  # type: ignore[arg-type]
        clock_ms=lambda: 0,
        pipeline=pipeline,  # type: ignore[arg-type]
    )

    tick = miner.run_once()

    assert tick.pipeline == (action,)
    assert pipeline.steps == 1
    # The pipeline runs before the relay poll, so the block that carries the
    # transaction can also carry whatever the poll produces.
    assert tick.observed == 1


def test_the_chain_step_runs_on_its_own_cadence(protocol_accounts: Any) -> None:
    """The availability step, claim checks and proof retries are not per-tick work.

    Each of them reads or writes the node, and the node's chain reads are seconds
    each while the relay poll is a tenth of a second. Running them on every poll
    made the miner's tick period the node's latency, and a sudden-death clock set
    to ten minutes flagged a seat that had spent none of it.
    """
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    now = {"ms": 0}
    action = _pipeline_action()
    pipeline = _StubPipeline(actions=(action,))
    miner = EngineMiner(
        MinerConfig(params=DEVNET, keypair=alice.keypair),
        engine=ScriptedEngine([]),
        relay=_StubRelay(_view(alice.address, bob.address)),  # type: ignore[arg-type]
        clock_ms=lambda: now["ms"],
        pipeline=pipeline,  # type: ignore[arg-type]
    )
    interval_ms = int(miner.config.chain_interval_seconds * 1000)
    assert interval_ms == 5_000

    first = miner.run_once()
    assert first.pipeline == (action,)
    assert pipeline.steps == 1

    for _ in range(9):  # nine more polls inside the interval
        now["ms"] += 500
        quiet = miner.run_once()
        assert quiet.pipeline == ()
    assert pipeline.steps == 1

    now["ms"] += interval_ms
    miner.run_once()
    assert pipeline.steps == 2


def test_a_pipeline_failure_is_recorded_as_a_refusal(protocol_accounts: Any) -> None:
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address))
    miner = EngineMiner(
        MinerConfig(params=DEVNET, keypair=alice.keypair),
        engine=ScriptedEngine([]),
        relay=relay,  # type: ignore[arg-type]
        clock_ms=lambda: 0,
        pipeline=_StubPipeline(fail="not registered on devnet"),  # type: ignore[arg-type]
    )

    tick = miner.run_once()

    assert tick.pipeline == ()
    assert any("epoch pipeline: not registered" in reason for reason in tick.refusals)
    assert tick.observed == 1


def test_a_relay_outage_keeps_what_the_pipeline_submitted(protocol_accounts: Any) -> None:
    alice = protocol_accounts["alice"]
    relay = _StubRelay(_view(alice.address, "sccp1peerpeerpeer"), fail="connection refused")
    action = _pipeline_action("reveal", 4)
    miner = EngineMiner(
        MinerConfig(params=DEVNET, keypair=alice.keypair),
        engine=ScriptedEngine([]),
        relay=relay,  # type: ignore[arg-type]
        clock_ms=lambda: 0,
        pipeline=_StubPipeline(actions=(action,)),  # type: ignore[arg-type]
    )

    tick = miner.run_once()

    assert tick.observed == 0
    assert tick.pipeline == (action,)
    assert any("relay unavailable" in reason for reason in tick.refusals)


def test_a_follow_up_that_is_not_answered_is_backed_off(protocol_accounts: Any) -> None:
    """A follow-up that times out is retried after a doubling wait, not per tick.

    The relay answering the filtered listing but not one id is a different
    failure from a 404: the match may still be ours to co-sign, so the miner
    asks again -- after a wait, because asking on every tick about every known
    id is what froze the guest on 2026-12-27 (13 366 requests a minute).
    """
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address), filter_open=True)
    now = {"ms": 0}
    miner = _miner(protocol_accounts, relay, clock=lambda: now["ms"])
    assert miner.run_once().joined == (MATCH_ID,)
    relay.follow_ups.clear()
    relay.view = relay.view.model_copy(update={"status": "finished"})
    relay.match_error = RelayUnavailable("cannot reach http://relay/v1/matches: timed out")

    first = miner.run_once()
    assert relay.follow_ups == [MATCH_ID]
    assert any("did not answer" in reason for reason in first.refusals)
    assert miner.matches[MATCH_ID].refused is False, "a timeout is not a refusal"

    for _ in range(5):
        miner.run_once()
    assert relay.follow_ups == [MATCH_ID], "no request inside the wait"

    wait_ms = int(FOLLOW_UP_BACKOFF_SECONDS * 1000)
    now["ms"] += wait_ms - 1
    miner.run_once()
    assert relay.follow_ups == [MATCH_ID]
    now["ms"] += 1
    miner.run_once()
    assert relay.follow_ups == [MATCH_ID, MATCH_ID]

    # The second failure doubles the wait: 5 s is no longer enough.
    now["ms"] += wait_ms
    miner.run_once()
    assert relay.follow_ups == [MATCH_ID, MATCH_ID]
    now["ms"] += wait_ms
    miner.run_once()
    assert relay.follow_ups == [MATCH_ID, MATCH_ID, MATCH_ID]
    assert miner.matches[MATCH_ID].refused is False


def test_a_follow_up_refused_with_404_is_never_asked_again(protocol_accounts: Any) -> None:
    """The relay pruned the session, so the match is closed and refused once.

    The relay keeps only ``CLOSED_SESSION_HISTORY`` closed sessions; the ids it
    forgets answer 404 for ever. Re-asking on every tick is what turned a few
    hundred pruned sessions into a flood on 2026-12-27.
    """
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address), filter_open=True)
    now = {"ms": 0}
    miner = _miner(protocol_accounts, relay, clock=lambda: now["ms"])
    assert miner.run_once().joined == (MATCH_ID,)
    relay.follow_ups.clear()
    relay.view = relay.view.model_copy(update={"status": "finished"})
    # No "404" anywhere in the message: the miner keys off the error's type.
    relay.match_error = RelayNotFound(f"the relay has no match {MATCH_ID}")

    first = miner.run_once()
    assert relay.follow_ups == [MATCH_ID]
    assert miner.matches[MATCH_ID].refused
    assert any(MATCH_ID in reason for reason in first.refusals)

    for _ in range(5):
        now["ms"] += 60_000
        tick = miner.run_once()
        assert tick.refusals == ()
    assert relay.follow_ups == [MATCH_ID], "a refused match must not be followed up again"


def test_a_proof_the_node_keeps_refusing_is_backed_off(protocol_accounts: Any) -> None:
    """An early proof is queued, but a refusal that never clears is not hammered.

    The node's refusal names the height the proof becomes usable at, and the
    miner used to re-POST every queued proof on every chain interval for ever,
    with the node answering 400 each time and nothing logged about it. The proof
    stays queued -- the epoch still has to close -- but the wait between attempts
    doubles and the refusal is reported once.
    """
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address))
    node = _StubNode(
        error=(
            "proof references epoch 3, which ends at height 19; settlement starts at height "
            "20 and the next block is 19"
        )
    )
    now = {"ms": 0}
    miner = _miner(protocol_accounts, relay, clock=lambda: now["ms"], node=node)
    proof = _proof()

    for _ in range(PROOF_RETRY_ATTEMPTS):
        assert not miner._announce_proof(proof)
    assert node.attempts == [proof.proof_id] * PROOF_RETRY_ATTEMPTS
    assert list(miner.pending_proofs) == [proof.proof_id]
    assert sum("keeps refusing" in reason for reason in miner.refusals) == 1

    interval_ms = int(CHAIN_INTERVAL_SECONDS * 1000)
    assert not miner._announce_proof(proof)
    assert len(node.attempts) == PROOF_RETRY_ATTEMPTS, "no request inside the wait"
    now["ms"] += 2 * interval_ms
    assert not miner._announce_proof(proof)
    assert len(node.attempts) == PROOF_RETRY_ATTEMPTS + 1
    assert sum("keeps refusing" in reason for reason in miner.refusals) == 1

    # The wait doubled, so one interval is not enough this time.
    now["ms"] += interval_ms
    assert not miner._announce_proof(proof)
    assert len(node.attempts) == PROOF_RETRY_ATTEMPTS + 1
    now["ms"] += 3 * interval_ms
    assert not miner._announce_proof(proof)
    assert len(node.attempts) == PROOF_RETRY_ATTEMPTS + 2

    # Once the chain reaches the settlement height the proof goes in as usual.
    node.error = None
    now["ms"] += 100 * interval_ms
    assert miner._announce_proof(proof)
    assert miner.pending_proofs == {}
    assert miner._proof_retry == {}


def test_a_pruned_transcript_is_refused_instead_of_asked_for_again(
    protocol_accounts: Any,
) -> None:
    """A transcript the relay has forgotten cannot become a proof; say so once.

    Both seats have to have co-signed before a transcript exists, so a finished
    match can outlive its session. A 404 is then final, and it used to surface
    as an ordinary relay failure -- the same id, every tick, for hours.
    """
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    relay = _StubRelay(_view(alice.address, bob.address))
    miner = _miner(protocol_accounts, relay)
    assert miner.run_once().joined == (MATCH_ID,)
    state = miner.matches[MATCH_ID]
    relay.transcript_error = RelayNotFound(f"GET /v1/matches/{MATCH_ID}/transcript -> 404")

    with pytest.raises(MinerError, match="pruned"):
        miner._transcript(state)

    assert state.refused
