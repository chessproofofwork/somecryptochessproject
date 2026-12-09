"""The epoch beacon's refusal paths (PROTOCOL.md section 6; audit T-01).

The beacon decides who plays whom and from which opening, so every field of it is
either recomputed or rejected -- there is no "trusted input" in the structure. The
happy path and the drand mix live in ``test_drand.py`` and
``test_drand_consensus.py``; this module is the other half: one case per shape the
derivation and the verifier must refuse.

Each check is also *ordering*: the cheap shape checks run before the expensive
recomputation, so a malformed beacon is refused without hashing anything. That is
why the cases below assert a message rather than just an exception type.
"""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from sccp.config import NetworkParams
from sccp.errors import BeaconError
from sccp.protocol.beacon import (
    beacon_hash,
    commitment,
    derive_drand_round,
    epoch_reveals,
    median_time_past,
    reveal_for,
    validate_reveal,
    verify_beacon,
)
from sccp.protocol.models import Availability, Beacon

EPOCH = 3
NONCE = "11" * 32


def _availability(
    params: NetworkParams, address: str, *, nonce: str = NONCE, epoch: int = EPOCH
) -> Availability:
    """A commit-phase availability record, opened by ``nonce``."""
    return Availability(
        network=params.network_id,
        miner=address,
        epoch=epoch,
        max_games=3,
        commitment=commitment(address, epoch, nonce),
    )


def test_an_epoch_must_be_a_u64_integer() -> None:
    """``epoch`` is committed into a fixed-width field, so a bool is not an int here."""
    with pytest.raises(BeaconError, match="must be an integer"):
        commitment("sccpt1someone", True, NONCE)
    with pytest.raises(BeaconError, match=r"\[0, 2\*\*64 - 1\]"):
        commitment("sccpt1someone", -1, NONCE)
    with pytest.raises(BeaconError, match="must be a hex string"):
        commitment("sccpt1someone", 0, 7)  # type: ignore[arg-type]
    with pytest.raises(BeaconError, match="must be 32 bytes"):
        commitment("sccpt1someone", 0, "00")
    with pytest.raises(BeaconError, match="non-empty"):
        commitment("", 0, NONCE)


def test_a_beacon_network_must_be_a_short_ascii_id(
    protocol_params: NetworkParams, protocol_accounts: Mapping[str, object]
) -> None:
    """The network is length-prefixed into the digest, so its shape is part of the format."""
    address = protocol_accounts["alice"].address  # type: ignore[attr-defined]
    availability = {address: _availability(protocol_params, address)}
    for network in ("", "x" * 33, "d\u00e9vnet", "dev\x00net"):
        with pytest.raises(BeaconError):
            epoch_reveals(availability, [], network=network, epoch=EPOCH)


def test_a_drand_signature_must_be_a_48_byte_hex_string(protocol_params: NetworkParams) -> None:
    """quicknet publishes BLS12-381 points; a 32-byte digest would mix something else."""
    network = protocol_params.network_id
    with pytest.raises(BeaconError, match="drand_signature must be a hex string"):
        beacon_hash(network, EPOCH, "ab" * 32, (), drand_signature=7)  # type: ignore[arg-type]
    with pytest.raises(BeaconError, match="not valid hex"):
        beacon_hash(network, EPOCH, "ab" * 32, (), drand_signature="zz")
    with pytest.raises(BeaconError, match="48 bytes"):
        beacon_hash(network, EPOCH, "ab" * 32, (), drand_signature="00" * 32)


def test_a_reveal_must_match_the_availability_it_opens(
    protocol_params: NetworkParams, protocol_accounts: Mapping[str, object]
) -> None:
    """Reveal, commit and network are three separate bindings, each checked on its own."""
    alice = protocol_accounts["alice"].address  # type: ignore[attr-defined]
    bob = protocol_accounts["bob"].address  # type: ignore[attr-defined]
    availability = _availability(protocol_params, alice)
    reveal = reveal_for(availability, NONCE)

    other_network = reveal.model_copy(update={"network": "testnet"})
    with pytest.raises(BeaconError, match="does not match availability"):
        validate_reveal(other_network, availability)

    wrong_miner = reveal.model_copy(update={"miner": bob})
    with pytest.raises(BeaconError, match="miner does not match"):
        validate_reveal(wrong_miner, availability)

    wrong_epoch = reveal.model_copy(update={"epoch": EPOCH + 1})
    with pytest.raises(BeaconError, match="epoch"):
        validate_reveal(wrong_epoch, availability)

    wrong_nonce = reveal.model_copy(update={"nonce": "22" * 32})
    with pytest.raises(BeaconError, match="does not open commitment"):
        validate_reveal(wrong_nonce, availability)


def test_a_nonce_that_does_not_open_its_commitment_is_refused(
    protocol_params: NetworkParams, protocol_accounts: Mapping[str, object]
) -> None:
    alice = protocol_accounts["alice"].address  # type: ignore[attr-defined]
    with pytest.raises(BeaconError, match="nonce does not open"):
        reveal_for(_availability(protocol_params, alice), "22" * 32)


