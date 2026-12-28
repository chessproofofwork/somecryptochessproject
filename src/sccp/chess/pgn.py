"""PGN validation and canonical game hashing (docs/design/PROTOCOL.md section 3).

``validate_pgn`` turns untrusted PGN text into a :class:`ParsedGame` or raises
:class:`~sccp.errors.PgnValidationError`. It never mutates global state and has
no engine dependency, so every rule below is unit-testable.

The pipeline exists because ``chess.pgn.read_game`` is a permissive parser: it
stops at the first error it records, silently drops tokens it cannot interpret
(a trailing ``Qh9`` produces no error at all), ignores ``{...}`` and ``;``
comments and skips a ``%`` escape line, and always supplies default headers,
including ``Result "*"``. Trusting it alone would let a proof claim a result the
board never reached, and it would let any text ride along with a valid game.
"""

from __future__ import annotations

import io
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Final

import chess
import chess.pgn

from sccp.chess.rulesets import (
    STANDARD_VARIANT,
    VariantRules,
    normalise_token_start_fen,
    ruleset_for,
    ruleset_for_rules,
    supported_rules,
)
from sccp.chess.variants import (
    variant_rules,
)
from sccp.config import NetworkParams, VariantParams
from sccp.errors import ClockError, ConfigError, PgnValidationError
from sccp.protocol.clocks import time_control_for, time_control_from_tag, time_control_tag
from sccp.serialization import Domain, domain_hex

RULES_VALUE: Final = "chess"
"""The standard-chess value of the ``Rules`` tag (kept for v1 callers)."""

RULES_VALUES: Final[frozenset[str]] = supported_rules()
"""Every rule set a registered ruleset may name in a protocol PGN."""

REQUIRED_TAGS: Final[tuple[str, ...]] = (
    "Event",
    "Site",
    "Date",
    "Round",
    "White",
    "Black",
    "Result",
    "Termination",
    "MatchID",
    "Epoch",
    "RoundNumber",
    "SeatWhite",
    "SeatBlack",
    "EngineWhite",
    "EngineBlack",
    "OpeningID",
    "OpeningHash",
    "TimeControl",
    "Rules",
)
"""Every tag a proof-grade PGN must carry (PROTOCOL.md section 3.1)."""

_PROOF_TERMINATIONS: Final[frozenset[str]] = frozenset(
    {"checkmate", "draw", "resignation", "time_forfeit"}
)


class GameResult(StrEnum):
    """The PGN result vocabulary. ``*`` exists for unfinished games only."""

    WHITE = "1-0"
    BLACK = "0-1"
    DRAW = "1/2-1/2"
    UNFINISHED = "*"

    @property
    def is_decisive(self) -> bool:
        """True for ``1-0`` and ``0-1``."""
        return self in (GameResult.WHITE, GameResult.BLACK)

    @classmethod
    def parse(cls, value: str) -> GameResult:
        """Parse a ``Result`` header, rejecting anything outside the vocabulary."""
        try:
            return cls(value)
        except ValueError:
            raise PgnValidationError(
                f"invalid PGN Result {value!r}; expected '1-0', '0-1' or '1/2-1/2'"
            ) from None


class Termination(StrEnum):
    """How a game ended.

    ``MAX_PLIES`` and ``UNFINISHED`` are produced by :mod:`sccp.chess.gameplay`
    when a live game is stopped; a proof may only carry the four terminal values.
    """

    CHECKMATE = "checkmate"
    DRAW = "draw"
    RESIGNATION = "resignation"
    TIME_FORFEIT = "time_forfeit"
    MAX_PLIES = "max-plies"
    UNFINISHED = "unfinished"

    @classmethod
    def parse(cls, value: str) -> Termination:
        """Parse a ``Termination`` header."""
        try:
            return cls(value)
        except ValueError:
            known = ", ".join(sorted(_PROOF_TERMINATIONS))
            raise PgnValidationError(
                f"invalid Termination {value!r}; expected one of: {known}"
            ) from None


@dataclass(frozen=True, slots=True)
class GameExpectations:
    """The certificate fields a PGN must agree with (PROTOCOL.md section 3).

    The transcript layer builds one of these from a ``MatchCertificate``. The
    dataclass deliberately carries plain values rather than protocol models so
    offline PGN validation never needs a certificate object.
    """

    match_id: str
    epoch: int
    round_number: int
    seat_white: str
    seat_black: str
    engine_white: str
    engine_black: str
    opening_id: int
    opening_hash: str
    opening_moves: tuple[str, ...] = ()
    time_control: str | None = None
    variant: str = STANDARD_VARIANT
    start_fen: str = chess.STARTING_FEN


