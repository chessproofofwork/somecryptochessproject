"""JSON-store helpers for the relay's persisted sessions.

These are the pieces of the session store that translate between a live
:class:`~sccp.protocol.clocks.MatchClock` and its JSON representation. Keeping
them separate from the relay's pairing and HTTP code gives the store a seam to
grow along without adding to :mod:`sccp.miner.matchmaker`.
"""

from __future__ import annotations

from collections.abc import Mapping

from sccp.errors import RelayError
from sccp.protocol.clocks import DEFAULT_LAG_GRACE_MS, MatchClock
from sccp.protocol.models import TimeControl


def clock_to_document(clock: MatchClock | None) -> dict[str, object] | None:
    """Serialize a live clock for the JSON store."""
    if clock is None:
        return None
    return {
        "white_ms": clock.white_ms,
        "black_ms": clock.black_ms,
        "turn": clock.turn,
        "turn_started_at_ms": clock.turn_started_at_ms,
        "lag_grace_ms": clock.lag_grace_ms,
        "started": clock.started,
        "ply": clock.ply,
    }


def clock_from_document(document: object, control: TimeControl) -> MatchClock | None:
    """Rebuild a clock from the JSON store, rejecting nonsense values."""
    if document is None:
        return None
    if not isinstance(document, Mapping):
        raise RelayError("stored match clock is malformed")
    turn = document.get("turn")
    if turn not in ("white", "black"):
        raise RelayError("stored match clock has an invalid turn")
    try:
        ply = int(document.get("ply", 0))
        if ply < 0:
            raise ValueError("ply must not be negative")
        return MatchClock(
            control=control,
            white_ms=int(document["white_ms"]),
            black_ms=int(document["black_ms"]),
            turn=turn,
            turn_started_at_ms=int(document["turn_started_at_ms"]),
            lag_grace_ms=int(document.get("lag_grace_ms", DEFAULT_LAG_GRACE_MS)),
            started=bool(document.get("started", True)),
            ply=ply,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise RelayError(f"stored match clock is invalid: {exc}") from None
