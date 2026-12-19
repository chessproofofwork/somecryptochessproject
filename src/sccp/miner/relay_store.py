"""JSON-store helpers for the relay's persisted sessions.

These are the pieces of the session store that translate between a live
:class:`~sccp.protocol.clocks.MatchClock` and its JSON representation, order and
prune closed sessions, and write the document atomically. Keeping them separate
from the relay's pairing and HTTP code gives the store a seam to grow along
without adding to :mod:`sccp.miner.matchmaker`.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping, MutableMapping
from enum import StrEnum
from pathlib import Path
from typing import Protocol, TypeVar

from sccp.errors import RelayError
from sccp.protocol.clocks import DEFAULT_LAG_GRACE_MS, MatchClock
from sccp.protocol.models import Matchup, TimeControl

CLOSED_SESSION_HISTORY = 64
"""Closed sessions the relay keeps in memory and in its store.

The relay rewrites the whole store on every join, move, result and flag. Keeping
every finished game forever made each write grow with the chain's history: on
the testnet with thousands of finished sessions the JSON dump was tens of
megabytes, every mutation held the relay lock for seconds, and miners' moves
queued long enough for the 10-minute clock to run out after a handful of plies.
Only the most recent closed sessions are needed for co-signing, a transcript
fetch and the Play page; older games are already settled on chain. Pending and
active sessions are never pruned.
"""


class SessionStatus(StrEnum):
    """Lifecycle of one relay session."""

    PENDING = "pending"
    ACTIVE = "active"
    FINISHED = "finished"
    ABANDONED = "abandoned"


class StoredSession(Protocol):
    """The parts of a relay session the store orders, prunes and persists."""

    status: SessionStatus
    last_seen_at: int
    matchup: Matchup


SessionT = TypeVar("SessionT", bound=StoredSession)


def close_session(
    sessions: Mapping[str, SessionT],
    session: SessionT,
    status: SessionStatus,
    *,
    now: int,
) -> None:
    """Mark a session closed and stamp it after every already-closed one.

    ``last_seen_at`` has one-second resolution, so two games finishing in the
    same second would otherwise tie and prune arbitrarily. A closed session is
    never reaped or reopened, so moving its stamp forward past the newest closed
    session keeps a strict finish order without adding a field to the store.
    """
    newest = max(
        (
            item.last_seen_at
            for item in sessions.values()
            if item.status in (SessionStatus.FINISHED, SessionStatus.ABANDONED)
        ),
        default=0,
    )
    session.last_seen_at = max(now, newest + 1)
    session.status = status


def prune_closed_sessions(sessions: MutableMapping[str, SessionT]) -> bool:
    """Drop the oldest closed sessions past :data:`CLOSED_SESSION_HISTORY`.

    Only a finished or abandoned session is a candidate: a pending or active
    match is still somebody's game, whatever its age. Returns whether any
    session was removed so a loaded store can be rewritten once instead of at
    the next unrelated mutation.
    """
    closed = sorted(
        (
            session
            for session in sessions.values()
            if session.status in (SessionStatus.FINISHED, SessionStatus.ABANDONED)
        ),
        key=lambda session: (session.last_seen_at, session.matchup.match_id),
    )
    excess = len(closed) - CLOSED_SESSION_HISTORY
    if excess <= 0:
        return False
    for session in closed[:excess]:
        del sessions[session.matchup.match_id]
    return True


def compact_loaded_store(
    sessions: MutableMapping[str, SessionT],
    persist: Callable[[], None],
) -> None:
    """Prune an over-full loaded store and rewrite it once.

    An older relay may leave thousands of finished sessions on disk; compacting
    them at startup keeps the first mutation from paying for the same full-store
    dump that wedged the relay.
    """
    if prune_closed_sessions(sessions):
        persist()


def write_store(path: Path, document: Mapping[str, object]) -> None:
    """Write the relay's JSON store atomically, private to the service account.

    The temporary file is created with the final mode so the rename never
    widens the permissions of a store that holds live match sessions and their
    receipts.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = path.with_name(path.name + ".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(document, sort_keys=True, indent=2) + "\n")
        os.chmod(temporary, 0o600)
        temporary.replace(path)
    except OSError as exc:
        raise RelayError(f"cannot write relay store {path}: {exc}") from None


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