@dataclass(frozen=True, slots=True)
class ParsedGame:
    """A PGN that passed every validation step.

    ``final_board`` is the board after the last mainline move. Treat it as
    read-only; call :meth:`chess.Board.copy` before analysing it.
    """

    game_hash: str
    pgn_text: str
    san_moves: tuple[str, ...]
    final_board: chess.Board
    result: GameResult
    termination: Termination
    tags: Mapping[str, str]
    start_fen: str = chess.STARTING_FEN
    time_control: str | None = None
    low_ply: bool = False

    @property
    def plies(self) -> int:
        """Number of half-moves in the mainline."""
        return len(self.san_moves)

    @property
    def winner(self) -> GameResult | None:
        """``WHITE``/``BLACK`` for a decisive game, ``None`` for a draw."""
        return self.result if self.result.is_decisive else None


def outcome_result(outcome: chess.Outcome) -> tuple[GameResult, Termination]:
    """Map a non-null :class:`chess.Outcome` to ``(result, termination)``."""
    if outcome.termination is chess.Termination.CHECKMATE:
        if outcome.winner == chess.WHITE:
            return GameResult.WHITE, Termination.CHECKMATE
        if outcome.winner == chess.BLACK:
            return GameResult.BLACK, Termination.CHECKMATE
        raise PgnValidationError("checkmate without a winner")  # pragma: no cover
    return GameResult.DRAW, Termination.DRAW


def canonical_game_hash(
    network: str,
    san_moves: Sequence[str],
    result: GameResult | str,
    *,
    start_fen: str = chess.STARTING_FEN,
    variant: str = STANDARD_VARIANT,
) -> str:
    """``H("sccp/v1/game", {network, start_fen, san_list, result})`` as hex.

    The variant is added for non-standard games. Their start FEN already
    differs, and naming the rules explicitly stops a short PGN from being
    replayed as a different variant. Standard hashes stay byte-identical to
    protocol v1 so existing stores remain readable.
    """
    result_value = GameResult(result).value
    payload: dict[str, object] = {
        "network": network,
        "start_fen": start_fen,
        "san_list": list(san_moves),
        "result": result_value,
    }
    if variant != STANDARD_VARIANT:
        payload["variant"] = variant
    return domain_hex(Domain.GAME, payload)


def _decode_text(pgn_text: object) -> str:
    """Decode a PGN payload, rejecting non-UTF-8 bytes and non-text values."""
    if isinstance(pgn_text, bytes):
        try:
            return pgn_text.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PgnValidationError(f"PGN is not valid UTF-8: {exc}") from None
    if isinstance(pgn_text, str):
        return pgn_text
    raise PgnValidationError(f"PGN must be str or bytes, not {type(pgn_text).__name__}")


def _read_single_game(text: str) -> chess.pgn.Game:
    """Read exactly one game and reject a payload that holds a second one."""
    handle = io.StringIO(text)
    try:
        game = chess.pgn.read_game(handle)
        if game is None:
            raise PgnValidationError("empty PGN: no game found")
        if chess.pgn.read_game(handle) is not None:
            raise PgnValidationError("payload contains more than one game")
    except PgnValidationError:
        raise
    except (ValueError, RuntimeError) as exc:  # parser failures outside game.errors
        raise PgnValidationError(f"cannot parse PGN: {exc}") from None
    return game


_MOVE_NUMBER: Final = re.compile(r"(\d+\.{1,3})(?=\S)")
"""A move number with its move glued to it (``1.e4``), split only for comparison."""

_DECORATIONS: Final[tuple[tuple[str, str], ...]] = (
    ("{", "PGN comments are not allowed"),
    ("}", "PGN comments are not allowed"),
    (";", "PGN comments are not allowed"),
    ("$", "PGN annotations are not allowed"),
    ("!", "PGN annotations are not allowed"),
    ("?", "PGN annotations are not allowed"),
    ("(", "PGN variations are not allowed"),
    (")", "PGN variations are not allowed"),
)
"""Movetext markers that carry text outside the game; each one is refused."""


