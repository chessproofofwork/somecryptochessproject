"""Unit tests for network parameters."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from sccp.config import (
    BLOCK_ENVELOPE_BYTES,
    C960,
    C960_VARIANT,
    DEVNET,
    MAINNET,
    MAX_TOKEN_OPENING_PLIES,
    NETWORKS,
    PROOF_ENVELOPE_BYTES,
    TESTNET,
    UNITS_PER_COIN,
    NetworkParams,
    VariantParams,
    c960_token,
    coins_to_units,
    derive_token_asset_id,
    get_network,
    network_ids,
    token_variant_name,
)
from sccp.errors import ConfigError, NetworkError


def test_registry_contains_all_networks() -> None:
    assert network_ids() == ("devnet", "mainnet", "testnet")
    assert set(NETWORKS) == {"devnet", "mainnet", "testnet"}
    assert get_network("mainnet") is MAINNET
    assert get_network(TESTNET) is TESTNET


def test_c960_is_a_custom_token_not_a_builtin_variant() -> None:
    """Only standard chess is in NetworkParams; C960 has a registration serial."""
    for params in (DEVNET, TESTNET, MAINNET):
        assert params.variant_names() == ("standard",)
    token = c960_token()
    assert token.ticket == "0960"
    assert token.name == "token-0960"
    assert token.asset == derive_token_asset_id("0960", 8, "chess960")
    assert token.ruleset == "chess960"


def test_a_ticket_is_a_registration_serial_not_a_ticker() -> None:
    """The ticket derives an internal key; the name and ticker stay metadata."""
    assert token_variant_name("0042") == "token-0042"
    long_ticket = "7f3a9c2e5b1d4068"
    assert token_variant_name(long_ticket) == f"token-{long_ticket}"
    with pytest.raises(ConfigError, match="four digits or 16 lowercase hex"):
        token_variant_name("42")
    with pytest.raises(ConfigError, match="four digits or 16 lowercase hex"):
        token_variant_name("7f3a9c2e5b1d406")
    with pytest.raises(ConfigError, match="four digits or 16 lowercase hex"):
        token_variant_name("7F3A9C2E5B1D4068")
    with pytest.raises(ConfigError, match="four digits or 16 lowercase hex"):
        derive_token_asset_id("004a", 8, "standard")

    first = derive_token_asset_id("0042", 8, "standard")
    second = derive_token_asset_id("0043", 8, "standard")
    long_first = derive_token_asset_id(long_ticket, 8, "standard")
    assert first == derive_token_asset_id("0042", 8, "standard")
    assert first != second
    assert long_first == derive_token_asset_id(long_ticket, 8, "standard")
    assert long_first != first

    variant = VariantParams(
        name="token-0042",
        ticket="0042",
        rules="chess",
        ruleset="standard",
        asset=first,
        symbol="GOLD",
        display_name="Gold Coin",
        subsidy=1,
        min_plies=1,
    )
    assert variant.ticket == "0042"
    assert variant.symbol == "GOLD"
    assert variant.display_name == "Gold Coin"
    with pytest.raises(ValidationError, match="does not match ticket"):
        VariantParams.model_validate({**variant.model_dump(), "name": "dragonchess"})


def test_a_token_cannot_declare_an_opening_whose_game_already_ended() -> None:
    with pytest.raises(ValidationError, match="not playable under ruleset 'standard'"):
        VariantParams(
            name="token-0123",
            ticket="0123",
            rules="chess",
            ruleset="standard",
            asset="b" * 64,
            symbol="GOLD",
            display_name="Gold Coin",
            subsidy=1,
            min_plies=1,
            openings=(("f3", "e5", "g4", "Qh4#"),),
        )


def test_a_token_opening_can_start_from_a_middle_game_prefix(
    middle_game_opening: tuple[str, ...],
) -> None:
    """A token may certify a 40-ply prefix (20 full moves) before engines play."""
    line = middle_game_opening
    assert len(line) == MAX_TOKEN_OPENING_PLIES
    variant = VariantParams(
        name="token-0123",
        ticket="0123",
        rules="chess",
        ruleset="standard",
        asset="b" * 64,
        symbol="GOLD",
        display_name="Gold Coin",
        subsidy=1,
        min_plies=1,
        openings=(line,),
    )
    assert variant.openings == (line,)

    too_long = (*line, "Bxb8")
    with pytest.raises(ValidationError, match=f"carries between 1 and {MAX_TOKEN_OPENING_PLIES}"):
        VariantParams(
            name="token-0123",
            ticket="0123",
            rules="chess",
            ruleset="standard",
            asset="b" * 64,
            symbol="GOLD",
            display_name="Gold Coin",
            subsidy=1,
            min_plies=1,
            openings=(too_long,),
        )


CUSTOM_START_FEN = "rnbqk1nr/pppp1ppp/8/2b1p3/2B1P3/8/PPPP1PPP/RNBQK1NR w KQkq - 2 3"
CANONICAL_CUSTOM_START_FEN = "rnbqk1nr/pppp1ppp/8/2b1p3/2B1P3/8/PPPP1PPP/RNBQK1NR w KQkq - 0 1"


def test_a_token_can_pin_a_canonical_start_fen() -> None:
    variant = VariantParams(
        name="token-0123",
        ticket="0123",
        rules="chess",
        ruleset="standard",
        asset="b" * 64,
        symbol="GOLD",
        display_name="Gold Coin",
        subsidy=1,
        min_plies=1,
        start_fen=CUSTOM_START_FEN,
        opening_book="none",
    )
    assert variant.start_fen == CANONICAL_CUSTOM_START_FEN


def test_token_openings_replay_from_the_pinned_start_fen() -> None:
    variant = VariantParams(
        name="token-0123",
        ticket="0123",
        rules="chess",
        ruleset="standard",
        asset="b" * 64,
        symbol="GOLD",
        display_name="Gold Coin",
        subsidy=1,
        min_plies=1,
        start_fen=CUSTOM_START_FEN,
        opening_book="token-0123",
        openings=(("Nf3", "Nf6", "Nc3"),),
    )
    assert variant.openings == (("Nf3", "Nf6", "Nc3"),)

    with pytest.raises(ValidationError, match="opening 0 is invalid"):
        VariantParams(
            name="token-0123",
            ticket="0123",
            rules="chess",
            ruleset="standard",
            asset="b" * 64,
            symbol="GOLD",
            display_name="Gold Coin",
            subsidy=1,
            min_plies=1,
            start_fen=CUSTOM_START_FEN,
            opening_book="token-0123",
            openings=(("e4",),),
        )


def test_a_pinned_start_needs_a_playable_position_and_no_network_book() -> None:
    with pytest.raises(ValidationError, match="already terminal"):
        VariantParams(
            name="token-0123",
            ticket="0123",
            rules="chess",
            ruleset="standard",
            asset="b" * 64,
            symbol="GOLD",
            display_name="Gold Coin",
            subsidy=1,
            min_plies=1,
            start_fen="7k/6Q1/6K1/8/8/8/8/8 b - - 0 1",
            opening_book="none",
        )

    with pytest.raises(ValidationError, match="set opening_book to 'none'"):
        VariantParams(
            name="token-0123",
            ticket="0123",
            rules="chess",
            ruleset="standard",
            asset="b" * 64,
            symbol="GOLD",
            display_name="Gold Coin",
            subsidy=1,
            min_plies=1,
            start_fen=CUSTOM_START_FEN,
        )


def test_a_chess960_token_can_pin_one_start_position() -> None:
    from sccp.chess.rulesets import chess960_start_fen

    start = chess960_start_fen(0)
    variant = VariantParams(
        name="token-0123",
        ticket="0123",
        rules="chess960",
        ruleset="chess960",
        asset="b" * 64,
        symbol="FISCHER",
        display_name="Fischer Random",
        subsidy=1,
        min_plies=1,
        start_fen=start,
        opening_book="none",
    )
    assert variant.start_fen == start


@pytest.mark.parametrize(
    ("network", "hrp"),
    [(MAINNET, "sccp"), (TESTNET, "sccpt"), (DEVNET, "sccpt")],
)
def test_address_hrps(network: NetworkParams, hrp: str) -> None:
    assert network.address_hrp == hrp


def test_amounts_are_integer_base_units() -> None:
    assert UNITS_PER_COIN == 100_000_000
    assert TESTNET.subsidy == 50 * UNITS_PER_COIN
    # The chain is bond-free (docs/design/NO_BOND.md): there is no bond field.
    assert not hasattr(TESTNET, "min_bond")
    assert MAINNET.max_money == 21_000_000 * UNITS_PER_COIN
    assert TESTNET.max_money is None


def test_coins_to_units() -> None:
    assert coins_to_units(0) == 0
    assert coins_to_units(21_000_000) == 2_100_000_000_000_000


@pytest.mark.parametrize("bad", [True, 1.0, "1"])
def test_coins_to_units_rejects_non_integers(bad: object) -> None:
    with pytest.raises(ConfigError):
        coins_to_units(bad)  # type: ignore[arg-type]


def test_unknown_network_raises() -> None:
    with pytest.raises(NetworkError):
        get_network("regtest")
    assert issubclass(NetworkError, ValueError)


def test_clock_and_timeout_parameters() -> None:
    assert TESTNET.lag_grace_ms == 250
    assert TESTNET.timeout_dispute_window == 4
    # Bond-free setup (docs/design/NO_BOND.md): timeout claims and clock witnesses
    # lock no bond; an optional dispute carries a slashable bond because only a
    # dispute can take a valid win off the board.
    assert TESTNET.timeout_dispute_bond == coins_to_units(10)
    assert MAINNET.timeout_dispute_bond == coins_to_units(10)
    assert TESTNET.clock_witness_quorum == 1
    assert TESTNET.witness_time_forfeit_share_bps == 1_000
    assert MAINNET.clock_witness_quorum == 3
    assert TESTNET.ban_blocks == 100
    assert MAINNET.ban_blocks == 1_000


def test_testnet_requires_fifteen_move_games() -> None:
    """Every testnet variant's proof threshold is 30 plies: fifteen moves a side."""
    assert TESTNET.min_plies == 30
    assert TESTNET.variant("standard").min_plies == 30
    # The shipped token is no cheaper a win than standard play: one chain, one
    # floor. Devnet keeps the twenty-ply schedule its pinned fixtures use.
    assert c960_token().min_plies == TESTNET.min_plies
    assert DEVNET.min_plies == 20


