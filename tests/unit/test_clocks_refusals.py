"""The clock rules' refusal paths (PROTOCOL.md sections 8.4-8.5; audit T-01).

Clocks are the one part of the protocol where a hostile player has a direct
incentive: a time forfeit is a win, and a flag receipt is a signed statement about
someone else's clock. So every check here is a *refusal that produces a verdict* --
the protocol must reject a fabricated control, a move bound to another match, or a
checkpoint signed twice by one witness, rather than settle a game on it.

``test_transcript.py`` and the timeout suites cover the accepted paths; this module
is their complement.
"""

from __future__ import annotations

import pytest

from sccp.crypto.address import encode_address
from sccp.crypto.pq import hybrid_keypair_from_seed
from sccp.errors import ClockError
from sccp.protocol.clocks import (
    FIXED_TIME_CONTROL,
    build_checkpoint,
    build_move_evidence,
    period_index,
    sign_checkpoint,
    time_control_from_tag,
    time_control_tag,
    validate_time_control,
    verify_checkpoint_signatures,
    verify_move_signature,
)
from sccp.protocol.models import (
    CheckpointSignature,
    MatchCertificate,
    SignedMove,
    TimeControl,
    TimeControlPeriod,
)


def _control(
    *,
    initial_ms: int = 60_000,
    increment_ms: int = 0,
    delay_ms: int = 0,
    first_period_moves: int | None = None,
    periods: tuple[TimeControlPeriod, ...] = (),
) -> TimeControl:
    """A control built past the model validators, for the rules the model cannot see."""
    return TimeControl.model_construct(
        initial_ms=initial_ms,
        increment_ms=increment_ms,
        delay_ms=delay_ms,
        first_period_moves=first_period_moves,
        periods=periods,
    )


def _key() -> str:
    """A well-formed hybrid public key, so the key check is not what fails."""
    return hybrid_keypair_from_seed(bytes([7]) * 32).public_key_hex


def test_a_control_may_use_an_increment_or_a_delay_but_not_both() -> None:
    """Both at once is not a stricter clock, it is an unpriced one."""
    with pytest.raises(ClockError, match="not both"):
        validate_time_control(_control(increment_ms=1_000, delay_ms=1_000), max_plies=100)
    with pytest.raises(ClockError, match="not both"):
        validate_time_control(
            _control(
                first_period_moves=10,
                periods=(
                    TimeControlPeriod.model_construct(
                        moves=10, initial_ms=1_000, increment_ms=1_000, delay_ms=1_000
                    ),
                ),
            ),
            max_plies=100,
        )


def test_the_periods_may_not_outlast_the_game() -> None:
    """A period nobody reaches would make the worst-case bound a fiction."""
    with pytest.raises(ClockError, match="above max_plies"):
        validate_time_control(
            _control(
                first_period_moves=40,
                periods=(TimeControlPeriod.model_construct(moves=40, initial_ms=1_000),),
            ),
            max_plies=100,
        )


def test_period_index_runs_off_the_end_of_the_last_period() -> None:
    """A ply past the final period is in the final period, not out of bounds."""
    control = _control(
        first_period_moves=10,
        periods=(
            TimeControlPeriod.model_construct(moves=5, initial_ms=1_000),
            TimeControlPeriod.model_construct(moves=5, initial_ms=1_000),
        ),
    )
    assert period_index(control, 0) == 0
    assert period_index(control, 2 * 10 + 2) == 1
    assert period_index(control, 10_000) == 2


@pytest.mark.parametrize(
    "tag",
    [
        "",
        "600+5:",
        ":600+5",
        "40/600+5",
        "600+5:20/1800+30",
        "40/600+5:1800+30",
        "0+0",
        "600+5d0",
    ],
)
def test_a_malformed_time_control_tag_is_refused(tag: str) -> None:
    """The tag is the only clock data in a PGN, so it is parsed strictly rather than loosely."""
    with pytest.raises(ClockError):
        time_control_from_tag(tag)


