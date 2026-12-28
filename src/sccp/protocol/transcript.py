"""Certificates, result attestations and transcript storage (PROTOCOL.md section 8).

A match transcript is self-contained: the certificate commits to identity,
pairing, colours, opening and engine fingerprints; both seats sign it before the
first move; both sign the result afterwards. The game hash stays separate and
covers only moves, result and network.

Nothing in this module trusts the relay. Every signature is checked against a
registered public key and every derived field (address, opening hash, proof id)
is recomputed rather than copied.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Final, cast

import chess
import chess.pgn

from sccp.chess.openings import BEACON_BYTES, OpeningBook, OpeningLine
from sccp.chess.pgn import (
    GameExpectations,
    ParsedGame,
    Termination,
    validate_pgn,
)
from sccp.chess.pgn import (
    GameResult as PgnResult,
)
from sccp.chess.rulesets import (
    VariantRules,
    normalise_token_start_fen,
    opening_line_fits,
    ruleset_for,
)
from sccp.config import STANDARD_VARIANT, NetworkParams, VariantParams
from sccp.crypto.address import encode_address
from sccp.crypto.pq import (
    HybridKeypair,
    HybridPublicKey,
    hybrid_public_key,
    hybrid_sign_domain,
    hybrid_verify_domain,
)
from sccp.errors import ConfigError, KeyEncodingError, TranscriptError
from sccp.protocol.clocks import FIXED_TIME_CONTROL, time_control_tag
from sccp.protocol.commitments import certificate_move_root
from sccp.protocol.models import (
    ClockEvidence,
    Color,
    GameResult,
    MatchCertificate,
    Matchup,
    MoveEvidence,
    OpeningRef,
    ResultValue,
    TerminationValue,
    TimeControl,
    Transcript,
    WinProof,
)
from sccp.serialization import Domain, domain_hex

EVENT_TAG: Final = "sccp match"
SITE_TAG: Final = "?"
DATE_TAG: Final = "????.??.??"
RULES_TAG: Final = "chess"
SEATS: Final[tuple[Color, Color]] = ("white", "black")


def opening_hash(
    book_version: str,
    line_id: int,
    moves: tuple[str, ...] | list[str],
    *,
    start_fen: str = chess.STARTING_FEN,
    variant: str = STANDARD_VARIANT,
) -> str:
    """``H("sccp/v1/opening", {book_version, line_id, moves})`` as hex.

    Non-standard variants add the start FEN and variant name. Standard openings
    keep the exact v1 payload, so existing books and certificates stay valid.
    """
    payload: dict[str, object] = {
        "book_version": book_version,
        "line_id": line_id,
        "moves": list(moves),
    }
    if variant != STANDARD_VARIANT:
        payload["start_fen"] = start_fen
        payload["variant"] = variant
    return domain_hex(Domain.OPENING, payload)


def opening_ref(line: OpeningLine) -> OpeningRef:
    """Turn a loaded book line into the certificate's opening reference."""
    return OpeningRef(
        book_version=line.book_version,
        line_id=line.line_id,
        hash=line.opening_hash,
        moves=line.moves,
    )


