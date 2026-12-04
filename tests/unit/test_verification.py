"""Offline win-proof verification and tamper resistance (PROTOCOL.md section 9)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from sccp.chess.openings import books_from_document
from sccp.config import TESTNET
from sccp.errors import ProofVerificationError
from sccp.protocol.models import GameResult, TimeControl
from sccp.protocol.pairing import RosterEntry, pair
from sccp.protocol.transcript import sign_result
from sccp.protocol.verification import (
    ProofFailure,
    context_from_document,
    verify_win_proof,
)
from sccp.serialization import Domain, domain_hex


def _expect_failure(proof, context, reason: ProofFailure, message: str | None = None) -> None:
    with pytest.raises(ProofVerificationError) as caught:
        verify_win_proof(proof, context)
    assert caught.value.reason is reason, str(caught.value)
    if message is not None:
        assert message in str(caught.value), str(caught.value)


def test_happy_path_returns_the_replayed_game(signed_match) -> None:
    verified = verify_win_proof(signed_match.proof, signed_match.context)
    assert verified.proof == signed_match.proof
    assert verified.parsed.game_hash == signed_match.proof.game_hash
    assert verified.parsed.plies == signed_match.proof.plies


def test_book_is_optional(signed_match) -> None:
    context = replace(signed_match.context, book=None)
    assert verify_win_proof(signed_match.proof, context).proof.proof_id


def test_wrong_network_fails(signed_match) -> None:
    context = replace(signed_match.context, params=TESTNET)
    _expect_failure(signed_match.proof, context, ProofFailure.NETWORK)


def test_tampered_beacon_fails(signed_match) -> None:
    beacon = signed_match.beacon.model_copy(update={"hash": "00" * 32})
    context = replace(signed_match.context, beacon=beacon)
    _expect_failure(signed_match.proof, context, ProofFailure.BEACON)


def test_beacon_epoch_mismatch_fails(signed_match) -> None:
    beacon = signed_match.beacon.model_copy(update={"epoch": 4})
    context = replace(signed_match.context, beacon=beacon)
    _expect_failure(signed_match.proof, context, ProofFailure.BEACON)


def test_swapped_colours_fail(signed_match) -> None:
    certificate = signed_match.proof.certificate
    swapped = certificate.model_copy(
        update={"white": certificate.black, "black": certificate.white}
    )
    proof = signed_match.proof.model_copy(
        update={
            "certificate": swapped,
            "winner": certificate.black,
            "loser": certificate.white,
            "winner_seat": "black",
        }
    )
    _expect_failure(proof, signed_match.context, ProofFailure.CERTIFICATE)


def test_non_fixed_time_control_fails(signed_match) -> None:
    certificate = signed_match.proof.certificate.model_copy(
        update={"time_control": TimeControl(initial_ms=60_000, increment_ms=0)}
    )
    proof = signed_match.proof.model_copy(update={"certificate": certificate})
    _expect_failure(proof, signed_match.context, ProofFailure.CERTIFICATE)


def test_changed_opening_fails(signed_match) -> None:
    opening = signed_match.proof.opening.model_copy(update={"moves": ("e4",)})
    certificate = signed_match.proof.certificate.model_copy(update={"opening": opening})
    proof = signed_match.proof.model_copy(update={"opening": opening, "certificate": certificate})
    _expect_failure(proof, signed_match.context, ProofFailure.OPENING)


def test_wrong_book_line_fails(signed_match) -> None:
    books = books_from_document(
        {
            "format": 1,
            "books": {
                signed_match.params.book_version: {
                    "lines": [{"name": "Different", "moves": ["d4", "d5"]}]
                }
            },
        }
    )
    context = replace(signed_match.context, book=books[signed_match.params.book_version])
    _expect_failure(signed_match.proof, context, ProofFailure.OPENING)


def test_swapped_result_fails(signed_match) -> None:
    certificate = signed_match.proof.certificate
    proof = signed_match.proof.model_copy(
        update={
            "result": "0-1",
            "winner": certificate.black,
            "loser": certificate.white,
            "winner_seat": "black",
        }
    )
    _expect_failure(proof, signed_match.context, ProofFailure.SIGNATURE)


def test_round_outside_the_epoch_fails(signed_match) -> None:
    certificate = signed_match.proof.certificate.model_copy(update={"round": 99})
    proof = signed_match.proof.model_copy(update={"round": 99, "certificate": certificate})
    _expect_failure(proof, signed_match.context, ProofFailure.CERTIFICATE)


def test_missing_roster_seat_fails(signed_match) -> None:
    only_white = {
        signed_match.certificate.white: signed_match.roster[signed_match.certificate.white]
    }
    context = replace(signed_match.context, roster=only_white)
    _expect_failure(signed_match.proof, context, ProofFailure.ROSTER)


def test_recomputed_game_hash_mismatch_fails(signed_match) -> None:
    certificate = signed_match.proof.certificate
    bad_hash = "00" * 32
    forged = GameResult(
        network=signed_match.proof.network,
        match_id=signed_match.proof.match_id,
        game_hash=bad_hash,
        move_commitment=signed_match.proof.move_commitment,
        result=signed_match.proof.result,
        termination=signed_match.proof.termination,
        plies=signed_match.proof.plies,
    )
    for seat in ("white", "black"):
        address = certificate.white if seat == "white" else certificate.black
        account = next(item for item in signed_match.accounts.values() if item.address == address)
        forged = sign_result(forged, certificate, seat, account.keypair)
    proof = signed_match.proof.model_copy(
        update={
            "game_hash": bad_hash,
            "result_signatures": forged.result_signatures,
            "proof_id": domain_hex(
                Domain.PROOF,
                {
                    "game_hash": bad_hash,
                    "match_id": signed_match.proof.match_id,
                    "winner": signed_match.proof.winner,
                },
            ),
        }
    )
    _expect_failure(proof, signed_match.context, ProofFailure.GAME_HASH)


def test_timeout_claim_id_is_only_valid_for_a_time_forfeit(signed_match) -> None:
    proof = signed_match.proof.model_copy(update={"timeout_claim_id": "00" * 32})
    _expect_failure(proof, signed_match.context, ProofFailure.RESULT)


def _context_document(signed_match) -> dict[str, object]:
    return {
        "network": signed_match.params.network_id,
        "beacon": signed_match.beacon.model_dump(mode="json"),
        "roster": {
            address: {"public_key": signed_match.public_keys[address], "max_games": 3}
            for address in signed_match.roster
        },
        "availability": {
            availability.miner: availability.commitment
            for availability in signed_match.availability.values()
        },
        "quotas": {address: 3 for address in signed_match.roster},
        "seen_game_hashes": [],
        "seen_proof_ids": [],
    }


def test_context_document_round_trips(signed_match) -> None:
    context = context_from_document(
        _context_document(signed_match),
        params=signed_match.params,
        book=signed_match.book,
    )
    assert verify_win_proof(signed_match.proof, context).proof.proof_id
    assert context.availability is not None
    assert context.quotas is not None


def test_context_document_carries_the_variant_registry(signed_match) -> None:
    """A document that lists the chain's variants is verified against them (D-04).

    ``NetworkParams`` only holds the built-ins. A chain-registered token keeps its
    ``min_plies``, ``ruleset`` and ``start_fen`` in the ledger's registry, so an
    offline context that cannot carry them can verify a token proof only by
    accident.
    """
    document = _context_document(signed_match)
    registry = {
        variant.name: variant.model_dump(mode="json") for variant in signed_match.params.variants
    }
    document["variants"] = registry
    context = context_from_document(document, params=signed_match.params, book=signed_match.book)
    assert context.variants is not None
    assert set(context.variants) == set(registry)
    assert verify_win_proof(signed_match.proof, context).proof.proof_id


def test_a_registry_without_the_proofs_variant_is_a_context_error(signed_match) -> None:
    """A supplied registry that omits the variant is a gap, not a verdict (D-04).

    Falling back to ``params.variant(name)`` here is what silently checked token
    proofs against built-in parameters.
    """
    document = _context_document(signed_match)
    document["variants"] = {
        variant.name: variant.model_dump(mode="json")
        for variant in signed_match.params.variants
        if variant.name != signed_match.proof.variant
    }
    context = context_from_document(document, params=signed_match.params, book=signed_match.book)
    _expect_failure(
        signed_match.proof,
        context,
        ProofFailure.CONTEXT,
        signed_match.proof.variant,
    )


def test_context_document_defaults_to_the_network_book(signed_match) -> None:
    document = _context_document(signed_match)
    document.pop("quotas")
    context = context_from_document(document, params=signed_match.params)
    assert context.book is not None
    assert context.quotas is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda document: document.clear(),
        lambda document: document.pop("network"),
        lambda document: document.update(network="nope"),
        lambda document: document.update(beacon={}),
        lambda document: document.update(roster={}),
        lambda document: document["roster"].update({"sccpt1bad": {"public_key": "00"}}),
        lambda document: document.update(quotas={"sccpt1bad": True}),
        lambda document: document.update(seen_game_hashes=["00"]),
        lambda document: document.update(seen_proof_ids=["zz" * 32]),
        lambda document: document.update(availability={"sccpt1bad": "00"}),
        lambda document: document.update(variants=[]),
        lambda document: document.update(variants={"standard": []}),
        lambda document: document.update(variants={"standard": {"name": "other"}}),
        lambda document: document.update(variants={"standard": {"name": "standard"}}),
    ],
)
def test_context_document_rejects_malformed_inputs(signed_match, mutate) -> None:
    document = _context_document(signed_match)
    mutate(document)
    with pytest.raises(ProofVerificationError) as caught:
        context_from_document(document, params=signed_match.params, book=signed_match.book)
    assert caught.value.reason is ProofFailure.CONTEXT


def test_context_document_rejects_a_network_mismatch(signed_match) -> None:
    with pytest.raises(ProofVerificationError) as caught:
        context_from_document(
            _context_document(signed_match),
            params=TESTNET,
            book=signed_match.book,
        )
    assert caught.value.reason is ProofFailure.CONTEXT


def test_context_roster_members_become_pairing_entries(signed_match) -> None:
    context = context_from_document(
        _context_document(signed_match),
        params=signed_match.params,
        book=signed_match.book,
    )
    for address, entry in context.roster.items():
        assert isinstance(entry, RosterEntry)
        assert entry.address == address
        assert context.public_keys[address] == signed_match.public_keys[address]


def _three_seat_roster(
    protocol_accounts, *, recent: tuple[str, str] | None = None
) -> dict[str, RosterEntry]:
    """Alice, Bob and Carol, three games each, with one recent game marked.

    ``recent`` is the pair the hint says may not meet, written on both seats the
    way ``State.open_epoch`` writes it from the chain's own counters.
    """
    return {
        account.address: RosterEntry(
            address=account.address,
            max_games=3,
            recent_opponents=(
                (recent[1],) if recent is not None and account.address == recent[0] else ()
            ),
        )
        for account in protocol_accounts.values()
    }


def test_a_cooldown_hint_the_verifier_cannot_see_is_refused(
    protocol_params,
    protocol_accounts,
    protocol_availability,
    protocol_book,
    protocol_beacon,
    protocol_public_keys,
    signed_match_builder,
) -> None:
    """A pairing needs the hint on the roster, because the verifier re-pairs.

    The relay steers a pair away from a rematch by reading ``recent_opponents``
    off the epoch record. Consensus recomputes the pairing from the roster the
    verifier is handed, so a verifier that does not see the hint recomputes the
    rematch and refuses the game the relay legally played. That is the contract
    ``State.open_epoch`` (the hint exists on chain) and ``chain/block.py:
    _proof_context`` (the hint travels) keep, and what this test pins.
    """
    params = protocol_params.model_copy(update={"opponent_cooldown": 3})
    availability = {item.miner: item.commitment for item in protocol_availability.values()}
    plain = _three_seat_roster(protocol_accounts)
    paired = pair(
        list(plain.values()),
        bytes.fromhex(protocol_beacon.hash),
        network=params.network_id,
        epoch=protocol_beacon.epoch,
        round_number=0,
        rounds_per_epoch=params.rounds_per_epoch,
    )
    assert len(paired) == 1, "three seats pair exactly once"
    rematch = (paired[0].white, paired[0].black)
    hinted = _three_seat_roster(protocol_accounts, recent=rematch)

    match = signed_match_builder(
        params=params,
        certificate_accounts=protocol_accounts,
        book=protocol_book,
        beacon=protocol_beacon,
        roster=hinted,
        public_keys=protocol_public_keys,
        availability=availability,
        opponent_cooldown=3,
    )

    assert {match.matchup.white, match.matchup.black} != set(rematch), "the hint steered the pair"
    verified = verify_win_proof(match.proof, match.context)
    assert verified.proof.proof_id == match.proof.proof_id
    _expect_failure(match.proof, replace(match.context, roster=plain), ProofFailure.PAIRING)


def test_a_rematch_the_window_cannot_avoid_still_verifies(
    protocol_params,
    protocol_accounts,
    protocol_availability,
    protocol_book,
    protocol_beacon,
    protocol_public_keys,
    signed_match_builder,
) -> None:
    """Two seats that played each other, and no third seat to swap in, settle.

    The hint lists the opponent and the round has no alternative, so ``pair()``
    emits the rematch and the proof carries it. A hard rule against the hint --
    rather than the derived pairing -- would refuse this game forever, which is
    the same reward loss by another route: the two-seat roster is what a young
    network and a --on-chain demo both run.
    """
    params = protocol_params.model_copy(update={"opponent_cooldown": 4})
    availability = {item.miner: item.commitment for item in protocol_availability.values()}
    alice, bob = protocol_accounts["alice"], protocol_accounts["bob"]
    roster = {
        alice.address: RosterEntry(
            address=alice.address, max_games=3, recent_opponents=(bob.address,)
        ),
        bob.address: RosterEntry(
            address=bob.address, max_games=3, recent_opponents=(alice.address,)
        ),
    }

    match = signed_match_builder(
        params=params,
        certificate_accounts=protocol_accounts,
        book=protocol_book,
        beacon=protocol_beacon,
        roster=roster,
        public_keys=protocol_public_keys,
        availability=availability,
        opponent_cooldown=4,
    )
    assert {match.matchup.white, match.matchup.black} == {alice.address, bob.address}

    verified = verify_win_proof(match.proof, match.context)
    assert verified.proof.proof_id == match.proof.proof_id


def test_a_rematch_the_hint_steers_away_from_names_the_cooldown(
    protocol_params,
    protocol_accounts,
    protocol_availability,
    protocol_book,
    protocol_beacon,
    protocol_public_keys,
    signed_match_builder,
) -> None:
    """A relay that ignores the hint is refused, and told it was the cooldown.

    The proof here is the one a relay produces from the roster *without* the
    window -- the rematch. The chain reads the hinted roster, so the round it
    derives is a different pair, and the refusal has to name the cooldown: that
    is the rule that moved the pair, not the roster, the beacon or the quotas.
    """
    params = protocol_params.model_copy(update={"opponent_cooldown": 3})
    availability = {item.miner: item.commitment for item in protocol_availability.values()}
    plain = _three_seat_roster(protocol_accounts)
    paired = pair(
        list(plain.values()),
        bytes.fromhex(protocol_beacon.hash),
        network=params.network_id,
        epoch=protocol_beacon.epoch,
        round_number=0,
        rounds_per_epoch=params.rounds_per_epoch,
    )
    assert len(paired) == 1, "three seats pair exactly once"
    rematch = (paired[0].white, paired[0].black)
    hinted = _three_seat_roster(protocol_accounts, recent=rematch)

    match = signed_match_builder(
        params=params,
        certificate_accounts=protocol_accounts,
        book=protocol_book,
        beacon=protocol_beacon,
        roster=plain,
        public_keys=protocol_public_keys,
        availability=availability,
        opponent_cooldown=3,
    )
    assert {match.matchup.white, match.matchup.black} == set(rematch), "the unsteered pair"

    _expect_failure(
        match.proof,
        replace(match.context, roster=hinted),
        ProofFailure.PAIRING,
        "opponent cooldown",
    )