def test_a_well_formed_tag_round_trips() -> None:
    """The refusals above are one character away from a tag that does parse."""
    control = time_control_from_tag("40/5400+0:20/1800+30")
    assert control.first_period_moves == 40
    assert time_control_tag(control) == "40/5400+0:20/1800+30"
    assert time_control_from_tag("600+5") == FIXED_TIME_CONTROL.model_copy(
        update={"initial_ms": 600_000, "increment_ms": 5_000, "delay_ms": 0}
    )


def test_a_move_must_be_bound_to_its_own_certificate(
    protocol_certificate: MatchCertificate,
) -> None:
    """Seat, match, network and key are four bindings, checked before the move counts."""
    certificate = protocol_certificate
    move = SignedMove(
        network=certificate.network,
        match_id=certificate.match_id,
        seat=certificate.white,
        ply=len(certificate.opening.moves),
        san="Qh5",
        signature="00" * 64,
    )
    keys = {move.seat: _key()}

    def refuses(candidate: SignedMove, public_keys: dict[str, str]) -> str:
        with pytest.raises(ClockError) as caught:
            verify_move_signature(candidate, certificate=certificate, public_keys=public_keys)
        return str(caught.value)

    assert "certificate is for" in refuses(move.model_copy(update={"network": "mainnet"}), keys)
    assert "does not belong to this certificate" in refuses(
        move.model_copy(update={"match_id": "ab" * 32}), keys
    )
    assert "is not a seat of" in refuses(move.model_copy(update={"seat": "sccpt1nobody"}), keys)
    assert "no registered public key" in refuses(move, {})
    assert "malformed" in refuses(move, {move.seat: "00"})
    assert "invalid" in refuses(move, keys)


def test_a_checkpoint_signature_must_be_unique_per_witness() -> None:
    """A duplicated witness is not twice the evidence, and this is the check that says so."""
    keypair = hybrid_keypair_from_seed(bytes([9]) * 32)
    address = encode_address(keypair.public_key_bytes, "devnet")
    keys = {address: keypair.public_key_hex}
    empty = build_checkpoint(
        network="devnet", kind="clock", match_id="ab" * 32, ply=5, root="cd" * 32, signers=()
    )
    with pytest.raises(ClockError, match="at least one"):
        verify_checkpoint_signatures(empty, public_keys={}, quorum=0)

    signed = build_checkpoint(
        network="devnet",
        kind="clock",
        match_id="ab" * 32,
        ply=5,
        root="cd" * 32,
        signers=((address, keypair),),
    )
    assert verify_checkpoint_signatures(signed, public_keys=keys, quorum=1) == frozenset({address})

    entry = signed.witnesses[0]
    duplicate = signed.model_copy(update={"witnesses": (entry, entry)})
    with pytest.raises(ClockError, match="more than once"):
        verify_checkpoint_signatures(duplicate, public_keys=keys, quorum=1)

    not_hex = signed.model_copy(
        update={
            "witnesses": (CheckpointSignature.model_construct(witness=address, signature="zz"),)
        }
    )
    with pytest.raises(ClockError, match="not valid hex"):
        verify_checkpoint_signatures(not_hex, public_keys=keys, quorum=1)


def test_an_empty_move_stream_cannot_prove_a_refused_checkmate(
    protocol_certificate: object,
) -> None:
    """Evidence for a move that never happened is not evidence."""
    opening = protocol_certificate.opening.moves  # type: ignore[attr-defined]
    with pytest.raises(ClockError, match="at least one post-opening move"):
        build_move_evidence(protocol_certificate, opening, ())  # type: ignore[arg-type]


def test_a_witness_cannot_sign_one_checkpoint_twice() -> None:
    keypair = hybrid_keypair_from_seed(bytes([9]) * 32)
    checkpoint = build_checkpoint(
        network="devnet", kind="moves", match_id="ab" * 32, ply=1, root="cd" * 32, signers=()
    )
    once = sign_checkpoint(checkpoint, keypair, witness="sccpt1alice")
    with pytest.raises(ClockError, match="already signed"):
        sign_checkpoint(once, keypair, witness="sccpt1alice")