def token_opening_ref(
    params: VariantParams,
    beacon: bytes,
    match_id: str,
    *,
    rules: VariantRules | None = None,
) -> OpeningRef | None:
    """Select the opening a token's matches start from.

    A token with a pinned ``start_fen`` and no lines returns that position as a
    fixed ``book_version="none"`` opening, so the relay and every verifier agree
    without consulting the network book. A token with lines uses the book's
    selection rule: ``SHA256(beacon || "opening" || match_id)[:8] % len(lines)``.
    ``None`` means the token has neither and therefore uses the packaged book
    named by ``params.opening_book``.
    """
    if not params.openings and params.start_fen is None:
        return None
    ruleset = rules if rules is not None else ruleset_for(params.ruleset or params.name)
    start_fen = (
        normalise_token_start_fen(ruleset, params.start_fen)
        if params.start_fen is not None
        else ruleset.normalise_start_fen(None)
    )
    if not params.openings:
        return start_opening_ref(params.name, ruleset, start_fen=start_fen)
    if len(beacon) != BEACON_BYTES:
        raise TranscriptError(f"beacon must be {BEACON_BYTES} bytes, got {len(beacon)}")
    if not ruleset.allow_book_moves:
        raise TranscriptError(
            f"token {params.name!r} declares openings, but {ruleset.name} starts "
            "from a position and allows no book moves"
        )
    book = OpeningBook(
        version=params.opening_book,
        lines=tuple(
            OpeningLine(
                book_version=params.opening_book,
                line_id=index,
                name=f"{params.name} line {index}",
                moves=moves,
            )
            for index, moves in enumerate(params.openings)
        ),
    )
    line = book.select(beacon, match_id)
    return OpeningRef(
        book_version=line.book_version,
        line_id=line.line_id,
        hash=opening_hash(
            line.book_version,
            line.line_id,
            line.moves,
            start_fen=start_fen,
            variant=params.name,
        ),
        moves=line.moves,
        start_fen=start_fen,
        variant=params.name,
    )


def _ruleset_for_variant(
    variant: str, variants: Mapping[str, VariantParams] | None = None
) -> VariantRules:
    """Resolve the ruleset a variant name settles under.

    Built-in variants are their own ruleset. A chain-registered token names a
    ruleset explicitly, because consensus must never execute rules supplied by a
    transaction.
    """
    params = (variants or {}).get(variant)
    ruleset = params.ruleset if params is not None else None
    return ruleset_for(ruleset or variant)


def start_opening_ref(
    variant: str,
    rules: VariantRules,
    *,
    start_fen: str | None = None,
) -> OpeningRef:
    """The deterministic no-book start for ``rules`` under a token's name.

    ``start_fen`` pins a token's own position; otherwise the ruleset's fixed
    start is used.
    """
    canonical_start = (
        normalise_token_start_fen(rules, start_fen)
        if start_fen is not None
        else rules.normalise_start_fen(None)
    )
    return OpeningRef(
        book_version="none",
        line_id=0,
        hash=opening_hash("none", 0, (), start_fen=canonical_start, variant=variant),
        moves=(),
        start_fen=canonical_start,
        variant=variant,
    )


def book_opening_ref(
    variant: str,
    rules: VariantRules,
    book: OpeningBook,
    beacon: bytes,
    match_id: str,
) -> OpeningRef:
    """Select a book line for ``variant``, or fall back to its fixed start.

    Network books are authored for standard chess. A registered token can name
    a ruleset whose fixed start rejects the selected line (Horde has no knights
    to develop, for example). In that case the shared prefix is the ruleset's
    own start: line 0, no moves and ``book_version`` ``none``. The relay and
    every verifier derive that fallback from the same beacon and book.
    """
    line = book.select(beacon, match_id)
    if not opening_line_fits(rules, line.moves):
        return start_opening_ref(variant, rules)
    start_fen = rules.normalise_start_fen(None)
    return OpeningRef(
        book_version=line.book_version,
        line_id=line.line_id,
        hash=opening_hash(
            line.book_version,
            line.line_id,
            line.moves,
            start_fen=start_fen,
            variant=variant,
        ),
        moves=line.moves,
        start_fen=start_fen,
        variant=variant,
    )


