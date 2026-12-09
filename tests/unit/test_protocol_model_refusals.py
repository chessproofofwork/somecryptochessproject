"""The protocol models' own refusals (PROTOCOL.md section 8; audit T-01).

The pydantic models are the first line of the consensus surface: a time control
that reaches the ledger has already been accepted by ``TimeControl``, so the
mirror of ``clocks.validate_time_control`` here is not redundant. It is what makes
a hand-built control -- from a PGN tag, a token registration or a JSON payload --
fail at construction rather than at settlement.

``test_serialization.py`` covers canonical encoding; this module is the validation
half of the same models.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from sccp.protocol.models import Matchup, TimeControl, TimeControlPeriod


def test_a_control_may_not_use_an_increment_and_a_delay() -> None:
    with pytest.raises(ValidationError, match="not both"):
        TimeControl(initial_ms=60_000, increment_ms=1_000, delay_ms=1_000)


def test_periods_and_the_first_move_limit_arrive_together() -> None:
    """Either half alone is a control whose later periods never start, or start nowhere."""
    with pytest.raises(ValidationError, match="multi-period"):
        TimeControl(initial_ms=60_000, periods=(TimeControlPeriod(moves=20, initial_ms=1_000),))
    with pytest.raises(ValidationError, match="multi-period"):
        TimeControl(initial_ms=60_000, first_period_moves=40)
    with pytest.raises(ValidationError, match="not both"):
        TimeControl(
            initial_ms=60_000,
            first_period_moves=40,
            periods=(
                TimeControlPeriod(moves=20, initial_ms=1_000, increment_ms=1_000, delay_ms=1_000),
            ),
        )


def test_a_control_may_not_cover_more_moves_than_the_protocol_allows() -> None:
    with pytest.raises(ValidationError, match="ceiling"):
        TimeControl(
            initial_ms=60_000,
            first_period_moves=MAX_HALF_MOVES,
            periods=(TimeControlPeriod(moves=10, initial_ms=1_000),),
        )


def test_a_matchup_reports_its_seats_in_canonical_order() -> None:
    """Every digest that covers a matchup sorts the seats, so the accessor must too."""
    matchup = Matchup(
        network="devnet",
        match_id="ab" * 32,
        epoch=1,
        round=0,
        white="sccpt1zzz",
        black="sccpt1aaa",
    )
    assert matchup.seats == ("sccpt1aaa", "sccpt1zzz")


MAX_HALF_MOVES = 500
"""``MAX_PLIES_LIMIT // 2`` as the model's ceiling check reads it."""