def _movetext(text: str) -> str:
    """Return the movetext of a single-game PGN, refusing ``%`` escape lines.

    ``%`` at the start of a line is a PGN escape: the parser skips the whole
    line, so it is a place for text that neither a reader nor a hash ever sees.
    Everything after the leading ``[...]`` header block is movetext.
    """
    lines = text.removeprefix("\ufeff").splitlines()
    for line in lines:
        if line.startswith("%"):
            raise PgnValidationError(
                "PGN escape lines ('%') are not allowed: a PGN carries its moves and its "
                "result, and nothing else"
            )
    start = 0
    while start < len(lines) and (not lines[start].strip() or lines[start].startswith("[")):
        start += 1
    return "\n".join(lines[start:])


def _movetext_tokens(movetext: str) -> list[str]:
    """Whitespace tokens of a movetext, with ``1.e4`` split into ``1.`` and ``e4``."""
    return _MOVE_NUMBER.sub(r"\1 ", movetext).split()


def _first_text_difference(found: Sequence[str], expected: Sequence[str]) -> str:
    """Describe the first token where the text and its transcript disagree."""
    for actual, wanted in zip(found, expected, strict=False):
        if actual != wanted:
            return f"{actual!r} where the transcript has {wanted!r}"
    if len(found) > len(expected):
        return f"unexpected text after the result: {found[len(expected)]!r}"
    return f"the transcript continues with {expected[len(found)]!r}"


def _require_plain_pgn(text: str, game: chess.pgn.Game) -> None:
    """Refuse a PGN whose text carries anything but its moves and its result.

    ``chess.pgn.read_game`` accepts a lot of text that is not the game: ``{...}``
    and ``;`` comments, ``!``/``?`` annotation glyphs and ``$n`` numeric glyphs,
    variations, ``%`` escape lines, and any token it cannot read (``1. e4 hello
    e5`` replays as ``1. e4 e5``). None of it is covered by ``game_hash``
    (PROTOCOL.md section 2.5), so a PGN carrying it is somewhere to put arbitrary
    content on chain under an unchanged game -- a comment is a notes field on a
    public ledger. The protocol's grammar has no such text: the movetext must be
    exactly the transcript the parsed game replays to, in canonical SAN, and the
    only other tokens are its move numbers (PROTOCOL.md section 3.4).
    """
    movetext = _movetext(text)
    for marker, message in _DECORATIONS:
        if marker in movetext:
            raise PgnValidationError(f"{message}: {marker!r} is not part of a transcript")
    canonical = game.accept(
        chess.pgn.StringExporter(headers=False, comments=False, variations=False, columns=None)
    )
    found = _movetext_tokens(movetext)
    expected = _movetext_tokens(canonical)
    if found != expected:
        raise PgnValidationError(
            "the PGN text is not the transcript of its own moves: "
            + _first_text_difference(found, expected)
        )


def _require_tags(
    game: chess.pgn.Game,
    expected_variant: str | None = None,
    variants: Mapping[str, VariantParams] | None = None,
) -> tuple[dict[str, str], VariantRules]:
    """Collect the headers and resolve the ruleset the PGN claims.

    When ``expected_variant`` comes from a certificate, that variant wins over
    the ``Rules`` tag alone. Two registered variants may share a tag (a custom
    standard-start token can reuse ``Rules: chess``), and only the certificate
    says which one a proof belongs to.
    """
    tags = dict(game.headers.items())
    for name in REQUIRED_TAGS:
        value = tags.get(name, "")
        if not value.strip():
            raise PgnValidationError(f"missing required PGN tag: {name}")
    rules_value = tags["Rules"]
    try:
        if expected_variant is not None:
            registered = (variants or {}).get(expected_variant)
            ruleset = ruleset_for(
                registered.ruleset or registered.name
                if registered is not None
                else expected_variant
            )
            if ruleset.pgn_rules != rules_value:
                raise PgnValidationError(
                    f"tag Rules is {rules_value!r}, but variant {expected_variant!r} "
                    f"requires {ruleset.pgn_rules!r}"
                )
        else:
            ruleset = ruleset_for_rules(rules_value)
    except ConfigError as exc:
        raise PgnValidationError(str(exc)) from None
    variant_header = tags.get("Variant")
    if variant_header is not None and not ruleset.accepts_variant_header(variant_header):
        raise PgnValidationError(
            f"Variant tag {variant_header!r} disagrees with Rules {rules_value!r}"
        )
    return tags, ruleset


