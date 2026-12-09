"""Opening-reference refusals (PROTOCOL.md section 8.1; audit T-01).

An opening is the shared prefix both seats are bound to, so a verifier never
consults a local book: it replays the line the certificate carries. That makes
the line itself untrusted input, and every way it can disagree with the ruleset --
a start FEN that is not canonical, moves a no-book variant may not carry, a line
that keeps playing after mate -- has to be a refusal rather than a replay error
three plies later.

``test_openings.py`` covers selection and the packaged book; this module covers the
refusals and the token-selected line.
"""

from __future__ import annotations

import pytest

from sccp.config import TESTNET, VariantParams
from sccp.errors import TranscriptError
from sccp.protocol.transcript import (
    token_opening_ref,
    validate_opening_ref,
)
from sccp.variants import ruleset_for

BEACON = bytes.fromhex("ab" * 32)
MATCH = "cd" * 32
STANDARD = TESTNET.variant("standard")
C960_FEN = "bbqnnrkr/pppppppp/8/8/8/8/PPPPPPPP/BBQNNRKR w HFhf - 0 1"


def _token(*openings: tuple[str, ...], **updates: object) -> VariantParams:
    """A token variant declaring its own opening lines."""
    return STANDARD.model_copy(
        update={
            "name": "tok-openings",
            "ruleset": "standard",
            "openings": tuple(openings) or (("e4", "e5"),),
            **updates,
        }
    )


def _c960_token(*openings: tuple[str, ...]) -> VariantParams:
    """A Chess960 token: a pinned start position, and no book moves."""
    return STANDARD.model_copy(
        update={
            "name": "tok-c960",
            "ruleset": "chess960",
            "start_fen": C960_FEN,
            "opening_book": "none",
            "openings": openings,
        }
    )


def test_a_token_line_needs_a_32_byte_beacon() -> None:
    """The line index is drawn from the beacon, so a short one would draw from padding."""
    with pytest.raises(TranscriptError, match="beacon must be"):
        token_opening_ref(_token(), b"\xab" * 31, MATCH)


def test_a_token_line_needs_a_ruleset_that_allows_book_moves() -> None:
    """A Chess960 token starts from a position; declaring lines for it is a contradiction."""
    token = _c960_token(("e4",))
    with pytest.raises(TranscriptError, match="allows no book moves"):
        token_opening_ref(token, BEACON, MATCH)


def test_a_token_line_is_selected_from_the_beacons_draw() -> None:
    """Four lines, one draw: the same beacon and match always select the same line."""
    token = _token(("e4", "e5"), ("d4", "d5"), ("c4", "e5"), ("Nf3", "d5"))
    first = token_opening_ref(token, BEACON, MATCH)
    second = token_opening_ref(token, BEACON, MATCH)
    assert first == second
    assert first is not None
    assert first.book_version == token.opening_book
    assert first.line_id in range(4)
    assert first.variant == token.name
    validate_opening_ref(first, rules=ruleset_for("standard"), variants={token.name: token})


def test_an_opening_start_fen_must_be_canonical() -> None:
    """A non-canonical FEN is a different string for the same position, so it is refused."""
    ref = token_opening_ref(_token(), BEACON, MATCH)
    assert ref is not None
    sloppy = ref.model_copy(update={"start_fen": ref.start_fen.replace(" w ", " w  ")})
    with pytest.raises(TranscriptError):
        validate_opening_ref(sloppy, rules=ruleset_for("standard"))


def test_a_no_book_variant_may_not_carry_book_moves() -> None:
    """Chess960's prefix *is* the start position, so moves on top of it are unverifiable."""
    ref = token_opening_ref(_c960_token(), BEACON, MATCH)
    assert ref is not None
    moves = ref.model_copy(update={"moves": ("e4",)})
    with pytest.raises(TranscriptError, match="must not carry book moves"):
        validate_opening_ref(moves, rules=ruleset_for("chess960"))


def test_an_opening_may_not_play_on_after_the_game_ended() -> None:
    """A line that continues past mate is not a prefix of any game, so it proves nothing."""
    ref = token_opening_ref(_token(), BEACON, MATCH)
    assert ref is not None
    past_mate = ref.model_copy(update={"moves": ("f3", "e5", "g4", "Qh4#", "Nc3")})
    with pytest.raises(TranscriptError, match="continues after the game ended"):
        validate_opening_ref(past_mate, rules=ruleset_for("standard"))
