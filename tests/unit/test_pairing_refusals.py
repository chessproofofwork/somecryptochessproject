"""The pairing rules' refusal paths (PROTOCOL.md section 7; audit T-01).

Pairing is a pure function of the roster, the beacon and the round, and every
input to it is written by someone else: the roster by the miners, the beacon by
the commit-reveal, the quotas by the caller. A pairing that silently accepts a
malformed roster produces an assignment two different nodes would disagree
about, so each argument is checked before the schedule is built.

``test_pairing.py`` covers the schedule itself (quotas, variants, determinism);
this module is the other half.
"""

from __future__ import annotations

import pytest

from sccp.errors import PairingError
from sccp.protocol.pairing import (
    RosterEntry,
    match_id,
    pair,
    pairing_score,
    verify_pairing,
    white_seat,
)

BEACON = bytes.fromhex("ab" * 32)
SEATS = ("sccpt1alice", "sccpt1bob")


def _roster(*entries: RosterEntry) -> list[RosterEntry]:
    return list(entries)


def test_round_numbers_must_be_u64_integers() -> None:
    """A round is committed into eight bytes, so the type and the range are both part of it."""
    with pytest.raises(PairingError, match="must be an integer"):
        pairing_score("devnet", BEACON, True, "sccpt1alice")
    with pytest.raises(PairingError, match=r"\[0, 2\*\*64 - 1\]"):
        pairing_score("devnet", BEACON, -1, "sccpt1alice")
    with pytest.raises(PairingError, match=r"\[0, 2\*\*64 - 1\]"):
        pairing_score("devnet", BEACON, 2**64, "sccpt1alice")


def test_a_roster_entry_must_be_a_matchable_seat() -> None:
    """Three ways a roster is not a roster: wrong type, no address, no games allowed."""
    with pytest.raises(PairingError, match="must be RosterEntry"):
        pair(
            ["sccpt1alice"],  # type: ignore[list-item]
            BEACON,
            network="devnet",
            epoch=1,
            round_number=0,
            rounds_per_epoch=1,
        )
    with pytest.raises(PairingError, match="non-empty address"):
        pair(
            _roster(RosterEntry("")),
            BEACON,
            network="devnet",
            epoch=1,
            round_number=0,
            rounds_per_epoch=1,
        )
    with pytest.raises(PairingError, match="at least one game"):
        pair(
            _roster(RosterEntry("sccpt1alice", max_games=0)),
            BEACON,
            network="devnet",
            epoch=1,
            round_number=0,
            rounds_per_epoch=1,
        )


def test_a_match_needs_two_distinct_seats() -> None:
    with pytest.raises(PairingError, match="exactly two seats"):
        match_id("devnet", 1, 0, SEATS[:1])
    with pytest.raises(PairingError, match="must be distinct"):
        match_id("devnet", 1, 0, (SEATS[0], SEATS[0]))


def test_a_colour_draw_needs_a_32_byte_beacon_and_two_seats() -> None:
    """The draw reads the first eight bytes, so a short beacon would draw from padding."""
    with pytest.raises(PairingError, match="beacon must be bytes"):
        white_seat("ab" * 32, "00" * 32, SEATS)  # type: ignore[arg-type]
    with pytest.raises(PairingError, match="32 bytes"):
        white_seat(b"ab", "00" * 32, SEATS)
    with pytest.raises(PairingError, match="exactly two seats"):
        white_seat(BEACON, "00" * 32, SEATS[:1])
    with pytest.raises(PairingError, match="must be distinct"):
        white_seat(BEACON, "00" * 32, (SEATS[0], SEATS[0]))


def test_pairing_needs_a_beacon_a_network_and_a_schedule() -> None:
    roster = _roster(*[RosterEntry(seat) for seat in SEATS])
    with pytest.raises(PairingError, match="beacon must be bytes"):
        pair(roster, "ab" * 32, network="devnet", epoch=1, round_number=0, rounds_per_epoch=1)  # type: ignore[arg-type]
    with pytest.raises(PairingError, match="32 bytes"):
        pair(roster, b"", network="devnet", epoch=1, round_number=0, rounds_per_epoch=1)
    with pytest.raises(PairingError, match="non-empty string"):
        pair(roster, BEACON, network="", epoch=1, round_number=0, rounds_per_epoch=1)
    with pytest.raises(PairingError, match="rounds_per_epoch must be an integer"):
        pair(roster, BEACON, network="devnet", epoch=1, round_number=0, rounds_per_epoch=True)
    with pytest.raises(PairingError, match="at least 1"):
        pair(roster, BEACON, network="devnet", epoch=1, round_number=0, rounds_per_epoch=0)


def test_explicit_quotas_must_name_roster_members_and_be_non_negative() -> None:
    """An override is still checked: a typo in an address would otherwise be a benched seat."""
    roster = _roster(*[RosterEntry(seat) for seat in SEATS])
    with pytest.raises(PairingError, match="outside the roster"):
        pair(
            roster,
            BEACON,
            network="devnet",
            epoch=1,
            round_number=0,
            rounds_per_epoch=1,
            quotas={SEATS[0]: 1, "sccpt1stranger": 1},
        )
    with pytest.raises(PairingError, match="non-negative integer"):
        pair(
            roster,
            BEACON,
            network="devnet",
            epoch=1,
            round_number=0,
            rounds_per_epoch=1,
            quotas={SEATS[0]: -1, SEATS[1]: 1},
        )


def test_a_malformed_roster_makes_verify_pairing_false_rather_than_raising() -> None:
    """``verify_pairing`` is asked by verifiers holding untrusted rosters, so it answers."""
    roster = _roster(*[RosterEntry(seat) for seat in SEATS])
    good = pair(roster, BEACON, network="devnet", epoch=1, round_number=0, rounds_per_epoch=1)[0]
    assert verify_pairing(good, roster, BEACON, rounds_per_epoch=1) is True
    broken = _roster(RosterEntry(SEATS[0], max_games=0), RosterEntry(SEATS[1]))
    assert verify_pairing(good, broken, BEACON, rounds_per_epoch=1) is False