def _int_tag(tags: Mapping[str, str], name: str) -> int:
    """Parse a non-negative integer tag, rejecting junk and negative values."""
    raw = tags[name]
    try:
        value = int(raw)
    except ValueError:
        raise PgnValidationError(f"tag {name} is not an integer: {raw!r}") from None
    if value < 0:
        raise PgnValidationError(f"tag {name} must not be negative: {value}")
    return value


def _time_control_tag(tags: Mapping[str, str]) -> str | None:
    """Validate the lossless ``TimeControl`` tag and return its canonical form."""
    raw = tags.get("TimeControl", "")
    if not raw:
        return None
    try:
        control = time_control_from_tag(raw)
    except ClockError as exc:
        raise PgnValidationError(f"tag TimeControl is {raw!r}: {exc}") from None
    return time_control_tag(control)


def _check_expectations(
    tags: Mapping[str, str],
    expected: GameExpectations,
    numbers: Mapping[str, int],
    time_control: str | None,
    *,
    start_fen: str,
    rules: str | None = None,
) -> None:
    """Compare the PGN against the certificate it claims to belong to."""
    expected_rules = rules if rules is not None else variant_rules(expected.variant)
    if tags["Rules"] != expected_rules:
        raise PgnValidationError(
            f"tag Rules is {tags['Rules']!r}, but the certificate says {expected_rules!r}"
        )
    if start_fen != expected.start_fen:
        raise PgnValidationError(
            f"game starts from {start_fen!r}, but the certificate says {expected.start_fen!r}"
        )
    text_pairs = (
        ("MatchID", expected.match_id),
        ("SeatWhite", expected.seat_white),
        ("SeatBlack", expected.seat_black),
        ("EngineWhite", expected.engine_white),
        ("EngineBlack", expected.engine_black),
        ("OpeningHash", expected.opening_hash),
    )
    for name, wanted in text_pairs:
        actual = tags[name]
        if actual != wanted:
            raise PgnValidationError(
                f"tag {name} is {actual!r}, but the certificate says {wanted!r}"
            )
    if expected.time_control is not None and time_control != expected.time_control:
        raise PgnValidationError(
            f"tag TimeControl is {time_control!r}, but the certificate says "
            f"{expected.time_control!r}"
        )
    number_pairs = (
        ("Epoch", expected.epoch),
        ("RoundNumber", expected.round_number),
        ("OpeningID", expected.opening_id),
    )
    for tag_name, wanted_number in number_pairs:
        actual_number = numbers[tag_name]
        if actual_number != wanted_number:
            raise PgnValidationError(
                f"tag {tag_name} is {actual_number}, but the certificate says {wanted_number}"
            )


def _replay(
    game: chess.pgn.Game,
    params: NetworkParams,
    *,
    start_fen: str,
    rules: VariantRules,
) -> tuple[list[str], chess.Board]:
    """Replay the mainline, returning the canonical SAN list and final board.

    ``board.push`` happily accepts illegal moves, so legality is checked with
    ``is_legal`` before every push and SAN is generated from the live board.
    """
    board = rules.board(start_fen)
    san_moves: list[str] = []
    try:
        for move in game.mainline_moves():
            if board.ply() >= params.max_plies:
                raise PgnValidationError(f"game exceeds max_plies ({params.max_plies})")
            if not board.is_legal(move):
                raise PgnValidationError(f"illegal move at ply {board.ply() + 1}: {move.uci()}")
            san_moves.append(board.san(move))
            board.push(move)
    except PgnValidationError:
        raise
    except (ValueError, RuntimeError) as exc:
        raise PgnValidationError(f"cannot replay PGN: {exc}") from None
    return san_moves, board


