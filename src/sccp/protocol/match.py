"""The match-session wire models (PROTOCOL.md sections 5.7 and 8.4).

:class:`MatchView` is the public state of a session and :class:`ClockBundle` is
everything a relay observed about one match's clock -- the
``clock_evidence.receipts`` payload of a timeout claim, which a witness signs and
consensus parses. Both are protocol types, so they live beside the other wire
models rather than inside a relay application (audit D-12): a witness or a node
implements the format without importing FastAPI or a chess engine.

They are re-exported from :mod:`sccp.miner.matchmaker` for compatibility with the
relay's own callers.
"""

from __future__ import annotations

from pydantic import Field

from sccp.config import MAX_CLOCK_MS
from sccp.protocol.clocks import FIXED_TIME_CONTROL
from sccp.protocol.models import (
    Color,
    FlagReceipt,
    GameResult,
    MatchCertificate,
    Matchup,
    MoveReceipt,
    ProtocolModel,
    StreamCheckpoint,
    TimeControl,
)

__all__ = ["ClockBundle", "MatchView"]


class MatchView(ProtocolModel):
    """The public state of a session, including its live clocks.

    ``white_ms``/``black_ms`` are the relay's authoritative view at response
    time; ``turn`` and ``last_ply`` say whose clock is running and how many
    plies (including the opening prefix) have been played. ``flagged`` is set
    once a clock reached zero, and ``receipts`` counts the signed move receipts
    the relay holds (fetch ``/v1/matches/{id}/receipts`` for the objects).
    """

    matchup: Matchup
    status: str
    san_moves: tuple[str, ...]
    certificate: MatchCertificate
    result: GameResult | None = None
    pgn: str | None = None
    time_control: TimeControl = Field(default_factory=lambda: FIXED_TIME_CONTROL)
    white_ms: int = Field(default=FIXED_TIME_CONTROL.initial_ms, ge=0, le=MAX_CLOCK_MS)
    black_ms: int = Field(default=FIXED_TIME_CONTROL.initial_ms, ge=0, le=MAX_CLOCK_MS)
    turn: Color = "white"
    last_ply: int = Field(default=0, ge=0)
    flagged: Color | None = None
    receipts: int = Field(default=0, ge=0)


class ClockBundle(ProtocolModel):
    """Everything the relay observed about one match's clock.

    ``receipts`` covers every post-opening ply in order, so the tuple is exactly
    the ``clock_evidence.receipts`` list of a timeout claim. ``flag`` is the
    signed flag receipt once a clock reached zero. Both are witness-signed by
    the relay when it runs with a witness key, and the receipts carry no witness
    signatures at all when it does not (a relay may observe without attesting).
    """

    match_id: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    time_control: TimeControl
    turn: Color
    white_ms: int = Field(ge=0, le=MAX_CLOCK_MS)
    black_ms: int = Field(ge=0, le=MAX_CLOCK_MS)
    last_ply: int = Field(ge=0)
    started: bool
    receipts: tuple[MoveReceipt, ...] = ()
    flag: FlagReceipt | None = None
    checkpoint: StreamCheckpoint | None = None
    """The relay hybrid signature over the evidence root, when it has a key."""