def test_an_epoch_holds_at_most_one_reveal_per_miner(
    protocol_params: NetworkParams, protocol_accounts: Mapping[str, object]
) -> None:
    """A second reveal is a second chance at the seed, which is the whole lottery."""
    alice = protocol_accounts["alice"].address  # type: ignore[attr-defined]
    availability = {alice: _availability(protocol_params, alice)}
    reveal = reveal_for(availability[alice], NONCE)
    with pytest.raises(BeaconError, match="duplicate reveal"):
        epoch_reveals(
            availability, [reveal, reveal], network=protocol_params.network_id, epoch=EPOCH
        )


def test_a_reveal_without_an_availability_commitment_is_refused(
    protocol_params: NetworkParams, protocol_accounts: Mapping[str, object]
) -> None:
    """Revealing for an epoch you never committed to is not a late commit, it is a skip."""
    alice = protocol_accounts["alice"].address  # type: ignore[attr-defined]
    bob = protocol_accounts["bob"].address  # type: ignore[attr-defined]
    availability = {alice: _availability(protocol_params, alice)}
    stranger = _availability(protocol_params, bob)
    with pytest.raises(BeaconError, match="no availability tx"):
        epoch_reveals(
            availability,
            [reveal_for(stranger, NONCE)],
            network=protocol_params.network_id,
            epoch=EPOCH,
        )


def test_a_drand_mix_needs_its_round_and_verifier(protocol_beacon: Beacon) -> None:
    """``drand_used`` is a commitment to use drand, so a half-filled mix is refused."""
    no_signature = protocol_beacon.model_copy(update={"drand_used": True})
    with pytest.raises(BeaconError, match="no signature"):
        verify_beacon(no_signature)

    no_round = protocol_beacon.model_copy(update={"drand_used": True, "drand_signature": "00" * 48})
    with pytest.raises(BeaconError, match="no round"):
        verify_beacon(no_round)

    signed_but_unused = protocol_beacon.model_copy(
        update={"drand_signature": "00" * 48, "drand_round": None}
    )
    with pytest.raises(BeaconError, match="drand_used is false"):
        verify_beacon(signed_but_unused)

    unsigned_with_round = protocol_beacon.model_copy(update={"drand_round": 7})
    with pytest.raises(BeaconError, match="drand_used is false"):
        verify_beacon(unsigned_with_round)


def test_a_drand_round_needs_an_integer_clock_and_period() -> None:
    """The round formula is arithmetic on three parameters, and all three are checked."""
    with pytest.raises(BeaconError, match="non-negative integer"):
        derive_drand_round(True)
    with pytest.raises(BeaconError, match="genesis time must be an integer"):
        derive_drand_round(1_700_000_000, genesis_time="then")  # type: ignore[arg-type]
    with pytest.raises(BeaconError, match="genesis time must not be negative"):
        derive_drand_round(1_700_000_000, genesis_time=-1)
    with pytest.raises(BeaconError, match="period must be an integer"):
        derive_drand_round(1_700_000_000, period_seconds=2.5)  # type: ignore[arg-type]
    with pytest.raises(BeaconError, match="period must be positive"):
        derive_drand_round(1_700_000_000, period_seconds=0)


def test_median_time_past_needs_integers() -> None:
    with pytest.raises(BeaconError, match="at least one timestamp"):
        median_time_past([])
    with pytest.raises(BeaconError, match="must be integers"):
        median_time_past([1, True])
    with pytest.raises(BeaconError, match="must not be negative"):
        median_time_past([1, -1])


def test_verify_beacon_rechecks_every_reveal(protocol_beacon: Beacon) -> None:
    """A verifier that trusts ``beacon.reveals`` is a verifier that trusts the prover."""
    reveal = protocol_beacon.reveals[0]
    duplicate = protocol_beacon.model_copy(update={"reveals": (*protocol_beacon.reveals, reveal)})
    with pytest.raises(BeaconError, match="duplicate reveal"):
        verify_beacon(duplicate)

    not_an_address = reveal.model_copy(update={"miner": "sccpt1nope"})
    with pytest.raises(BeaconError, match=r"is not a .* address"):
        verify_beacon(protocol_beacon.model_copy(update={"reveals": (not_an_address,)}))

    unopened = reveal.model_copy(update={"commitment": "ab" * 32})
    with pytest.raises(BeaconError, match="does not open its commitment"):
        verify_beacon(protocol_beacon.model_copy(update={"reveals": (unopened,)}))

    with pytest.raises(BeaconError, match="no availability tx"):
        verify_beacon(protocol_beacon, availability={})

    disagreeing = {item.miner: "ab" * 32 for item in protocol_beacon.reveals}
    with pytest.raises(BeaconError, match="does not match its availability tx"):
        verify_beacon(protocol_beacon, availability=disagreeing)
