"""The chess ruleset registry.

A network variant is more than a name: it decides how a PGN ``Rules`` tag is
spelled, how a start position is validated, which board class replays the game,
and whether a deterministic start position replaces the opening book. Keeping
those choices in one registry means a new token can add a ruleset without
touching the PGN verifier, the relay or the miner.

The two variants the current networks ship are registered at import time:

``standard``
    Ordinary chess, ``Rules: chess``, fixed initial position, opening book.
``chess960``
    Fischer Random, ``Rules: chess960``, a beacon-selected start position and no
    book moves.

A future token registers its own entry before it builds its
:class:`~sccp.config.NetworkParams`::

    from sccp.chess.rulesets import VariantRules, register_variant_rules

    register_variant_rules(
        VariantRules(
            name="crazyhouse",
            pgn_rules="crazyhouse",
            board=lambda fen: chess.variant.CrazyhouseBoard(fen),
        )
    )

This module implements the registry that lives in :mod:`sccp.variants`: the
board factories, the opening book and the beacon-selected start positions. It
registers the two built-in variants and python-chess's fixed-start variants at
import time, so importing it is what makes the registry fully functional.

The dependency points one way: :mod:`sccp.config` imports the *registry*
(``sccp.variants``), which knows nothing about chess, and this module imports
``config``. That is what keeps ``import sccp.config`` free of a game engine
(audit D-09).
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import Final

import chess
import chess.variant

from sccp.errors import ConfigError
from sccp.variants import (
    CHESS960_POSITIONS,
    StartPosition,
    VariantRules,
    canonical_fen_text,
    canonical_opening_line,
    is_registered_ruleset,
    normalise_token_start_fen,
    opening_line_fits,
    register_variant_rules,
    registered_rulesets,
    registered_variants,
    ruleset_for,
    ruleset_for_rules,
    start_position_for,
    supported_rules,
)
from sccp.variants import CHESS960_VARIANT as CHESS960_VARIANT
from sccp.variants import STANDARD_VARIANT as STANDARD_VARIANT


def _normalise_fen(fen: str) -> str:
    """Strip move counters so two spellings of one start position compare equal."""
    fields = fen.strip().split()
    if len(fields) < 4:
        raise ConfigError(f"not a FEN: {fen!r}")
    return " ".join(fields[:4]) + " 0 1"


def normalise_standard_start_fen(fen: str | None) -> str:
    """Return the ordinary initial position, rejecting any other start."""
    if fen is not None and _normalise_fen(fen) != _normalise_fen(chess.STARTING_FEN):
        raise ConfigError("standard chess games must start from the initial position")
    return chess.STARTING_FEN


def chess960_start_fen(index: int) -> str:
    """Shredder-FEN of Chess960 position ``index`` (``0..959``)."""
    if not 0 <= index < CHESS960_POSITIONS:
        raise ConfigError(f"Chess960 position must be in [0, {CHESS960_POSITIONS - 1}]")
    return chess.Board.from_chess960_pos(index).shredder_fen()


_START_POSITIONS: Final[frozenset[str]] = frozenset(
    _normalise_fen(chess960_start_fen(index)) for index in range(CHESS960_POSITIONS)
)
"""Every legal Chess960 start position, keyed by its normalised Shredder-FEN."""


def normalise_chess960_start_fen(fen: str | None) -> str:
    """Return a canonical Chess960 Shredder-FEN, or raise :class:`ConfigError`."""
    if fen is None:
        raise ConfigError("a Chess960 game needs its start FEN")
    try:
        board = chess.Board(fen, chess960=True)
    except ValueError as exc:
        raise ConfigError(f"invalid Chess960 start FEN {fen!r}: {exc}") from None
    canonical = _normalise_fen(board.shredder_fen())
    if canonical not in _START_POSITIONS:
        raise ConfigError(f"{fen!r} is not one of the 960 Chess960 start positions")
    return canonical


def chess960_position(beacon: bytes | str, match_id: str) -> int:
    """Derive a Chess960 start index from the epoch beacon and the match id.

    The relay is not trusted to invent a position: anyone holding the beacon and
    the match id can recompute this index from the certificate.
    """
    if isinstance(beacon, str):
        try:
            beacon_bytes = bytes.fromhex(beacon)
        except ValueError:
            raise ConfigError("beacon hash is not valid hex") from None
    else:
        beacon_bytes = beacon
    if len(beacon_bytes) != 32:
        raise ConfigError(f"beacon must be 32 bytes, got {len(beacon_bytes)}")
    try:
        match_bytes = bytes.fromhex(match_id)
    except ValueError:
        raise ConfigError("match id is not valid hex") from None
    digest = hashlib.sha256(b"sccp/v1/chess960-start" + beacon_bytes + match_bytes).digest()
    return int.from_bytes(digest[:8], "big") % CHESS960_POSITIONS


def _chess960_board(start_fen: str) -> chess.Board:
    """Build a board whose castling rights follow Shredder-FEN."""
    return chess.Board(start_fen, chess960=True)


def _canonical_board_fen(board: chess.Board) -> str:
    """Canonicalise a board's own FEN without its move counters."""
    return canonical_fen_text(board.fen())


