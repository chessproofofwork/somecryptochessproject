"""The variant registry: the parameter layer's leaf module (audit D-09).

:mod:`sccp.config` has to validate a network's variants, so it needs a registry.
It does *not* need a chess engine: what it validates is metadata (which PGN
``Rules`` tag a variant declares, whether a token's opening line fits, how a
pinned start FEN is spelled), and each of those questions is answered by calling
into the ruleset's own board factory. So the registry -- the
:class:`VariantRules` dataclass, the built-in entries and the lookup functions --
lives here with no third-party imports, and the *implementations* (python-chess
board classes, the opening book) live in :mod:`sccp.chess.rulesets`, which
registers them at import.

The dependency points one way twice over: ``config`` -> ``variants`` (here) and
``chess`` -> ``config``. Importing the parameter layer therefore no longer loads
python-chess, which matters because most of the package imports it.

The built-in entries below are registered with *lazy* implementations: the first
call that actually needs a board imports :mod:`sccp.chess.rulesets`, which
re-registers both entries with the real factories. A caller that never builds a
board never pays for one.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from sccp.errors import ConfigError

if TYPE_CHECKING:  # a board is duck-typed at runtime; only the annotation needs chess
    import chess

STANDARD_VARIANT: Final = "standard"
"""The native ZQWX variant. It is first in every network's variant list."""

CHESS960_VARIANT: Final = "chess960"
"""Fischer Random: the same pieces, a shuffled back rank and 960 start positions."""

CHESS960_POSITIONS: Final = 960
"""Number of legal Fischer Random start positions."""

_MOVE_NUMBER_PATTERN: Final = re.compile(r"^(?:[0-9]+\.+|\.\.\.)$")
_RESULT_TOKENS: Final = frozenset({"1-0", "0-1", "1/2-1/2", "*"})


def canonical_fen_text(fen: str) -> str:
    """Canonicalise a FEN without its move counters.

    Some python-chess variants keep extra state in the FEN (Crazyhouse pockets,
    Three-check counters), so only the trailing halfmove/fullmove pair is
    dropped. Everything before it participates in the comparison.
    """
    fields = fen.split()
    if len(fields) < 4:
        raise ConfigError("not a FEN")
    if len(fields) >= 7:
        return " ".join(fields[:5]) + " 0 1"
    return " ".join(fields[:4]) + " 0 1"


def _no_board(fen: str | None = None) -> chess.Board:
    """Default factory for a ruleset with no implementation registered."""
    raise ConfigError(
        "this variant ruleset has no board factory; register one with "
        "sccp.chess.rulesets.register_variant_rules"
    )


def _no_start_fen(fen: str | None = None) -> str:
    """Default normaliser for a ruleset with no implementation registered."""
    raise ConfigError(
        "this variant ruleset has no start-position normaliser; register one with "
        "sccp.chess.rulesets.register_variant_rules"
    )


@dataclass(frozen=True, slots=True)
class StartPosition:
    """A deterministic start position selected from the beacon.

    A ruleset whose start is not the ordinary initial position returns one of
    these instead of an opening-book line. ``moves`` is empty for the variants
    that ship today; a ruleset may still attach a short forced prefix.
    """

    line_id: int
    start_fen: str
    moves: tuple[str, ...] = ()
    book_version: str = "none"


@dataclass(frozen=True, slots=True)
class VariantRules:
    """Everything the protocol needs to know about one chess ruleset.

    ``name`` is the network variant name (``certificate.variant``).
    ``pgn_rules`` is the PGN ``Rules`` tag. ``board`` receives an already
    normalised start FEN and must return a board that replays the game.
    ``normalise_start_fen`` validates the PGN's optional ``FEN`` header and
    returns the canonical form the certificate carries.

    ``pgn_variant_tags`` lists acceptable ``Variant`` header values; ``None``
    accepts any value, while an empty set accepts only an absent header.
    ``pgn_variant_header`` is the canonical value a new certificate emits.
    """

    name: str
    pgn_rules: str
    board: Callable[[str], chess.Board] = _no_board
    normalise_start_fen: Callable[[str | None], str] = _no_start_fen
    pgn_variant_tags: frozenset[str] | None = frozenset()
    pgn_variant_header: str | None = None
    """Canonical ``Variant`` header to emit, or ``None`` to omit it."""
    chess960: bool = False
    requires_start_fen: bool = False
    shredder_castling: bool = False
    allow_book_moves: bool = True
    start_selector: Callable[[bytes | str, str], StartPosition] | None = None
    description: str = ""

    def accepts_variant_header(self, value: str) -> bool:
        """Whether a PGN ``Variant`` header agrees with this ruleset."""
        return self.pgn_variant_tags is None or value in self.pgn_variant_tags


_REGISTRY: dict[str, VariantRules] = {}

_IMPLEMENTATIONS_LOADING: bool = False
_IMPLEMENTATIONS_LOADED: bool = False