def validate_opening_ref(
    ref: OpeningRef,
    *,
    rules: VariantRules | None = None,
    variants: Mapping[str, VariantParams] | None = None,
    start_fen: str | None = None,
) -> None:
    """Replay the line and check its canonical SAN, start FEN and hash.

    The certificate carries the line itself, so a verifier never needs a local
    copy of the book to know what prefix the game must have. A Chess960 opening
    has no moves: its start position is the prefix.

    ``rules`` (or ``variants`` for a chain-registered token) supplies the
    ruleset when ``ref.variant`` is not itself the name of a registered ruleset.
    A token's pinned ``start_fen`` is taken from ``variants`` unless supplied
    explicitly.
    """
    ruleset = rules if rules is not None else _ruleset_for_variant(ref.variant, variants)
    registered = (variants or {}).get(ref.variant)
    pinned_start = (
        start_fen
        if start_fen is not None
        else (registered.start_fen if registered is not None else None)
    )
    try:
        expected_start = (
            normalise_token_start_fen(ruleset, pinned_start)
            if pinned_start is not None
            else ruleset.normalise_start_fen(ref.start_fen)
        )
        board = ruleset.board(expected_start)
    except ConfigError as exc:
        raise TranscriptError(f"opening {ref.line_id}: {exc}") from None
    if expected_start != ref.start_fen:
        raise TranscriptError(
            f"opening {ref.line_id} start FEN is {ref.start_fen}, "
            f"but the variant canonicalises it to {expected_start}"
        )
    if not ruleset.allow_book_moves and ref.moves:
        raise TranscriptError(f"a {ref.variant} opening must not carry book moves")
    canonical: list[str] = []
    for number, san in enumerate(ref.moves, start=1):
        if board.is_game_over(claim_draw=False):
            raise TranscriptError(
                f"opening line {ref.line_id} continues after the game ended at ply {number}"
            )
        try:
            move = board.parse_san(san)
        except ValueError:
            raise TranscriptError(
                f"opening line {ref.line_id} has illegal move {san!r} at ply {number}"
            ) from None
        canonical.append(board.san(move))
        board.push(move)
    if tuple(canonical) != tuple(ref.moves):
        raise TranscriptError(
            f"opening line {ref.line_id} is not canonical SAN: {list(ref.moves)} "
            f"should be {canonical}"
        )
    recomputed = opening_hash(
        ref.book_version,
        ref.line_id,
        tuple(ref.moves),
        start_fen=ref.start_fen,
        variant=ref.variant,
    )
    if recomputed != ref.hash:
        raise TranscriptError(
            f"opening hash is {ref.hash}, but the line recomputes to {recomputed}"
        )


def create_certificate(
    matchup: Matchup,
    opening: OpeningLine | OpeningRef,
    *,
    engine_white: str,
    engine_black: str,
    time_control: TimeControl = FIXED_TIME_CONTROL,
    variants: Mapping[str, VariantParams] | None = None,
) -> MatchCertificate:
    """Build an unsigned certificate for ``matchup``.

    ``variants`` resolves a chain-registered token's ruleset; ``None`` means the
    built-in variants in the registry.
    """
    ref = opening_ref(opening) if isinstance(opening, OpeningLine) else opening
    if ref.variant != matchup.variant:
        raise TranscriptError(
            f"opening is for {ref.variant!r}, but the matchup is {matchup.variant!r}"
        )
    validate_opening_ref(ref, variants=variants)
    return MatchCertificate(
        network=matchup.network,
        match_id=matchup.match_id,
        epoch=matchup.epoch,
        round=matchup.round,
        white=matchup.white,
        black=matchup.black,
        opening=ref,
        engine_white=engine_white,
        engine_black=engine_black,
        variant=matchup.variant,
        time_control=time_control,
    )


def certificate_payload(cert: MatchCertificate) -> dict[str, object]:
    """The exact payload both seats sign at match start (PROTOCOL.md section 8.1).

    ``seats`` is the sorted address list and ``colors`` maps each colour to its
    seat, so the colour assignment is covered without ambiguity. ``network`` is
    included so a certificate can never be replayed on another chain.
    """
    control_payload: dict[str, int] = {
        "initial_ms": cert.time_control.initial_ms,
        "increment_ms": cert.time_control.increment_ms,
    }
    # Keep the v1 payload byte-for-byte unchanged for increment and sudden-death
    # controls; a delay is added only when the token actually declares one.
    if cert.time_control.delay_ms:
        control_payload["delay_ms"] = cert.time_control.delay_ms
    payload: dict[str, object] = {
        "network": cert.network,
        "match_id": cert.match_id,
        "epoch": cert.epoch,
        "round": cert.round,
        "seats": sorted((cert.white, cert.black)),
        "colors": {"white": cert.white, "black": cert.black},
        "opening_hash": cert.opening.hash,
        "time_control": control_payload,
        "engine_fingerprints": {
            "white": cert.engine_white,
            "black": cert.engine_black,
        },
    }
    if cert.variant != STANDARD_VARIANT:
        payload["variant"] = cert.variant
        payload["start_fen"] = cert.opening.start_fen
    return payload