def _fixed_start_fen(
    board_factory: Callable[[str | None], chess.Board],
) -> Callable[[str | None], str]:
    """Build a normaliser that only accepts ``board_factory``'s initial position."""
    expected = _canonical_board_fen(board_factory(None))

    def normalise(fen: str | None) -> str:
        if fen is None:
            return expected
        try:
            board = board_factory(fen)
        except ValueError as exc:
            raise ConfigError(f"invalid start FEN {fen!r}: {exc}") from None
        if _canonical_board_fen(board) != expected:
            raise ConfigError("this variant must start from its fixed initial position")
        return expected

    return normalise


def _variant_board(factory: type[chess.Board]) -> Callable[[str | None], chess.Board]:
    """Adapt a python-chess board class to the ruleset callable shape."""

    def build(fen: str | None = None) -> chess.Board:
        return factory() if fen is None else factory(fen)

    return build


def _select_chess960_start(beacon: bytes | str, match_id: str) -> StartPosition:
    index = chess960_position(beacon, match_id)
    return StartPosition(line_id=index, start_fen=chess960_start_fen(index))


register_variant_rules(
    VariantRules(
        name=STANDARD_VARIANT,
        pgn_rules="chess",
        board=chess.Board,
        normalise_start_fen=normalise_standard_start_fen,
        pgn_variant_tags=frozenset({"Standard", "Chess"}),
        description="Ordinary chess from the initial position with an opening book.",
    ),
    replace=True,
)

register_variant_rules(
    VariantRules(
        name=CHESS960_VARIANT,
        pgn_rules="chess960",
        board=_chess960_board,
        normalise_start_fen=normalise_chess960_start_fen,
        pgn_variant_tags=frozenset({"Chess960", "Fischerandom", "Fischer Random"}),
        pgn_variant_header="Chess960",
        chess960=True,
        requires_start_fen=True,
        shredder_castling=True,
        allow_book_moves=False,
        start_selector=_select_chess960_start,
        description="Fischer Random from a beacon-selected back rank.",
    ),
    replace=True,
)


def _register_python_chess_variant(
    name: str,
    board: type[chess.Board],
    *,
    pgn_variant: str,
    description: str,
) -> VariantRules:
    """Register one of python-chess's fixed-start variants.

    These are *rulesets*, not network variants: a network still ships only its
    own ``variants`` tuple, and a registered token opts into one of these by
    naming it in ``register_token``. The board class is selected by name from
    python-chess, never supplied by a transaction.
    """
    factory = _variant_board(board)
    return register_variant_rules(
        VariantRules(
            name=name,
            pgn_rules=name,
            board=factory,
            normalise_start_fen=_fixed_start_fen(factory),
            pgn_variant_tags=frozenset({pgn_variant, name}),
            pgn_variant_header=pgn_variant,
            description=description,
        )
    )


_register_python_chess_variant(
    "antichess",
    chess.variant.AntichessBoard,
    pgn_variant="Antichess",
    description="Antichess: capturing is compulsory and the first side to lose all pieces wins.",
)
_register_python_chess_variant(
    "atomic",
    chess.variant.AtomicBoard,
    pgn_variant="Atomic",
    description="Atomic chess: every capture explodes the surrounding pieces.",
)
_register_python_chess_variant(
    "crazyhouse",
    chess.variant.CrazyhouseBoard,
    pgn_variant="Crazyhouse",
    description="Crazyhouse: captured pieces can be dropped back onto the board.",
)
_register_python_chess_variant(
    "giveaway",
    chess.variant.GiveawayBoard,
    pgn_variant="Giveaway",
    description="Giveaway chess: the first side to lose every piece wins.",
)
_register_python_chess_variant(
    "horde",
    chess.variant.HordeBoard,
    pgn_variant="Horde",
    description="Horde: one side is a wall of pawns, the other the usual army.",
)
_register_python_chess_variant(
    "kingofthehill",
    chess.variant.KingOfTheHillBoard,
    pgn_variant="King of the Hill",
    description="King of the Hill: reaching one of the four centre squares wins.",
)
_register_python_chess_variant(
    "racingkings",
    chess.variant.RacingKingsBoard,
    pgn_variant="Racing Kings",
    description="Racing Kings: kings race to the eighth rank, and checks are illegal.",
)
_register_python_chess_variant(
    "suicide",
    chess.variant.SuicideBoard,
    pgn_variant="Suicide",
    description="Suicide chess: compulsory captures, and losing every piece wins.",
)
_register_python_chess_variant(
    "threecheck",
    chess.variant.ThreeCheckBoard,
    pgn_variant="Three-check",
    description="Three-check: the first side to give check three times wins.",
)

__all__ = [
    "CHESS960_POSITIONS",
    "CHESS960_VARIANT",
    "STANDARD_VARIANT",
    "StartPosition",
    "VariantRules",
    "canonical_opening_line",
    "chess960_position",
    "chess960_start_fen",
    "is_registered_ruleset",
    "normalise_chess960_start_fen",
    "normalise_standard_start_fen",
    "normalise_token_start_fen",
    "opening_line_fits",
    "register_variant_rules",
    "registered_rulesets",
    "registered_variants",
    "ruleset_for",
    "ruleset_for_rules",
    "start_position_for",
    "supported_rules",
]