def test_testnet_plays_ten_minutes_a_side() -> None:
    """Testnet's standard event and its Chess960 token both run 10+0.

    A flag below the proof floor is a no-show (0.80.5), so the clock has to carry
    a slow seat past the floor: at 36 s a move ten minutes is sixteen of its own
    moves -- ply 32, which clears the fifteen-move floor. Testnet ran twenty
    minutes for one release to clear a forty-ply floor ten minutes could not
    reach; with the floor back at fifteen moves every network plays the
    sudden-death ten minutes its genesis document was built on.
    """
    assert TESTNET.variant("standard").time_control == (600_000, 0, 0)
    assert c960_token().time_control == (600_000, 0, 0)
    assert DEVNET.variant("standard").time_control == (600_000, 0, 0)
    assert MAINNET.variant("standard").time_control == (600_000, 0, 0)
    # The arithmetic of a slow but legal seat: a flag after the floor, not before.
    slow_move_seconds = 36
    slow_moves = TESTNET.variant("standard").time_control[0] // 1000 // slow_move_seconds
    assert slow_moves * 2 >= TESTNET.min_plies


def test_the_standard_clock_is_a_network_setting() -> None:
    """Standard chess's clock is the network's; a custom token's is its own.

    Standard chess is the one variant the parameters declare, and its clock is
    three explicit fields -- never a variant record a caller could use to
    redefine the variant. C960, like every other custom token, is consensus
    state rather than a parameter, so ``variant`` does not resolve it here.
    """
    assert TESTNET.variant("standard").time_control == (600_000, 0, 0)
    assert c960_token().time_control == (600_000, 0, 0)

    faster = NetworkParams(
        **{
            **DEVNET.model_dump(),
            "standard_time_control_initial_ms": 180_000,
            "standard_time_control_increment_ms": 2_000,
        }
    )
    assert faster.variant("standard").time_control == (180_000, 2_000, 0)
    assert faster.standard_variant.time_control == (180_000, 2_000, 0)
    with pytest.raises(ConfigError):
        faster.variant(C960_VARIANT)

    delayed = NetworkParams(
        **{
            **DEVNET.model_dump(),
            "standard_time_control_initial_ms": 180_000,
            "standard_time_control_delay_ms": 3_000,
        }
    )
    assert delayed.standard_variant.time_control == (180_000, 0, 3_000)

    # An impossible clock fails at import, not at the first block that reads it.
    with pytest.raises(ValidationError):
        NetworkParams(
            **{
                **DEVNET.model_dump(),
                "standard_time_control_initial_ms": 500,
            }
        )