def result_payload(result: GameResult) -> dict[str, object]:
    """The exact payload both seats sign when the game ends.

    ``move_commitment`` is inside the signed payload on purpose: a hybrid
    signature over the result then covers the whole move stream, so a forged
    per-ply Ed25519 signature cannot change what the game was (PROTOCOL.md
    section 8.5).
    """
    return {
        "network": result.network,
        "match_id": result.match_id,
        "game_hash": result.game_hash,
        "result": result.result,
        "termination": result.termination,
        "plies": result.plies,
        "move_commitment": result.move_commitment,
    }


def _seat_address(cert: MatchCertificate, seat: Color) -> str:
    return cert.white if seat == "white" else cert.black


def _require_key_for_seat(cert: MatchCertificate, seat: Color, keypair: HybridKeypair) -> None:
    expected = _seat_address(cert, seat)
    actual = encode_address(keypair.public_key_bytes, cert.network)
    if actual != expected:
        raise TranscriptError(
            f"key belongs to {actual}, but the {seat} seat of the certificate is {expected}"
        )


def sign_certificate(
    cert: MatchCertificate,
    seat: Color,
    keypair: HybridKeypair,
) -> MatchCertificate:
    """Return ``cert`` with ``seat``'s hybrid start signature added.

    Signing the certificate binds the seat's ML-DSA-65 key to the match, which
    is what stops a quantum attacker from impersonating a player for the rest of
    the game (PROTOCOL.md section 8.1).
    """
    _require_key_for_seat(cert, seat, keypair)
    signature = hybrid_sign_domain(keypair, Domain.CERTIFICATE, certificate_payload(cert)).hex()
    signatures = dict(cert.start_signatures)
    signatures[seat] = signature
    return cert.model_copy(update={"start_signatures": signatures})


def _public_key(value: str) -> HybridPublicKey:
    """Parse a registered key as a hybrid blob, or raise a typed error."""
    try:
        return hybrid_public_key(value)
    except KeyEncodingError as exc:
        raise TranscriptError(f"registered public key is malformed: {exc}") from None


def verify_certificate_signatures(
    cert: MatchCertificate,
    public_keys: Mapping[str, str],
) -> None:
    """Check both start signatures against the registered seat keys."""
    payload = certificate_payload(cert)
    for seat in SEATS:
        address = _seat_address(cert, seat)
        signature = cert.start_signatures.get(seat)
        if signature is None:
            raise TranscriptError(f"certificate is missing the {seat} start signature")
        key = public_keys.get(address)
        if key is None:
            raise TranscriptError(f"no registered public key for {address}")
        if not hybrid_verify_domain(
            _public_key(key), Domain.CERTIFICATE, payload, bytes.fromhex(signature)
        ):
            raise TranscriptError(f"invalid {seat} start signature for {cert.match_id}")


def sign_result(
    result: GameResult,
    cert: MatchCertificate,
    seat: Color,
    keypair: HybridKeypair,
) -> GameResult:
    """Return ``result`` with ``seat``'s hybrid result signature added.

    The signed payload includes ``move_commitment``, so this one signature
    covers the whole move stream as well as the result (PROTOCOL.md section 8.5).
    """
    _require_key_for_seat(cert, seat, keypair)
    if result.match_id != cert.match_id or result.network != cert.network:
        raise TranscriptError("result does not belong to this certificate")
    signature = hybrid_sign_domain(keypair, Domain.RESULT, result_payload(result)).hex()
    signatures = dict(result.result_signatures)
    signatures[seat] = signature
    return result.model_copy(update={"result_signatures": signatures})