def _check_outcome(
    board: chess.Board,
    result: GameResult,
    termination: Termination,
    resignation_check: Callable[[chess.Board], bool] | None,
) -> None:
    """Make the headers agree with the board, then the board agree with them."""
    outcome = board.outcome(claim_draw=False)
    if outcome is None:
        if termination is Termination.TIME_FORFEIT:
            if result.is_decisive:
                return
            if result is GameResult.DRAW and board.is_insufficient_material():
                return
            raise PgnValidationError(
                "a time forfeit must be decisive, or a draw when neither side has mating material"
            )
        if termination is not Termination.RESIGNATION:
            raise PgnValidationError(
                "the board has no terminal position; only Termination 'resignation' is "
                f"allowed, got {termination.value!r}"
            )
        if not result.is_decisive:
            raise PgnValidationError("a resignation must have a decisive Result")
        if resignation_check is not None and not resignation_check(board):
            raise PgnValidationError(
                "resignation rejected: the resignation policy does not consider the position lost"
            )
        # The side to move resigned, so the other side won.
        winner = GameResult.BLACK if board.turn == chess.WHITE else GameResult.WHITE
        if result is not winner:
            raise PgnValidationError(
                f"Result {result.value!r} does not match the resigning side "
                f"(expected {winner.value!r})"
            )
        return

    computed_result, computed_termination = outcome_result(outcome)
    if termination is not computed_termination:
        raise PgnValidationError(
            f"Termination header {termination.value!r} does not match the board "
            f"({computed_termination.value!r})"
        )
    if result is not computed_result:
        raise PgnValidationError(
            f"Result header {result.value!r} does not match the board ({computed_result.value!r})"
        )


