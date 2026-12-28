"""Offline win-proof verification and tamper resistance (PROTOCOL.md section 9)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from sccp.chain.genesis import zero_address
from sccp.chess.openings import books_from_document
from sccp.config import TESTNET
from sccp.errors import OpeningBookError, ProofVerificationError
from sccp.protocol.models import GameResult, TimeControl
from sccp.protocol.pairing import RosterEntry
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


def test_a_commented_transcript_fails(signed_match) -> None:
    """A comment is unhashed padding, and no longer a valid PGN at all.

    Nothing in ``game_hash``, the certificate or the result signatures covers a
    PGN comment: this proof replays to the same game and verifies every signature.
    The validator refuses the comment outright, so a proof cannot carry arbitrary
    text -- notes, a link, a message -- under a 785-byte game at any size.
    """
    proof = signed_match.proof
    padded = proof.model_copy(
        update={"pgn": proof.pgn.replace("1. ", "{ padding that no hash covers } 1. ", 1)}
    )
    assert padded.pgn != proof.pgn
    assert padded.game_hash == proof.game_hash
    _expect_failure(padded, signed_match.context, ProofFailure.PGN, "comments are not allowed")


def test_a_reformatted_header_block_fails(signed_match) -> None:
    """Header order is padding too, not presentation."""
    proof = signed_match.proof
    original = '[Site "?"]\n[Date "????.??.??"]'
    swapped = '[Date "????.??.??"]\n[Site "?"]'
    assert original in proof.pgn
    shuffled = proof.model_copy(update={"pgn": proof.pgn.replace(original, swapped, 1)})
    assert shuffled.pgn != proof.pgn
    _expect_failure(
        shuffled, signed_match.context, ProofFailure.PGN, "not the canonical transcript"
    )


def test_an_annotated_transcript_fails(signed_match) -> None:
    """NAG glyphs (``$1``) are neither in the canonical render nor in the grammar."""
    proof = signed_match.proof
    annotated = proof.model_copy(update={"pgn": proof.pgn.replace("e4 e5", "e4 $1 e5", 1)})
    assert annotated.pgn != proof.pgn
    _expect_failure(
        annotated, signed_match.context, ProofFailure.PGN, "annotations are not allowed"
    )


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

    ``NetworkParams`` holds standard chess and nothing else. A custom token keeps
    its ``min_plies``, ``ruleset`` and ``start_fen`` in the ledger's registry, so
    an offline context that cannot carry them can verify a token proof only by
    accident.
    """
    document = _context_document(signed_match)
    standard = signed_match.params.standard_variant
    registry = {standard.name: standard.model_dump(mode="json")}
    document["variants"] = registry
    context = context_from_document(document, params=signed_match.params, book=signed_match.book)
    assert context.variants is not None
    assert set(context.variants) == set(registry)
    assert verify_win_proof(signed_match.proof, context).proof.proof_id


def test_a_registry_without_the_proofs_variant_is_a_context_error(signed_match) -> None:
    """A supplied registry that omits the variant is a gap, not a verdict (D-04).

    Falling back to ``params.variant(name)`` here is what silently checked a
    proof against parameters the document did not carry.
    """
    document = _context_document(signed_match)
    assert signed_match.proof.variant == signed_match.params.standard_variant.name
    document["variants"] = {}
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


def test_certificate_network_must_match_the_proof(signed_match) -> None:
    """A certificate signed for another network is not this network's game.

    The proof's own ``network`` is checked first; this is the second half of the
    same binding, because a prover that edits only the outer field would
    otherwise carry a certificate for a chain with different rules.
    """
    certificate = signed_match.proof.certificate.model_copy(update={"network": "testnet"})
    proof = signed_match.proof.model_copy(update={"certificate": certificate})
    _expect_failure(proof, signed_match.context, ProofFailure.NETWORK, "certificate")


def test_beacon_network_must_match_the_proof(signed_match) -> None:
    """The beacon is committed to a network too; a mixed beacon draws nothing."""
    beacon = signed_match.beacon.model_copy(update={"network": "testnet"})
    context = replace(signed_match.context, beacon=beacon)
    _expect_failure(signed_match.proof, context, ProofFailure.NETWORK, "beacon")