def verify_result_signatures(
    result: GameResult,
    cert: MatchCertificate,
    public_keys: Mapping[str, str],
    *,
    seats: tuple[Color, ...] = SEATS,
) -> None:
    """Check the required result signatures against the registered seat keys.

    A co-signed result passes the default seat pair. The refused-result paths
    pass only the claimant's seat; their separate evidence proves the board or
    the clock.
    """
    if result.match_id != cert.match_id or result.network != cert.network:
        raise TranscriptError("result does not belong to this certificate")
    unknown = sorted(set(result.result_signatures) - set(SEATS))
    if unknown:
        raise TranscriptError(f"result has unknown signature seats: {unknown}")
    payload = result_payload(result)
    for seat in seats:
        address = _seat_address(cert, seat)
        signature = result.result_signatures.get(seat)
        if signature is None:
            raise TranscriptError(f"result is missing the {seat} signature")
        key = public_keys.get(address)
        if key is None:
            raise TranscriptError(f"no registered public key for {address}")
        if not hybrid_verify_domain(
            _public_key(key), Domain.RESULT, payload, bytes.fromhex(signature)
        ):
            raise TranscriptError(f"invalid {seat} result signature for {cert.match_id}")


def expected_from_certificate(cert: MatchCertificate) -> GameExpectations:
    """The PGN expectations a game must satisfy to belong to ``cert``."""
    return GameExpectations(
        match_id=cert.match_id,
        epoch=cert.epoch,
        round_number=cert.round,
        seat_white=cert.white,
        seat_black=cert.black,
        engine_white=cert.engine_white,
        engine_black=cert.engine_black,
        opening_id=cert.opening.line_id,
        opening_hash=cert.opening.hash,
        opening_moves=cert.opening.moves,
        time_control=time_control_tag(cert.time_control),
        variant=cert.variant,
        start_fen=cert.opening.start_fen,
    )


def pgn_headers(
    cert: MatchCertificate, *, variants: Mapping[str, VariantParams] | None = None
) -> dict[str, str]:
    """Protocol headers for a transcript PGN (section 3.1 of PROTOCOL.md)."""
    rules = _ruleset_for_variant(cert.variant, variants)
    registered = (variants or {}).get(cert.variant)
    pinned_start = registered.start_fen if registered is not None else None
    headers = {
        "Event": EVENT_TAG,
        "Site": SITE_TAG,
        "Date": DATE_TAG,
        "Round": str(cert.round),
        "White": cert.white,
        "Black": cert.black,
        "MatchID": cert.match_id,
        "Epoch": str(cert.epoch),
        "RoundNumber": str(cert.round),
        "SeatWhite": cert.white,
        "SeatBlack": cert.black,
        "EngineWhite": cert.engine_white,
        "EngineBlack": cert.engine_black,
        "OpeningID": str(cert.opening.line_id),
        "OpeningHash": cert.opening.hash,
        "TimeControl": time_control_tag(cert.time_control),
        "Rules": rules.pgn_rules,
    }
    if rules.requires_start_fen or pinned_start is not None:
        headers["FEN"] = cert.opening.start_fen
        headers["SetUp"] = "1"
    if rules.pgn_variant_header is not None:
        headers["Variant"] = rules.pgn_variant_header
    return headers


def render_transcript_pgn(
    cert: MatchCertificate,
    board: chess.Board,
    *,
    result: PgnResult | str,
    termination: Termination | str,
    variants: Mapping[str, VariantParams] | None = None,
) -> str:
    """Render a finished board with every protocol header filled in."""
    game = chess.pgn.Game.from_board(board)
    headers = pgn_headers(cert, variants=variants)
    headers["Result"] = PgnResult(result).value
    headers["Termination"] = Termination(termination).value
    for tag, value in headers.items():
        game.headers[tag] = value
    return str(game)


def create_result(
    cert: MatchCertificate,
    parsed: ParsedGame,
    *,
    result_signatures: Mapping[Color, str] | None = None,
) -> GameResult:
    """Build the unsigned result object for a validated game."""
    signatures = dict(result_signatures or {})
    return GameResult(
        network=cert.network,
        match_id=cert.match_id,
        game_hash=parsed.game_hash,
        result=cast(ResultValue, parsed.result.value),
        termination=cast(TerminationValue, parsed.termination.value),
        plies=parsed.plies,
        move_commitment=certificate_move_root(cert, parsed.san_moves),
        result_signatures=signatures,
    )