@pytest.mark.parametrize(
    "override",
    [
        {"time_control_initial_ms": 500},  # PGN tags carry whole seconds only
        {"time_control_increment_ms": 1_500},
        {"time_control_delay_ms": 1_500},
        {"time_control_initial_ms": 86_400_001},
        {"time_control_initial_ms": 0},
        {"time_control_initial_ms": 86_000_000, "time_control_increment_ms": 1_000},
        {"time_control_increment_ms": 1_000, "time_control_delay_ms": 1_000},
    ],
)
def test_variant_time_controls_are_bounded_and_lossless(override: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        VariantParams.model_validate({**C960.model_dump(), **override})


def test_variant_must_be_registered() -> None:
    with pytest.raises(ValidationError):
        VariantParams.model_validate(
            {**C960.model_dump(), "ruleset": "nine-sixty", "rules": "chess960"}
        )


def test_devnet_is_deterministic() -> None:
    assert DEVNET.network_id == "devnet"
    assert DEVNET.epoch_length == 1
    assert DEVNET.retarget_enabled is False
    assert DEVNET.wins_required == 1
    assert DEVNET.genesis_timestamp == 1_700_000_000


def test_testnet_starts_with_one_win_per_block() -> None:
    """Testnet keeps the one-proof block that a small roster can actually meet."""
    assert TESTNET.wins_required == 1
    assert TESTNET.k_min == 1
    assert TESTNET.k_min <= TESTNET.wins_required <= TESTNET.k_max
    assert DEVNET.wins_required == DEVNET.k_min == 1


def test_testnet_windows_are_scaled_to_its_block_time() -> None:
    """Halving the block interval must not halve a proof's or a tx's lifetime."""
    assert TESTNET.target_block_seconds == 30
    assert TESTNET.epoch_length == 5
    # These were 64, 64, 100, 20, 50, 2 and 2 on the old 60-second schedule.
    assert TESTNET.claim_window * TESTNET.target_block_seconds == 64 * 60
    assert TESTNET.mempool_ttl_blocks * TESTNET.target_block_seconds == 64 * 60
    assert TESTNET.snapshot_interval * TESTNET.target_block_seconds == 100 * 60
    assert TESTNET.coinbase_maturity * TESTNET.target_block_seconds == 20 * 60
    assert TESTNET.ban_blocks * TESTNET.target_block_seconds == 50 * 60
    assert TESTNET.timeout_dispute_window * TESTNET.target_block_seconds == 2 * 60


def test_drand_is_a_network_switch_not_a_per_beacon_choice() -> None:
    """Mainnet and testnet require drand; devnet must not inherit it.

    The rule has to be readable from the parameters alone: a beacon that could
    opt out per epoch would hand the colluding roster a free bit, which is what
    the mix exists to prevent (PROTOCOL.md 6).
    """
    assert MAINNET.drand_required and MAINNET.drand_chain == "quicknet"
    assert TESTNET.drand_required and TESTNET.drand_chain == "quicknet"
    assert not DEVNET.drand_required
    assert DEVNET.drand_period_seconds is None and DEVNET.drand_genesis_time is None
    # The timing constants are what derive_drand_round reads, so a network that
    # requires drand must carry both.
    assert (MAINNET.drand_period_seconds, MAINNET.drand_genesis_time) == (3, 1692803367)


def test_params_are_frozen_and_hashable() -> None:
    assert hash(MAINNET) == hash(get_network("mainnet"))
    with pytest.raises(ValidationError):
        MAINNET.subsidy = 1


def test_params_reject_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        NetworkParams(**{**TESTNET.model_dump(), "surprise": True})


def test_params_round_trip_through_dict() -> None:
    assert NetworkParams.model_validate(MAINNET.model_dump()) == MAINNET


INVALID_OVERRIDES: list[dict[str, Any]] = [
    {"retarget_interval": 7},  # not a multiple of epoch_length
    {"wins_required": 0},  # below k_min
    {"wins_required": 6},  # above k_max
    {"availability_lead": 1},  # commit and reveal windows would collide
    {"seal_bits": 33},
    {"min_plies": 301},  # above max_plies
    {"max_plies": 1001},  # above the protocol ceiling
    {"max_block_bytes": 131_072},  # not larger than the tx cap
    {"max_pgn_bytes": 262_144},  # k_max proofs of it do not fit a block
    {"max_supply": 21_000_000},  # supply cap without a halving interval
    {"halving_interval": 210_000},  # halving without a supply cap
    {"drand_period_seconds": None},  # drand chain without its period
    {"drand_chain": "unchained"},  # no pinned verifier for that chain
    {"min_fee": 0},
    {"lag_grace_ms": 1_001},
    {"timeout_dispute_window": 0},
    {"timeout_dispute_bond": 0},
    {"clock_witness_quorum": 0},
    {"ban_blocks": -1},
]


@pytest.mark.parametrize("override", INVALID_OVERRIDES)
def test_invalid_overrides_are_rejected(override: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        NetworkParams(**{**TESTNET.model_dump(), **override})


def test_amounts_above_max_money_are_rejected() -> None:
    max_money = MAINNET.max_money
    assert max_money is not None
    with pytest.raises(ValidationError):
        NetworkParams(**{**MAINNET.model_dump(), "subsidy": max_money + 1})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("minimum_liquidity", 2),
        ("fee_ceiling", 2_000),
        ("attestation_window_epochs", 3),
    ],
)
def test_the_0_76_rules_ride_in_the_digest(field: str, value: int) -> None:
    """Each field is consensus, so changing it must change ``rules_hash``.

    All three shipped in one ``rules_hash`` change on purpose: moving the digest
    once regenerates the genesis documents once (audit D-14, META_ANALYSIS 7).
    """
    assert MAINNET.model_copy(update={field: value}).rules_hash != MAINNET.rules_hash