def test_an_unknown_variant_without_a_registry_is_a_certificate_error(signed_match) -> None:
    """With no registry to consult, the network's own variant list decides."""
    proof = signed_match.proof.model_copy(update={"variant": "no-such-variant"})
    context = replace(signed_match.context, variants=None)
    _expect_failure(proof, context, ProofFailure.CERTIFICATE, "unknown variant")


def test_certificate_variant_must_match_the_proof(signed_match) -> None:
    certificate = signed_match.proof.certificate.model_copy(update={"variant": "no-such-variant"})
    proof = signed_match.proof.model_copy(update={"certificate": certificate})
    _expect_failure(proof, signed_match.context, ProofFailure.CERTIFICATE)


def test_opening_variant_must_match_the_certificate(signed_match) -> None:
    """The opening names the variant it was selected for, and that must be the proof's."""
    opening = signed_match.proof.opening.model_copy(update={"variant": "no-such-variant"})
    certificate = signed_match.proof.certificate.model_copy(update={"opening": opening})
    proof = signed_match.proof.model_copy(update={"opening": opening, "certificate": certificate})
    _expect_failure(proof, signed_match.context, ProofFailure.OPENING, "opening variant")


@pytest.mark.parametrize("update", [{"round": 9}, {"epoch": 9}, {"match_id": "11" * 32}])
def test_certificate_round_epoch_and_match_id_must_match_the_proof(signed_match, update) -> None:
    certificate = signed_match.proof.certificate.model_copy(update=update)
    proof = signed_match.proof.model_copy(update={"certificate": certificate})
    _expect_failure(proof, signed_match.context, ProofFailure.CERTIFICATE)


def test_certificate_seats_must_be_distinct(signed_match) -> None:
    certificate = signed_match.proof.certificate
    same = certificate.model_copy(update={"black": certificate.white})
    proof = signed_match.proof.model_copy(update={"certificate": same})
    _expect_failure(proof, signed_match.context, ProofFailure.CERTIFICATE, "distinct")


def test_winner_and_loser_must_be_the_certificate_seats(signed_match) -> None:
    outsider = zero_address(signed_match.params)
    proof = signed_match.proof.model_copy(update={"winner": outsider})
    _expect_failure(proof, signed_match.context, ProofFailure.CERTIFICATE, "two seats")


def test_winner_and_loser_must_be_different_seats(signed_match) -> None:
    certificate = signed_match.proof.certificate
    proof = signed_match.proof.model_copy(update={"loser": certificate.white})
    _expect_failure(proof, signed_match.context, ProofFailure.CERTIFICATE, "different seats")


def test_winner_seat_must_agree_with_the_certificate(signed_match) -> None:
    certificate = signed_match.proof.certificate
    other = "black" if signed_match.proof.winner == certificate.white else "white"
    proof = signed_match.proof.model_copy(update={"winner_seat": other})
    _expect_failure(proof, signed_match.context, ProofFailure.CERTIFICATE, "winner sat")


def test_match_id_must_recompute_from_the_certificate_seats(signed_match) -> None:
    """A match id is not a label: it is recomputed from the two seats and the round."""
    forged = "22" * 32
    certificate = signed_match.proof.certificate.model_copy(update={"match_id": forged})
    proof = signed_match.proof.model_copy(update={"match_id": forged, "certificate": certificate})
    _expect_failure(proof, signed_match.context, ProofFailure.CERTIFICATE, "recompute")


def test_proof_opening_must_match_the_certificate(signed_match) -> None:
    opening = signed_match.proof.opening.model_copy(update={"line_id": 7})
    proof = signed_match.proof.model_copy(update={"opening": opening})
    _expect_failure(proof, signed_match.context, ProofFailure.OPENING, "does not match")


def test_a_seat_must_be_registered_for_the_proofs_variant(signed_match) -> None:
    """The roster decides *which* game a seat plays; a mixed pairing is malformed."""
    roster = dict(signed_match.roster)
    seat = signed_match.proof.certificate.white
    roster[seat] = RosterEntry(address=seat, max_games=roster[seat].max_games, variant="other")
    context = replace(signed_match.context, roster=roster)
    _expect_failure(signed_match.proof, context, ProofFailure.ROSTER, "registered for")