def build_win_proof(
    cert: MatchCertificate,
    pgn_text: str,
    result_signatures: Mapping[Color, str],
    *,
    params: NetworkParams,
    clock_evidence: ClockEvidence | None = None,
    move_evidence: MoveEvidence | None = None,
    timeout_claim_id: str | None = None,
    variants: Mapping[str, VariantParams] | None = None,
) -> WinProof:
    """Validate a game and wrap it into a :class:`WinProof`.

    The PGN is replayed and checked against the certificate, so a winner cannot
    submit a proof whose headers, opening or result disagree with what both
    seats signed. The evidence arguments cover the two refused-result paths:
    ``clock_evidence`` plus an optional ``timeout_claim_id`` for a flag, and
    ``move_evidence`` for a refused checkmate.

    ``variants`` extends the network's built-ins with chain-registered tokens,
    whose ``min_plies`` and ruleset are not part of ``params``.
    """
    if cert.network != params.network_id:
        raise TranscriptError(
            f"certificate is for {cert.network!r}, but params are for {params.network_id!r}"
        )
    for seat in SEATS:
        if seat not in cert.start_signatures:
            raise TranscriptError(f"certificate is missing the {seat} start signature")
    unknown = sorted(set(result_signatures) - set(SEATS))
    if unknown:
        raise TranscriptError(f"unknown result signature seats: {unknown}")

    parsed = validate_pgn(
        pgn_text,
        params=params,
        expected=expected_from_certificate(cert),
        require_win=True,
        clock_evidence=clock_evidence,
        variants=variants,
    )
    # A proof carries the transcript, not a PGN that replays to it. The validator
    # already refuses comments, annotations and variations; header order and
    # whitespace are still outside game_hash, so they are unhashed padding inside
    # the block's byte budget. Refusing this render here as well as in
    # :func:`sccp.protocol.verification.verify_win_proof` means a miner cannot
    # build a proof its own block will refuse.
    canonical = render_transcript_pgn(
        cert,
        parsed.final_board,
        result=parsed.result.value,
        termination=parsed.termination.value,
        variants=variants,
    )
    if pgn_text != canonical:
        raise TranscriptError(
            "the proof PGN is not the canonical transcript for this certificate: a proof "
            "must be exactly what render_transcript_pgn writes"
        )
    if parsed.result is PgnResult.WHITE:
        winner_seat: Color = "white"
    elif parsed.result is PgnResult.BLACK:
        winner_seat = "black"
    else:  # pragma: no cover - require_win rejects draws
        raise TranscriptError("a win proof needs a decisive result")
    winner = cert.white if winner_seat == "white" else cert.black
    loser = cert.black if winner_seat == "white" else cert.white

    termination = parsed.termination.value
    if clock_evidence is not None and termination != "time_forfeit":
        raise TranscriptError("clock_evidence is only valid for a time forfeit")
    if move_evidence is not None and termination != "checkmate":
        raise TranscriptError("move_evidence is only valid for a checkmate")
    if timeout_claim_id is not None and termination != "time_forfeit":
        raise TranscriptError("timeout_claim_id is only valid for a time forfeit")
    if clock_evidence is not None and clock_evidence.time_control != cert.time_control:
        raise TranscriptError("clock evidence and certificate use different time controls")

    # A missing result signature is only survivable when the accompanying
    # evidence proves the board or the clock. Resignations and draws still need
    # both seats, because they attest intent rather than a position.
    missing = set(SEATS) - set(result_signatures)
    if missing:
        claim_exception = (
            termination == "time_forfeit"
            and timeout_claim_id is not None
            and clock_evidence is not None
            and len(missing) == 1
        )
        checkmate_exception = (
            termination == "checkmate" and move_evidence is not None and len(missing) == 1
        )
        if not (claim_exception or checkmate_exception):
            for seat in SEATS:
                if seat not in result_signatures:
                    raise TranscriptError(f"proof is missing the {seat} result signature")
            raise TranscriptError("proof has an invalid result signature set")  # pragma: no cover
        if winner_seat not in result_signatures:
            raise TranscriptError("the claimant did not sign the result")
        # The signature bytes are checked by the offline verifier, which has the
        # registered keys. Here we only enforce which seats must be present.

    result = create_result(cert, parsed, result_signatures=result_signatures)
    return WinProof(
        network=cert.network,
        proof_id=domain_hex(
            Domain.PROOF,
            {
                "game_hash": parsed.game_hash,
                "match_id": cert.match_id,
                "winner": winner,
            },
        ),
        game_hash=parsed.game_hash,
        match_id=cert.match_id,
        epoch=cert.epoch,
        round=cert.round,
        winner=winner,
        loser=loser,
        winner_seat=winner_seat,
        result=result.result,
        termination=result.termination,
        plies=result.plies,
        move_commitment=result.move_commitment,
        low_ply=parsed.low_ply,
        variant=cert.variant,
        opening=cert.opening,
        pgn=pgn_text,
        certificate=cert,
        result_signatures=dict(result_signatures),
        clock_evidence=clock_evidence,
        move_evidence=move_evidence,
        timeout_claim_id=timeout_claim_id,
    )