def load_implementations() -> None:
    """Import the board implementations once, on first use.

    Deliberately lazy: :mod:`sccp.config` builds a ``NetworkParams`` at import
    time and asks the registry a *metadata* question, which must not drag a game
    engine into a process that only wanted ``block_time_seconds``. The import is
    re-entrant-safe because the flag is set before it happens.
    """
    global _IMPLEMENTATIONS_LOADING, _IMPLEMENTATIONS_LOADED
    if _IMPLEMENTATIONS_LOADED or _IMPLEMENTATIONS_LOADING:
        return
    _IMPLEMENTATIONS_LOADING = True
    try:
        import sccp.chess.rulesets  # noqa: F401  -- registers the board factories
    finally:
        _IMPLEMENTATIONS_LOADING = False
        _IMPLEMENTATIONS_LOADED = True


def _lazy_board(name: str) -> Callable[[str], chess.Board]:
    """A stand-in factory that loads the real one, then delegates to it."""

    def build(fen: str) -> chess.Board:
        load_implementations()
        rules = ruleset_for(name)
        if rules.board is build:  # pragma: no cover - only when the import failed
            raise ConfigError(f"variant ruleset {name!r} has no board implementation")
        return rules.board(fen)

    return build


def _lazy_start_fen(name: str) -> Callable[[str | None], str]:
    """A stand-in normaliser that loads the real one, then delegates to it."""

    def normalise(fen: str | None = None) -> str:
        load_implementations()
        rules = ruleset_for(name)
        if rules.normalise_start_fen is normalise:  # pragma: no cover - failed import
            raise ConfigError(f"variant ruleset {name!r} has no start-position normaliser")
        return rules.normalise_start_fen(fen)

    return normalise


def register_variant_rules(rules: VariantRules, *, replace: bool = False) -> VariantRules:
    """Register a ruleset for a token's ``VariantParams.rules``.

    Registration is explicit because a verifier must know the rules before it
    can validate a certificate. Re-registering an existing name is refused
    unless ``replace`` is true, so a typo cannot silently change consensus.
    """
    if not rules.name or not rules.pgn_rules:
        raise ConfigError("a variant ruleset needs a name and a PGN Rules value")
    if rules.name in _REGISTRY and not replace:
        raise ConfigError(f"variant ruleset {rules.name!r} is already registered")
    _REGISTRY[rules.name] = rules
    return rules


def ruleset_for(name: str) -> VariantRules:
    """Return the registered ruleset for variant ``name``."""
    try:
        return _REGISTRY[name]
    except KeyError:
        known = ", ".join(sorted(_REGISTRY)) or "none"
        raise ConfigError(f"unknown variant {name!r}; known variants: {known}") from None


def registered_rulesets() -> tuple[VariantRules, ...]:
    """Every registered ruleset, in registration order."""
    return tuple(_REGISTRY.values())


def registered_variants() -> tuple[str, ...]:
    """Every registered variant name, in registration order."""
    return tuple(_REGISTRY)


def ruleset_for_rules(pgn_rules: str) -> VariantRules:
    """Map a PGN ``Rules`` tag back to a registered variant.

    Built-in variants win when two rulesets share a tag. A token that reuses
    ``Rules: chess`` for an alternative start position should always verify with
    a certificate expectation, which names the variant explicitly.
    """
    matches = [rules for rules in _REGISTRY.values() if rules.pgn_rules == pgn_rules]
    if not matches:
        known = ", ".join(sorted({rules.pgn_rules for rules in _REGISTRY.values()}))
        raise ConfigError(f"unsupported Rules tag {pgn_rules!r}; expected one of: {known}")
    for rules in matches:
        if rules.name in (STANDARD_VARIANT, CHESS960_VARIANT):
            return rules
    return matches[0]


def is_registered_ruleset(name: str) -> bool:
    """True when ``name`` has a registered ruleset."""
    return name in _REGISTRY


def supported_rules() -> frozenset[str]:
    """Every PGN ``Rules`` value a registered ruleset may name."""
    return frozenset(rules.pgn_rules for rules in _REGISTRY.values())


def normalise_token_start_fen(ruleset: VariantRules | str, fen: str) -> str:
    """Canonicalise a fixed token start FEN for ``ruleset``.

    A token may pin the position its games start from instead of using the
    ruleset's own initial position or a beacon-selected one. The position must be
    a legal board with at least one move available; its halfmove and fullmove
    counters are discarded so every node stores and certificates the same
    spelling. A pinned position takes precedence over a ruleset's beacon
    ``start_selector``, which is how a Chess960 token can fix one layout.
    """
    rules = ruleset_for(ruleset) if isinstance(ruleset, str) else ruleset
    if not isinstance(fen, str) or not fen.strip():
        raise ConfigError("a token start FEN must be a non-empty string")
    try:
        board = rules.board(fen)
    except (ValueError, RuntimeError) as exc:
        raise ConfigError(f"invalid token start FEN {fen!r}: {exc}") from None
    if not board.is_valid():
        raise ConfigError(f"invalid token start FEN {fen!r}: the position is not legal")
    if board.is_game_over(claim_draw=False):
        raise ConfigError(f"token start FEN {fen!r} is already terminal")
    raw = board.shredder_fen() if rules.shredder_castling else board.fen()
    return canonical_fen_text(raw)