def test_a_pairing_the_beacon_does_not_produce_is_refused(signed_match) -> None:
    """An extra roster member changes the schedule, so the certified pair is no longer it."""
    roster = dict(signed_match.roster)
    outsider = zero_address(signed_match.params)
    roster[outsider] = RosterEntry(
        address=outsider, max_games=1, variant=signed_match.proof.variant
    )
    context = replace(signed_match.context, roster=roster)
    _expect_failure(signed_match.proof, context, ProofFailure.PAIRING)


def test_the_winner_seat_must_match_the_replayed_result(signed_match) -> None:
    """``winner_seat`` is a claim about the PGN, not an input to it.

    Flipping the seat while leaving the signed result alone keeps every
    signature valid and every certificate check consistent -- the replay is what
    catches it.
    """
    certificate = signed_match.proof.certificate
    flipped = "black" if signed_match.proof.winner == certificate.white else "white"
    proof = signed_match.proof.model_copy(
        update={
            "winner": certificate.black if flipped == "black" else certificate.white,
            "loser": certificate.white if flipped == "black" else certificate.black,
            "winner_seat": flipped,
        }
    )
    _expect_failure(proof, signed_match.context, ProofFailure.RESULT, "winner seat")


def test_low_ply_must_match_the_replay(signed_match) -> None:
    """``low_ply`` is not in the signed result, so the replay is what binds it."""
    proof = signed_match.proof.model_copy(update={"low_ply": not signed_match.proof.low_ply})
    _expect_failure(proof, signed_match.context, ProofFailure.RESULT, "low_ply")


def test_a_seen_game_hash_is_a_duplicate(signed_match) -> None:
    context = replace(
        signed_match.context, seen_game_hashes=frozenset({signed_match.proof.game_hash})
    )
    _expect_failure(signed_match.proof, context, ProofFailure.DUPLICATE, "already been claimed")


def test_a_seen_proof_id_is_a_duplicate(signed_match) -> None:
    context = replace(signed_match.context, seen_proof_ids=frozenset({signed_match.proof.proof_id}))
    _expect_failure(signed_match.proof, context, ProofFailure.DUPLICATE, "already been submitted")


def test_context_document_rejects_more_malformed_inputs(signed_match) -> None:
    """The remaining shapes a hand-written context file can take.

    Each is a *context* error rather than a verdict on the proof: the verifier
    was told something it cannot interpret, so it must refuse to guess.
    """
    cases: list[dict[str, object]] = [
        {"beacon": []},
        {"roster": {"sccpt1bad": []}},
        {"availability": []},
        {"availability": {"sccpt1bad": 1}},
        {"quotas": []},
        {"quotas": {"sccpt1bad": -1}},
        {"drand_round": True},
        {"drand_round": -1},
    ]
    for case in cases:
        document = _context_document(signed_match)
        document.update(case)
        with pytest.raises(ProofVerificationError) as caught:
            context_from_document(document, params=signed_match.params, book=signed_match.book)
        assert caught.value.reason is ProofFailure.CONTEXT, (case, str(caught.value))


def test_context_document_must_be_an_object(signed_match) -> None:
    with pytest.raises(ProofVerificationError) as caught:
        context_from_document([], params=signed_match.params)  # type: ignore[arg-type]
    assert caught.value.reason is ProofFailure.CONTEXT


def test_context_document_resolves_an_unknown_network_as_a_context_error(signed_match) -> None:
    """With no ``params`` argument the document's own network is looked up."""
    document = _context_document(signed_match)
    document["network"] = "no-such-network"
    with pytest.raises(ProofVerificationError) as caught:
        context_from_document(document)
    assert caught.value.reason is ProofFailure.CONTEXT


def test_a_missing_opening_book_is_a_context_error(signed_match, monkeypatch) -> None:
    """A verifier that cannot load the book must say so, not verify without it."""
    from sccp.protocol import verification

    def refuse(params: object) -> None:
        raise OpeningBookError("no book here")

    monkeypatch.setattr(verification, "book_for", refuse)
    with pytest.raises(ProofVerificationError) as caught:
        context_from_document(_context_document(signed_match), params=signed_match.params)
    assert caught.value.reason is ProofFailure.CONTEXT
    assert "opening book" in str(caught.value)