def test_a_pgn_cap_the_quota_cannot_carry_is_rejected() -> None:
    """The quota of largest legal proofs must fit one block beside its envelope.

    ``k_max`` proofs are selected without a size check, so a ``max_pgn_bytes``
    they cannot all fit is a miner that cannot build, not a limit: the old
    256 KiB cap needed 2.9 MB of a 1 MiB block at mainnet's ``k_max`` of ten.
    """
    with pytest.raises(ValidationError, match="k_max 5 proofs of 262144 bytes"):
        NetworkParams(**{**TESTNET.model_dump(), "max_pgn_bytes": 262_144})
    # Raising the block cap instead of lowering the PGN cap is the other way out.
    wide = NetworkParams(
        **{**TESTNET.model_dump(), "max_pgn_bytes": 262_144, "max_block_bytes": 4_194_304}
    )
    assert wide.max_pgn_bytes == 262_144


def test_every_shipped_network_fits_its_quota_of_largest_proofs() -> None:
    """What the cap has to leave for everything that is not a PGN.

    Ten mainnet proofs of the largest legal transcript use 45% of a 1 MiB block:
    the rest is room for extras and fee-paying transactions.
    """
    for params in NETWORKS.values():
        quota = params.k_max * (params.max_pgn_bytes + PROOF_ENVELOPE_BYTES)
        assert quota + BLOCK_ENVELOPE_BYTES < params.max_block_bytes, params.network_id


def test_the_shipped_networks_leave_the_fee_ceiling_unset() -> None:
    """The stated ``max_fee`` is the mechanism; a cap is an operator's choice."""
    for params in NETWORKS.values():
        assert params.fee_ceiling is None


def test_the_pool_floor_defaults_to_the_shipped_constant() -> None:
    from sccp.chain import dex

    for params in NETWORKS.values():
        assert params.minimum_liquidity == dex.MINIMUM_LIQUIDITY