def proof_from_transcript(
    transcript: Transcript,
    *,
    params: NetworkParams,
    clock_evidence: ClockEvidence | None = None,
    move_evidence: MoveEvidence | None = None,
    timeout_claim_id: str | None = None,
    variants: Mapping[str, VariantParams] | None = None,
) -> WinProof:
    """Wrap an already co-signed transcript into a proof.

    A co-signed ``time_forfeit`` still needs its clock evidence; the refused
    paths supply the same optional evidence arguments as :func:`build_win_proof`.
    ``variants`` extends the network's built-ins with chain-registered tokens,
    exactly as it does for :func:`build_win_proof`.
    """
    return build_win_proof(
        transcript.certificate,
        transcript.pgn,
        transcript.result.result_signatures,
        params=params,
        clock_evidence=clock_evidence,
        move_evidence=move_evidence,
        timeout_claim_id=timeout_claim_id,
        variants=variants,
    )


def save_transcript(path: Path, transcript: Transcript) -> None:
    """Write a transcript as canonical-looking JSON, atomically.

    The file holds a complete signed game, which the relay and the miner treat
    as an input, so it is written ``0600`` inside a ``0700`` directory: nothing
    here is a secret, but a transcript that another local user can rewrite is a
    transcript this process cannot trust on the next read either.
    """
    document = transcript.model_dump(mode="json")
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = path.with_name(path.name + ".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(document, sort_keys=True, indent=2) + "\n")
        # ``os.open``'s mode only applies when the file is created, so a stale
        # temporary left by an older build is tightened here as well.
        os.chmod(temporary, 0o600)
        temporary.replace(path)
    except OSError as exc:
        raise TranscriptError(f"cannot write transcript {path}: {exc}") from None


def load_transcript(path: Path) -> Transcript:
    """Read and validate a stored transcript."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise TranscriptError(f"cannot read transcript {path}: {exc}") from None
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise TranscriptError(f"transcript {path} is not valid JSON: {exc}") from None
    try:
        return Transcript.model_validate(document)
    except ValueError as exc:
        raise TranscriptError(f"transcript {path} is invalid: {exc}") from None


__all__ = [
    "DATE_TAG",
    "EVENT_TAG",
    "RULES_TAG",
    "SEATS",
    "SITE_TAG",
    "build_win_proof",
    "certificate_payload",
    "create_certificate",
    "create_result",
    "expected_from_certificate",
    "load_transcript",
    "opening_hash",
    "opening_ref",
    "pgn_headers",
    "proof_from_transcript",
    "render_transcript_pgn",
    "result_payload",
    "save_transcript",
    "sign_certificate",
    "sign_result",
    "token_opening_ref",
    "validate_opening_ref",
    "verify_certificate_signatures",
    "verify_result_signatures",
]