def validate_pgn(  # noqa: C901  complexity 27
    pgn_text: str | bytes,
    *,
    params: NetworkParams,
    expected: GameExpectations | None = None,
    require_win: bool = False,
    resignation_check: Callable[[chess.Board], bool] | None = None,
    clock_evidence: object | None = None,
    variants: Mapping[str, VariantParams] | None = None,
) -> ParsedGame:
    """Validate untrusted PGN text and return a :class:`ParsedGame`.

    The steps mirror ``docs/design/PROTOCOL.md`` section 3: size and encoding, exactly
    one game, parser errors, a movetext that is only the moves and the result
    (no comments, annotations, variations or stray tokens), required and
    certificate tags, legality of every move, the opening prefix,
    result/termination agreement, and -- for a proof -- a decisive result of at
    least the variant's ``min_plies``.

    ``resignation_check`` is an optional hook: it receives the final board and
    must return ``True`` when the resigning side is lost. It is only called for
    games without a board outcome, and it is never a consensus rule -- a caller
    that passes nothing accepts the resignation as written.

    ``clock_evidence`` is the presence marker for a clocked proof. A
    ``time_forfeit`` PGN is accepted only when it is present; every other
    termination rejects it. The evidence itself is validated by
    :func:`sccp.protocol.clocks.verify_clock_evidence`, because clock arithmetic
    depends on witness keys and network policy that this module does not know.
    """
    text = _decode_text(pgn_text)
    size = len(text.encode("utf-8"))
    if size > params.max_pgn_bytes:
        raise PgnValidationError(
            f"PGN is {size} bytes; the cap for {params.network_id} is {params.max_pgn_bytes}"
        )
    if not text.strip():
        raise PgnValidationError("empty PGN: no game found")

    game = _read_single_game(text)
    if game.errors:
        details = "; ".join(str(error) for error in game.errors)
        raise PgnValidationError(f"PGN parse errors: {details}")

    expected_variant = expected.variant if expected is not None else None
    tags, ruleset = _require_tags(game, expected_variant, variants)
    variant = expected_variant if expected_variant is not None else ruleset.name
    try:
        registered = (variants or {}).get(variant)
        variant_params = registered if registered is not None else params.variant(variant)
    except ConfigError as exc:
        raise PgnValidationError(str(exc)) from None
    pinned_start = variant_params.start_fen
    requires_start_fen = ruleset.requires_start_fen or pinned_start is not None
    raw_fen = game.headers.get("FEN")
    try:
        if pinned_start is not None:
            if raw_fen is None:
                raise PgnValidationError(f"a {variant} PGN must carry its pinned FEN and SetUp")
            start_fen = normalise_token_start_fen(ruleset, raw_fen)
            expected_start = normalise_token_start_fen(ruleset, pinned_start)
            if start_fen != expected_start:
                raise PgnValidationError(
                    f"game starts from {start_fen!r}, but token {variant!r} pins {expected_start!r}"
                )
        else:
            start_fen = ruleset.normalise_start_fen(raw_fen)
    except ConfigError as exc:
        raise PgnValidationError(str(exc)) from None
    if not requires_start_fen and game.headers.get("SetUp") is not None:
        raise PgnValidationError(f"{variant} PGNs must not carry SetUp")
    if requires_start_fen:
        if raw_fen is None:
            raise PgnValidationError(f"a {variant} PGN must carry FEN and SetUp")
        if game.headers.get("SetUp") not in (None, "1"):
            raise PgnValidationError(f"a {variant} PGN must carry SetUp '1' with its FEN")
        castling = raw_fen.split()[2] if len(raw_fen.split()) >= 3 else ""
        if ruleset.shredder_castling and castling and any(letter in castling for letter in "KQkq"):
            raise PgnValidationError(
                f"a {variant} PGN must name its castling rights in Shredder-FEN "
                "(rook files, not KQkq)"
            )

    numbers = {name: _int_tag(tags, name) for name in ("Epoch", "RoundNumber", "OpeningID")}
    time_control = _time_control_tag(tags)
    declared_control = time_control_tag(time_control_for(variant_params))
    if time_control != declared_control:
        raise PgnValidationError(
            f"tag TimeControl is {time_control!r}, but variant {variant!r} declares "
            f"{declared_control!r}"
        )
    if expected is not None:
        _check_expectations(
            tags,
            expected,
            numbers,
            time_control,
            start_fen=start_fen,
            rules=variant_params.rules,
        )

    result = GameResult.parse(tags["Result"])
    if result is GameResult.UNFINISHED:
        raise PgnValidationError("unterminated game: Result '*' cannot be proven")
    termination = Termination.parse(tags["Termination"])
    if termination.value not in _PROOF_TERMINATIONS:
        raise PgnValidationError(f"Termination {termination.value!r} is not valid in a proof")
    time_forfeit = termination is Termination.TIME_FORFEIT
    if time_forfeit and time_control is None:
        raise PgnValidationError("a time-forfeit PGN needs a TimeControl tag")
    if time_forfeit and clock_evidence is None:
        raise PgnValidationError("a time-forfeit PGN needs clock_evidence")
    if clock_evidence is not None and not time_forfeit:
        raise PgnValidationError("clock_evidence is only valid for termination 'time_forfeit'")

    san_moves, final_board = _replay(game, params, start_fen=start_fen, rules=ruleset)
    if time_forfeit and not san_moves:
        raise PgnValidationError("a flag at ply 0 is a no-show, not a win")

    if expected is not None and expected.opening_moves:
        prefix = tuple(san_moves[: len(expected.opening_moves)])
        if prefix != expected.opening_moves:
            raise PgnValidationError(
                f"game does not follow opening line {expected.opening_id}: "
                f"expected {list(expected.opening_moves)}, got {list(prefix)}"
            )

    _check_outcome(final_board, result, termination, resignation_check)
    _require_plain_pgn(text, game)

    low_ply = len(san_moves) < variant_params.min_plies
    if require_win:
        if not result.is_decisive:
            raise PgnValidationError("draws are valid PGNs, but a proof needs a win")
        # No termination is exempt. A flag used to be: a clock can genuinely run
        # out on move two, so a time_forfeit PGN below the floor was accepted as
        # a proof with ``low_ply`` set (WHITEPAPER 8.4). On testnet that made the
        # cheapest win on the chain a stalled clock rather than a played game,
        # and the chain filled with 3- and 4-ply "wins". A flag short of the floor
        # now proves nothing, exactly like a short checkmate.
        if low_ply:
            raise PgnValidationError(
                f"game has {len(san_moves)} plies; a proof needs at least "
                f"{variant_params.min_plies}"
            )

    return ParsedGame(
        game_hash=canonical_game_hash(
            params.network_id,
            san_moves,
            result,
            start_fen=start_fen,
            variant=variant,
        ),
        pgn_text=text,
        san_moves=tuple(san_moves),
        final_board=final_board,
        result=result,
        termination=termination,
        tags=MappingProxyType(tags),
        start_fen=start_fen,
        time_control=time_control,
        low_ply=low_ply,
    )


def validate_pgn_file(
    path: Path,
    *,
    params: NetworkParams,
    expected: GameExpectations | None = None,
    require_win: bool = False,
    resignation_check: Callable[[chess.Board], bool] | None = None,
    clock_evidence: object | None = None,
) -> ParsedGame:
    """Read ``path`` as UTF-8 bytes and hand it to :func:`validate_pgn`."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise PgnValidationError(f"cannot read PGN file {path}: {exc}") from None
    return validate_pgn(
        data,
        params=params,
        expected=expected,
        require_win=require_win,
        resignation_check=resignation_check,
        clock_evidence=clock_evidence,
    )