def canonical_opening_line(
    ruleset_name: str,
    moves: str | Iterable[str],
    *,
    start_fen: str | None = None,
) -> tuple[str, ...]:
    """Replay a token's opening line and return canonical SAN.

    A registration may spell its opening as SAN or UCI, with or without move
    numbers. The chain stores SAN because that is what a transcript carries, so
    the same replay rule decides the stored form and validates it. ``start_fen``
    replays against a token's pinned start instead of the ruleset's fixed one.
    Raises :class:`ConfigError` when the line is not legal for the named ruleset.
    """
    rules = ruleset_for(ruleset_name)
    start = (
        normalise_token_start_fen(rules, start_fen)
        if start_fen is not None
        else rules.normalise_start_fen(None)
    )
    board = rules.board(start)
    tokens = moves.split() if isinstance(moves, str) else list(moves)
    line: list[str] = []
    for raw in tokens:
        token = raw.strip()
        if not token or _MOVE_NUMBER_PATTERN.match(token) or token in _RESULT_TOKENS:
            continue
        try:
            move = board.parse_san(token)
        except ValueError:
            try:
                move = board.parse_uci(token)
            except ValueError:
                raise ConfigError(
                    f"{token!r} is not a legal move for ruleset {ruleset_name!r}"
                ) from None
        line.append(board.san(move))
        board.push(move)
    if not line:
        raise ConfigError("an opening line needs at least one move")
    return tuple(line)


def opening_line_fits(
    ruleset: VariantRules,
    moves: Iterable[str],
    *,
    start_fen: str | None = None,
) -> bool:
    """Whether ``moves`` is a legal book prefix under ``ruleset``.

    A network book is written for standard chess. Registered tokens may reuse a
    ruleset whose fixed position or victory condition rejects some of those
    lines, so the relay and verifier both ask this question before accepting a
    selected line. ``start_fen`` checks the prefix from a token's pinned start
    instead of the ruleset's fixed one.
    """
    line = tuple(moves)
    if line and not ruleset.allow_book_moves:
        return False
    try:
        start = (
            normalise_token_start_fen(ruleset, start_fen)
            if start_fen is not None
            else ruleset.normalise_start_fen(None)
        )
        board = ruleset.board(start)
    except (ConfigError, ValueError):
        return False
    for san in line:
        if board.is_game_over(claim_draw=False):
            return False
        try:
            move = board.parse_san(san)
        except ValueError:
            return False
        board.push(move)
    return not board.is_game_over(claim_draw=False)


def start_position_for(variant: str, beacon: bytes | str, match_id: str) -> StartPosition | None:
    """Return the beacon-selected start for ``variant``, or ``None`` for a book.

    The selected FEN is canonicalised through the ruleset so a relay and a
    verifier cannot disagree about its spelling.
    """
    rules = ruleset_for(variant)
    selector = rules.start_selector
    if selector is None:
        load_implementations()
        rules = ruleset_for(variant)
        selector = rules.start_selector
    if selector is None:
        return None
    selected = selector(beacon, match_id)
    canonical = rules.normalise_start_fen(selected.start_fen)
    return StartPosition(
        line_id=selected.line_id,
        start_fen=canonical,
        moves=selected.moves,
        book_version=selected.book_version,
    )


# Built-in metadata. The implementations arrive with sccp.chess.rulesets, which
# re-registers both entries with replace=True; until then a call that needs a
# board loads it through the stand-ins above.
register_variant_rules(
    VariantRules(
        name=STANDARD_VARIANT,
        pgn_rules="chess",
        board=_lazy_board(STANDARD_VARIANT),
        normalise_start_fen=_lazy_start_fen(STANDARD_VARIANT),
        pgn_variant_tags=frozenset({"Standard", "Chess"}),
        description="Ordinary chess from the initial position with an opening book.",
    )
)

register_variant_rules(
    VariantRules(
        name=CHESS960_VARIANT,
        pgn_rules="chess960",
        board=_lazy_board(CHESS960_VARIANT),
        normalise_start_fen=_lazy_start_fen(CHESS960_VARIANT),
        pgn_variant_tags=frozenset({"Chess960", "Fischerandom", "Fischer Random"}),
        pgn_variant_header="Chess960",
        chess960=True,
        requires_start_fen=True,
        shredder_castling=True,
        allow_book_moves=False,
        description="Fischer Random from a beacon-selected back rank.",
    )
)


__all__ = [
    "CHESS960_POSITIONS",
    "CHESS960_VARIANT",
    "STANDARD_VARIANT",
    "StartPosition",
    "VariantRules",
    "canonical_opening_line",
    "is_registered_ruleset",
    "load_implementations",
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
