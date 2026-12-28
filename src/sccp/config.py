"""Immutable network parameters (docs/design/PROTOCOL.md section 15).

Amounts are integer base units: ``1 coin = 100_000_000 units``. No floating
point value is ever accepted by this module. ``NetworkParams`` validates its own
invariants at construction, so an impossible network definition fails at import
time rather than at block validation time.
"""

from __future__ import annotations

import re
from typing import Final, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from sccp.crypto.pq import HYBRID_SIGNATURE_SIZE
from sccp.errors import ConfigError, NetworkError
from sccp.serialization import Domain, domain_hex
from sccp.variants import CHESS960_VARIANT as CHESS960_VARIANT
from sccp.variants import STANDARD_VARIANT as STANDARD_VARIANT
from sccp.variants import (
    canonical_opening_line,
    normalise_token_start_fen,
    opening_line_fits,
    ruleset_for,
    supported_rules,
)

UNITS_PER_COIN: Final = 100_000_000
"""Base units per coin. All consensus amounts are integers of this unit."""

MAX_CLOCK_MS: Final = 86_400_000
"""Hard ceiling for a single clock value: one day, so ``mm`` stays two digits."""

DEFAULT_TIME_CONTROL_INITIAL_MS: Final = 600_000
"""Default main time for a network that does not override it: ten minutes."""

DEFAULT_TIME_CONTROL_INCREMENT_MS: Final = 0
"""Default per-move increment for a network that does not override it: sudden death."""

DEFAULT_TIME_CONTROL_DELAY_MS: Final = 0
"""Default per-move delay for a network that does not override it: no delay."""

MAX_PLIES_LIMIT: Final = 1000
"""Hard upper bound for ``max_plies``; longer games are never consensus-valid."""

MAX_TOKEN_OPENING_PLIES: Final = 40
"""Most plies one chain-registered token opening line may carry.

Forty plies is twenty full moves, which is enough to certify a middle-game
prefix before the engines take over. The packaged opening book keeps its own,
smaller limit (``MAX_BOOK_PLIES`` in :mod:`sccp.chess.openings`); this constant is
only for the ``openings`` a ``register_token`` transaction declares. It is part
of registration validity, so every node must agree on the value.
"""

CLOCK_EVIDENCE_PLIES: Final = 64
"""Most move receipts a clock-evidence bundle may carry (PROTOCOL.md section 8.4).

A flag claim proves the tail of the game, not the whole game: the window starts at
a witness-signed receipt whose absolute clock values anchor the arithmetic, and
every later receipt is checked as a delta from it. Bounding the window is what
keeps the largest transaction the protocol can produce well inside
``max_tx_bytes``; before it existed a 400-ply broadcast flag bundle overflowed the
transaction cap with classical signatures alone.
"""


PROOF_HYBRID_SIGNATURES: Final = 4
"""Hybrid signatures every proof carries: two certificate starts and two result signatures."""

PROOF_ENVELOPE_BYTES: Final = PROOF_HYBRID_SIGNATURES * 2 * HYBRID_SIGNATURE_SIZE + 4_096
"""One proof's canonical size with an empty PGN: its signatures plus everything else.

A proof is four hex-encoded hybrid signatures (two certificate start signatures,
two result signatures) and the certificate's identifiers, sealed seats, opening
reference and -- for a token -- its opening moves and pinned start position. The
signatures are the floor at 26,992 bytes (four signatures, hex, of 3,374 bytes);
the remaining 4,096 cover the rest, against a measured 28,822 bytes for a devnet
proof whose PGN is 785 bytes. ``tests/unit/test_tx_budget.py`` measures that
envelope rather than trusting the arithmetic.

Evidence bundles are outside this bound on purpose: a ``clock_evidence`` receipt
window or a ``move_evidence`` move list has its own cap
(:data:`CLOCK_EVIDENCE_PLIES`, ``max_plies``) and its own witness checkpoint, and
what the block budget must at least hold is the quota of ordinary proofs.
"""

BLOCK_ENVELOPE_BYTES: Final = 2_048
"""A block with no body: the sealed header and a bare coinbase, measured at 995 bytes.

Doubled for the reward fields a coinbase grows once proofs mint variant tokens.
It is what :meth:`NetworkParams._check_invariants` keeps free beside the quota of
largest legal proofs, so the room left for extras and transactions cannot be
eaten by the quota itself.
"""


def units_per_coin(decimals: int = 8) -> int:
    """Base units in one whole coin at ``decimals`` decimal places.

    Native ZQWX and the built-in variants use eight. A registered token fixes
    its own ``decimals`` at registration, so every cap and conversion for that
    asset has to use its value rather than the native constant.
    """
    if not isinstance(decimals, int) or isinstance(decimals, bool) or not 0 <= decimals <= 18:
        raise ConfigError("decimals must be an integer between 0 and 18")
    return int(10**decimals)


def coins_to_units(coins: int, *, decimals: int = 8) -> int:
    """Convert whole coins to base units."""
    if not isinstance(coins, int) or isinstance(coins, bool):
        raise ConfigError("coin amounts must be integers")
    return coins * units_per_coin(decimals)


def format_coins(units: int) -> str:
    """Format base units as fixed-point coins for a human; never a float.

    A bare ``1200001000`` in an error message reads like an amount of coins, so
    every user-facing message prints through this instead: ``12.00001000``.
    """
    whole, fraction = divmod(abs(units), UNITS_PER_COIN)
    sign = "-" if units < 0 else ""
    return f"{sign}{whole}.{fraction:08d}"


def derive_variant_asset_id(name: str, symbol: str, decimals: int, ruleset: str) -> str:
    """Derive a built-in or legacy variant's asset id from its definition.

    This is the pre-ticket/name-based path: the id commits to the variant name,
    symbol, decimal precision and ruleset. A chain-registered token uses
    :func:`derive_token_asset_id` instead, where the user-chosen name and ticker
    are display-only and a unique ticket supplies the identity.
    """
    return domain_hex(
        Domain.ASSET,
        {
            "variant": name,
            "symbol": symbol,
            "decimals": decimals,
            "ruleset": ruleset,
        },
    )


TOKEN_TICKET_PATTERN: Final = r"^(?:[0-9]{4}|[0-9a-f]{16})$"
"""A unique registration serial: 16 lowercase hex characters or four digits.

The 16-hex form is the normal namespace: eight random bytes give 2^64 possible
tickets, so registrations are not limited to a small human-numbered range. The
four-digit form remains valid for the shipped C960 token and pre-existing
registrations. The ticket makes two registrations distinct even when they
choose the same name and ticker; it is a salt, not a ticker. The printable
ticker is the token's ``symbol`` and may be reused by another registration.
"""

PUBLIC_NETWORK_IDS: Final[frozenset[str]] = frozenset({"mainnet", "testnet"})
"""Networks that are expected to carry real value, and so refuse a finality floor.

``finality_min_weight = 1`` hands a vote to every free identity, which is the
seat-count quorum the bond-free design exists to remove (audit H-05). Testnet is
on this list for the same reason mainnet is: it is the network a wallet or an
exchange integrates against, so its finality rule must be the one mainnet runs.
Devnet is deliberately excluded -- it is a fixture chain whose pinned documents
predate the fix (audit C-04).
"""


def token_variant_name(ticket: str) -> str:
    """The internal variant name for a registration serial.

    The name is deliberately derived from the ticket rather than from the
    user-chosen display name. Consensus state, miner registration and proof
    hashes need one unique, stable key per token, while two tokens may show the
    same name to users.
    """
    if not isinstance(ticket, str) or re.fullmatch(TOKEN_TICKET_PATTERN, ticket) is None:
        raise ConfigError(
            f"token ticket must be four digits or 16 lowercase hex characters, got {ticket!r}"
        )
    return f"token-{ticket}"


def derive_token_asset_id(ticket: str, decimals: int, ruleset: str) -> str:
    """Derive a registered token's id from its registration serial and rules.

    Names and tickers are display metadata, not identity: they may repeat. The
    unique ticket plus the consensus-relevant decimals and ruleset determine the
    asset id, so two tokens called "Gold" still have different ids.
    """
    token_variant_name(ticket)
    return domain_hex(
        Domain.ASSET,
        {
            "kind": "registered-token",
            "ticket": ticket,
            "decimals": decimals,
            "ruleset": ruleset,
        },
    )


C960_TICKET: Final = "0960"
"""The conventional ticket of the shipped Chess960 token.

The protocol does not reserve this serial or privilege the token in any way:
C960 is an ordinary chain-registered token whose genesis record happens to use
this ticket. The value is exported so the shipped genesis documents, deployment
scripts and tests derive the same asset id without duplicating the recipe.
"""

C960_VARIANT: Final = token_variant_name(C960_TICKET)
"""The internal variant name of the shipped Chess960 token (``token-0960``)."""

C960_ASSET_ID: Final = derive_token_asset_id(C960_TICKET, 8, "chess960")
"""The asset id of the shipped Chess960 token.

Unlike the former built-in constant this commits to a registration ticket, so
C960 has exactly the same identity model as every other custom token.
"""


class TimeControlPeriod(BaseModel):
    """One later stage of a multi-period (sudden-death) time control.

    FIDE-style controls add time when a move-number threshold is reached, for
    example 40 moves at 90 minutes followed by 30 minutes for the rest of the
    game. The token's base fields describe the first period; each entry here
    describes a *later* period and the number of full moves it lasts.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    moves: int = Field(ge=1, le=MAX_PLIES_LIMIT // 2)
    """Length of this period in full moves (both seats' moves)."""

    initial_ms: int = Field(ge=0, le=MAX_CLOCK_MS)
    """Time added to *both* clocks when this period starts."""

    increment_ms: int = Field(default=0, ge=0, le=MAX_CLOCK_MS)
    delay_ms: int = Field(default=0, ge=0, le=MAX_CLOCK_MS)


class VariantParams(BaseModel):
    """One chess variant and the asset its settled proofs mint.

    Standard chess is the network's native asset: ``asset`` is ``None`` and the
    reward is ZQWX. Every other variant names a derived asset id and mints only
    that asset. A chain-registered token, C960 included, is stored as a
    ``TokenRecord`` in ledger state rather than in :class:`NetworkParams`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1, max_length=32)
    ticket: str | None = Field(default=None, pattern=TOKEN_TICKET_PATTERN)
    """The registration serial that makes a token unique.

    New tickets are 16 lowercase hex characters; four-digit short tickets remain
    valid for C960 and pre-existing registrations. Built-in variants have no
    ticket. The ticket derives the internal variant name ``token-<ticket>`` and
    salts the token id; it is not the printable ticker. ``symbol`` is the ticker
    and ``display_name`` is the name, and both are display metadata that another
    registration may reuse. The asset id (the network-assigned token id) is the
    identity that balances and pools use.
    """
    rules: str = Field(min_length=1, max_length=32)
    ruleset: str | None = Field(default=None, min_length=1, max_length=32)
    """Registered ruleset that decides how games of this variant are played.

    ``None`` means the variant is its own ruleset, which is how the built-in
    ``standard`` variant is defined. A chain-registered token names an existing
    ruleset (for example ``chess960``) so validation never has to execute code
    supplied by a transaction.
    """
    start_fen: str | None = Field(default=None, min_length=1, max_length=128)
    """Pinned initial position for a token, in canonical FEN.

    ``None`` means the ruleset owns the start: standard chess uses the ordinary
    initial position, Chess960 selects one from the epoch beacon, and a fixed
    python-chess variant uses its own layout. A token may set this to begin
    every match from a chosen legal position (for example a middle game). The
    value is canonicalised at registration, carries no move counters, and is
    part of consensus state. It overrides a beacon-selected ruleset start, and a
    FEN with no token openings uses ``opening_book = "none"``.
    """
    asset: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    symbol: str = Field(min_length=1, max_length=16)
    display_name: str = Field(min_length=1, max_length=64)
    decimals: int = Field(default=8, ge=0, le=18)
    subsidy: int = Field(gt=0)
    halving_interval: int | None = Field(default=None, ge=1)
    max_supply: int | None = Field(default=None, ge=1)
    min_plies: int = Field(ge=1)
    opening_book: str = Field(default="v1", min_length=1, max_length=64)
    """Opening-book version the relay plays this variant's games from.

    Omission means the packaged ``v1`` book. A chain registration records the
    network's ``book_version``, or ``token-<ticket>`` when that ticketed token
    declares its own opening lines.
    """
    time_control_initial_ms: int = Field(
        default=DEFAULT_TIME_CONTROL_INITIAL_MS, ge=1, le=MAX_CLOCK_MS
    )
    """Main time each seat starts with, in milliseconds."""
    time_control_increment_ms: int = Field(
        default=DEFAULT_TIME_CONTROL_INCREMENT_MS, ge=0, le=MAX_CLOCK_MS
    )
    """Time added after every move, in milliseconds."""
    time_control_delay_ms: int = Field(default=DEFAULT_TIME_CONTROL_DELAY_MS, ge=0, le=MAX_CLOCK_MS)
    """Per-move delay, in milliseconds: time that does not count down on each turn.

    A delay is mutually exclusive with an increment. ``0`` means no delay, so
    ``increment_ms == delay_ms == 0`` is sudden death.
    """
    time_control_first_moves: int | None = Field(default=None, ge=1, le=MAX_PLIES_LIMIT // 2)
    """Full moves in the first period when a later period follows.

    ``None`` means the base control lasts the whole game. When set, each entry
    in ``time_control_periods`` starts at a fixed move boundary, and time is
    added to both clocks at that boundary.
    """
    time_control_periods: tuple[TimeControlPeriod, ...] = ()
    """Later time-control periods, in order. Empty for a single-period control."""
    openings: tuple[tuple[str, ...], ...] = Field(default=(), max_length=256)
    """Token-specific opening lines in canonical SAN.

    The relay selects one line from the epoch beacon and the match id, exactly
    as it selects a line from the packaged book. An empty tuple means the token
    uses the network book named by ``opening_book``. Every line is replayed and
    canonicalised against this variant's ruleset at registration, so a token
    cannot smuggle an illegal line into consensus state.
    """

    @property
    def native(self) -> bool:
        """True when proofs of this variant mint the network's native coin."""
        return self.asset is None

    @property
    def time_control(self) -> tuple[int, int, int]:
        """``(initial_ms, increment_ms, delay_ms)`` for this variant's games."""
        return (
            self.time_control_initial_ms,
            self.time_control_increment_ms,
            self.time_control_delay_ms,
        )

    @model_validator(mode="after")
    def _check_invariants(self) -> Self:  # noqa: C901  complexity 27
        ruleset = ruleset_for(self.ruleset or self.name)
        if self.rules != ruleset.pgn_rules:
            raise ConfigError(
                f"variant {self.name!r} is registered with PGN rules "
                f"{ruleset.pgn_rules!r}, not {self.rules!r}; known rules: "
                f"{', '.join(sorted(supported_rules()))}"
            )
        if self.start_fen is not None:
            if self.name == STANDARD_VARIANT:
                raise ConfigError("the standard variant must start from the initial position")
            try:
                canonical_start = normalise_token_start_fen(ruleset, self.start_fen)
            except ConfigError as exc:
                raise ConfigError(
                    f"variant {self.name!r} has an invalid start FEN: {exc}"
                ) from None
            object.__setattr__(self, "start_fen", canonical_start)
        if self.ticket is not None:
            if self.name != token_variant_name(self.ticket):
                raise ConfigError(
                    f"variant {self.name!r} does not match ticket {self.ticket!r}; "
                    f"expected {token_variant_name(self.ticket)!r}"
                )
            if self.asset is None:
                raise ConfigError("a ticketed token needs a network-assigned asset id")
        if self.name == STANDARD_VARIANT and self.asset is not None:
            raise ConfigError("the standard variant is native ZQWX with no derived asset")
        if self.name == STANDARD_VARIANT and self.ruleset not in (None, STANDARD_VARIANT):
            raise ConfigError("the standard variant uses its own ruleset")
        if self.name != STANDARD_VARIANT and self.asset is None:
            raise ConfigError(f"variant {self.name!r} needs a derived asset id")
        if (self.max_supply is None) != (self.halving_interval is None):
            raise ConfigError("a variant sets max_supply and halving_interval together")
        if (
            self.time_control_initial_ms % 1000
            or self.time_control_increment_ms % 1000
            or self.time_control_delay_ms % 1000
        ):
            raise ConfigError(
                "variant time controls must be whole seconds, because the PGN "
                "TimeControl tag is lossless only in whole seconds"
            )
        if self.time_control_increment_ms and self.time_control_delay_ms:
            raise ConfigError(f"variant {self.name!r} uses an increment or a delay, not both")
        if self.time_control_periods and self.time_control_first_moves is None:
            raise ConfigError("a multi-period time control needs time_control_first_moves")
        if self.time_control_first_moves is not None and not self.time_control_periods:
            raise ConfigError("time_control_first_moves is only valid with a later period")
        for index, line in enumerate(self.openings):
            if not 1 <= len(line) <= MAX_TOKEN_OPENING_PLIES:
                raise ConfigError(
                    f"variant {self.name!r} opening {index} has {len(line)} plies; "
                    f"a certified token opening carries between 1 and "
                    f"{MAX_TOKEN_OPENING_PLIES}"
                )
            try:
                canonical = canonical_opening_line(
                    ruleset.name,
                    line,
                    start_fen=self.start_fen,
                )
            except ConfigError as exc:
                raise ConfigError(
                    f"variant {self.name!r} opening {index} is invalid: {exc}"
                ) from None
            if canonical != tuple(line):
                raise ConfigError(
                    f"variant {self.name!r} opening {index} is not canonical SAN; "
                    f"expected {' '.join(canonical)}"
                )
            if not opening_line_fits(ruleset, line, start_fen=self.start_fen):
                raise ConfigError(
                    f"variant {self.name!r} opening {index} is not playable under "
                    f"ruleset {ruleset.name!r}"
                )
        if self.start_fen is not None and not self.openings and self.opening_book != "none":
            raise ConfigError(
                f"variant {self.name!r} pins a start FEN without openings; "
                "set opening_book to 'none'"
            )
        period_increments = [self.time_control_increment_ms]
        total_moves = self.time_control_first_moves or (MAX_PLIES_LIMIT // 2)
        added = 0
        for period in self.time_control_periods:
            if period.initial_ms % 1000 or period.increment_ms % 1000 or period.delay_ms % 1000:
                raise ConfigError(
                    f"variant {self.name!r} time-control periods must be whole seconds"
                )
            if period.increment_ms and period.delay_ms:
                raise ConfigError(f"variant {self.name!r} uses an increment or a delay, not both")
            total_moves += period.moves
            added += period.initial_ms
            period_increments.append(period.increment_ms)
        if total_moves > MAX_PLIES_LIMIT // 2:
            raise ConfigError(
                f"variant {self.name!r} periods cover {total_moves} moves, "
                f"above the {MAX_PLIES_LIMIT // 2}-move protocol ceiling"
            )
        # A clock never exceeds one day even if the game runs to the protocol's
        # ply ceiling, so ``mm:ss`` formatting cannot overflow. A delay never
        # grows a clock, so only the increments contribute to the upper bound.
        worst_case = self.time_control_initial_ms + added + max(period_increments) * MAX_PLIES_LIMIT
        if worst_case > MAX_CLOCK_MS:
            raise ConfigError(
                f"variant {self.name!r} time control can reach {worst_case} ms, "
                f"above the {MAX_CLOCK_MS} ms clock ceiling"
            )
        return self


def c960_token(
    *, min_plies: int = 30, time_control_initial_ms: int = DEFAULT_TIME_CONTROL_INITIAL_MS
) -> VariantParams:
    """The shipped Chess960 token definition, as an ordinary custom token.

    Unlike the former built-in variant this has a ticket and its internal name is
    ``token-0960``. The shipped genesis documents register it in
    ``State.tokens``; no consensus path treats it as part of ``NetworkParams``.
    The devnet genesis lowers ``min_plies`` to the one-ply schedule the test
    fixture applies to the rest of that chain.

    ``min_plies`` defaults to the fifteen-move floor (``30`` plies) testnet
    standard play runs on: a Chess960 game has to be a game too, and a flagship
    token with a weaker proof floor than the chain it settles on would be the
    one place a two-move "win" still paid. Mainnet's genesis document keeps the
    twenty plies it was pinned with (``scripts/make_genesis.py``).

    ``time_control_initial_ms`` defaults to the sudden-death ten minutes every
    network's standard event plays, testnet's included: a token that flags its
    seats on the same deadline has to give them the same time to reach the
    floor, or a Chess960 seat would be the one seat whose flag is a no-show.
    """
    return VariantParams(
        name=C960_VARIANT,
        ticket=C960_TICKET,
        rules="chess960",
        ruleset="chess960",
        asset=C960_ASSET_ID,
        symbol="C960",
        display_name="Chess960",
        subsidy=coins_to_units(50),
        halving_interval=210_000,
        max_supply=21_000_000,
        min_plies=min_plies,
        opening_book="none",
        time_control_initial_ms=time_control_initial_ms,
    )


C960: Final = c960_token()
"""The shipped Chess960 token definition, for genesis and deployment helpers."""

CHESS960: Final = C960
"""Deprecated alias for :data:`C960`.

Kept so code written against the former built-in variant keeps working while it
migrates to the token name. It is no longer part of any shipped network's
``variants`` tuple.
"""

CHESS960_ASSET_ID: Final = C960_ASSET_ID
"""Deprecated alias for :data:`C960_ASSET_ID`."""


class NetworkParams(BaseModel):
    """One network's consensus constants. Frozen: instances are hashable and safe."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Identity
    network_id: str = Field(min_length=1)
    address_hrp: str = Field(min_length=1)
    genesis_timestamp: int | None = None

    # Epochs and matchmaking
    epoch_length: int = Field(ge=1)
    rounds_per_epoch: int = Field(ge=1)
    availability_lead: int = Field(ge=2)
    availability_grace_epochs: int = Field(default=0, ge=0)
    """Extra epochs past ``availability_lead`` an ``availability`` commit may target.

    A fixed ``availability_lead`` makes onboarding depend on the clock landing a
    commit inside one exact epoch; a stalled or irregular chain that misses that
    epoch strands the commitment. Allowing the target epoch to reach
    ``current + availability_lead + grace`` lets a recovering miner commit a
    little late and still make the roster, without letting a commitment name an
    arbitrarily distant epoch that would sit in state forever.
    """
    wins_required: int = Field(ge=1)
    k_min: int = Field(ge=1)
    k_max: int = Field(ge=1)
    claim_window: int = Field(ge=1)

    # Header seal and retargeting
    seal_bits: int = Field(ge=0, le=32)
    target_block_seconds: int = Field(ge=1)
    retarget_interval: int = Field(ge=1)
    retarget_enabled: bool = True
    proof_starvation_retarget: bool = False
    """Lower ``wins_required`` when a retarget window settled no proofs.

    The retarget normally reads only block spacing, so a chain kept alive by
    proofless heartbeat blocks at ``target_block_seconds`` looks "on schedule"
    and ``wins_required`` never falls -- a two- or three-seat roster that cannot
    assemble a full proof block would then be stuck forever. When this is set, a
    window whose blocks carried fewer proofs than one block owes is treated as a
    starvation signal and ``wins_required`` drops toward ``k_min`` even though the
    spacing was on target (docs/design/ONBOARDING.md). It only retimes the
    schedule; it mints nothing.
    """

    # Economics
    subsidy: int = Field(gt=0)
    halving_interval: int | None = Field(default=None, ge=1)
    max_supply: int | None = Field(default=None, ge=1)
    coinbase_maturity: int = Field(ge=0)
    bootstrap_covers_maturity: bool = True
    """Stretch the proofless bootstrap window past the first spendable coinbase.

    A bootstrap block needs no proof, but every transaction -- including the
    ``register``/``availability``/``reveal`` a roster is built from -- needs a
    fee, and the only balance a premine-free chain can pay one with is a
    coinbase older than :attr:`coinbase_maturity`. The epoch schedule alone ends
    the window at the last block of the first realizable matchable epoch, which
    on mainnet is height 79: 21 blocks before the coin credited at height 1 can
    be spent (height 101). A chain with no premine then owes ``wins_required``
    proofs at a height where no account can pay for the transactions that would
    produce one, so it stops dead and the onboarding reserve never fills either,
    because the reserve only receives a slice of fees already paid
    (docs/audits/GOAL_ALIGNMENT_12_8_26.md, GA-12-01).

    When this is set, :func:`sccp.chain.block.bootstrap_end_height` is at least
    ``coinbase_maturity + 1``, so the first spendable coinbase always lands
    inside the exemption and the chain's own miners can carry it from genesis to
    a funded ledger. It is a field rather than a bare ``max()`` in that function
    because it changes which blocks are valid: it has to ride in ``rules_hash``
    so a node on the old rule set refuses to sync instead of forking at the
    window's edge (audit D-14).

    ``False`` restores the epoch-schedule-only window, and is only correct on a
    network whose genesis funds an account: testnet and devnet both allocate the
    public faucet at height 0, so a fee is payable there from the first block and
    their deploy stacks hand over at the first matchable epoch. Mainnet is the
    network that funds nobody, so it is the one that needs the floor; the direct
    test is ``tests/unit/test_coldstart.py``, which also asserts that no network
    with an empty genesis allocation may set this aside.
    """
    ban_blocks: int = Field(ge=0)
    """How long a seat sits out the roster after an equivocation.

    This is the whole cost of a slash now: the account forfeits its unvested
    coinbase earnings and its finality weight resets, then it is excluded for this
    many blocks (docs/design/NO_BOND.md §5). There is no bond to lock, release or
    unlock, so there is no unbonding delay to name here either.
    """
    min_fee: int = Field(gt=0)
    fee_ceiling: int | None = Field(default=None, ge=1)
    """Network-wide ceiling on a single transaction's fee, or ``None`` for no cap.

    This is the *protocol's* half of the fee ceiling; the *sender's* half is the
    optional ``max_fee`` payload key, which a transaction carries and signs, so a
    builder or relay that assembles a transaction for someone else cannot charge
    it more than the sender agreed to (``PROTOCOL.md`` 10.2). The effective cap is
    the smaller of the two, and :func:`sccp.chain.tx.validate_transaction` reads
    both in one place so a negative or absurd fee cannot be smuggled past either.

    A network that sets this bounds the harm a buggy or malicious client can do to
    *itself* -- a fee is debited from the sender, and the fee-burn slice means an
    absurd one also destroys supply. The shipped networks leave it ``None``
    because the stated ceiling is the mechanism and any positive cap is a policy
    choice a launching operator should make deliberately rather than inherit. It
    is a field rather than a constant because it changes which blocks are valid,
    so it rides in ``rules_hash`` (audit D-14).
    """
    minimum_liquidity: int = Field(default=1_000, ge=1)
    """Shares a new pool locks for its whole life and no one can ever redeem.

    A pool's very first deposit sets the price of every share after it, so the
    creator of a pool is the one party who can choose that price. Uniswap V2's
    answer is to make the choice cost something: the first ``minimum_liquidity``
    shares belong to nobody, so a depositor who lands one share still holds a
    claim on a pool whose share count is at least this large, and a creator
    cannot buy the pool back down to a price of "one share is worth everything"
    (audit H-01). :func:`sccp.chain.tx._apply_remove_liquidity` iterates
    ``pool.shares``, so the locked remainder is unreachable by construction: no
    address owns it, no redemption names it, and ``pool.total_shares`` keeps it in
    the denominator.

    It was the module constant ``dex.MINIMUM_LIQUIDITY`` until 0.76.0, which meant
    the one price-setting number in the DEX was not committed by ``rules_hash``
    and could be changed by a release without any node noticing at connect
    (``docs/audits/META_ANALYSIS_12_9_26.md`` section 7). ``dex`` still holds the
    constant, as the value the pure helpers use when no parameter is supplied and
    as the shipped networks' value here, so a caller that has a ``State`` always
    prices against the network's rule.
    """
    onboarding_rebate_bps: int = Field(default=0, ge=0, le=10_000)
    """Slice of each block's fees routed to the onboarding reserve, in basis points.

    The reserve is a protocol-owned account that pays the fee of a zero-balance
    account's first ``register``/``availability``/``reveal`` so a newcomer can
    onboard with no premine: the fee is recycled from fees other participants
    already paid, never minted (docs/design/ONBOARDING.md). ``0`` disables the
    mechanism and leaves block accounting byte-identical to a network without it.
    """
    onboarding_rebate_height: int | None = Field(default=None, ge=1)
    """First height at which :attr:`onboarding_rebate_bps` is active.

    ``None`` means every block, which is what a fresh launch gets. A running chain
    pins this to its coordinated-upgrade height so its history replays exactly as
    it was validated (the same pattern as ``balance_invariant_height``).
    """
    fee_burn_bps: int = Field(default=0, ge=0, le=10_000)
    """Slice of each block's fees destroyed (burned) instead of paid to the miner.

    Like :attr:`onboarding_rebate_bps` this only moves fees the block already
    collected -- it never mints -- but the slice is credited to no account, so it
    leaves circulating supply and is recorded in ``State.burned`` for display. It
    runs alongside the onboarding reserve, so a network can route, say, 10% of the
    fees to each and leave the miner the remaining 80% plus the subsidy. ``0``
    disables the mechanism and leaves block accounting byte-identical to a network
    without it.
    """
    fee_burn_height: int | None = Field(default=None, ge=1)
    """First height at which :attr:`fee_burn_bps` is active.

    ``None`` means every block, which is what a fresh launch gets. A running chain
    pins this to its coordinated-upgrade height so its history replays exactly as
    it was validated (the same pattern as ``onboarding_rebate_height``).
    """
    dex_fee_bps: int = Field(default=30, ge=0, le=1_000)
    """Constant-product swap fee, in basis points, paid to liquidity providers."""
    finality_min_weight: int = Field(default=0, ge=0)
    """Smallest finality weight any eligible seat carries; ``0`` means wins only.

    Weight is ``max(finality_min_weight, wins)`` (docs/design/NO_BOND.md §4). A
    floor of ``1`` gives every free identity one vote, which is exactly the
    zero-bond seat-count quorum the bond-free design set out to remove: 60
    zero-win seats outvote 3 honest miners with 10 wins each (audit H-05). The
    default is therefore ``0`` -- the public networks' value -- and
    ``NetworkParams`` refuses a public network that raises it, so the hole cannot
    come back through a ``model_copy`` or a hand-built params object (audit
    C-04). With ``0``, weight is settled wins and nothing else and a checkpoint
    attests only as far as its seats have actually won. A roster whose seats have
    no wins at all cannot finalise anything -- ``threshold_reached`` returns
    ``False`` for a zero total -- which is the safe direction: finality is an
    optimisation on top of settlement, never a prerequisite for it. Devnet keeps
    an explicit ``1`` so its pinned fixtures are unchanged.
    """

    attestation_window_epochs: int = Field(default=256, ge=1)
    """How many epochs back a checkpoint may still be attested.

    Finality attestations used to be unbounded in age: ``verify_attestations``
    refused a checkpoint that was *newer* than the block carrying its attestations
    but never one that was old, so a ``finality`` set could name a boundary from
    any point in history. That made the epoch records unprunable -- the roster a
    checkpoint is checked against lives in ``state.epochs``, and a block that
    could still be validated kept the record alive (audit L-07, and the paragraph
    that used to open :mod:`sccp.chain.retention` saying so).

    This field is the missing bound. Past it an attestation is refused, so
    :func:`sccp.chain.retention.prune_epochs` can drop every record older than the
    window without ever invalidating a block that used to be valid. The rule is
    checked against heights and this parameter only, so every node refuses the same
    attestations at the same height, and the window itself is committed by
    ``rules_hash`` like every other rule.

    The default is deliberately far larger than any window a live chain needs:
    finality is an optimisation on top of settlement (``docs/design/NO_BOND.md``
    section 4), a checkpoint that old has long since been attested by anyone who
    cared, and the cost of the choice is retention rather than safety. At twenty
    blocks an epoch it keeps about a month of checkpoints attestable.
    """

    # Clocks and timeout settlement
    lag_grace_ms: int = Field(default=250, ge=0, le=1_000)
    timeout_dispute_window: int = Field(default=2, ge=1)
    timeout_dispute_bond: int = Field(default=10 * UNITS_PER_COIN, ge=1)
    """Bond a ``timeout_dispute`` must lock while the claimant can answer it.

    Claims and clock-witness registrations remain bond-free: a claim is gated by
    its fee and witness quorum, and a witness needs only a standing registration.
    A dispute is *optional* and it is the one timeout action that can take a valid
    win off the board, so it carries this bond. The bond is returned if the
    dispute stands unchallenged and burned if the claimant proves the disputed
    move was never accepted.
    """
    witness_time_forfeit_share_bps: int = Field(default=1_000, ge=0, le=10_000)
    """Slice of a block's mined subsidy paid to the witnesses that settle a
    ``time_forfeit`` proof, in basis points (1000 = 10%). The miner's coinbase is
    reduced by exactly this slice, so total issuance is unchanged
    (docs/design/NO_BOND.md §6). A custom token's forfeit pays its own witnesses
    the same slice of that token's mint."""
    token_settlement_share_bps: int = Field(default=1_000, ge=0, le=10_000)
    """Slice of a custom token's block mint paid to the miner that seals the block.

    Only standard chess is weighed: a custom token's proofs ride along as extras
    beside the block's quota, and any miner who won the quota may carry them. The
    sealer is paid for that out of the variant's own mint -- this slice to
    ``header.miner``, then the time-forfeit witness slice
    (:attr:`witness_time_forfeit_share_bps`, also in the token), then the rest
    shared among the proofs of that variant the block carries. A sealer that won
    every proof of that variant in the block still receives the whole mint, so
    self-mined tokens are unaffected.
    """
    clock_witness_quorum: int = Field(default=1, ge=1)

    # Chess rules
    min_plies: int = Field(ge=1)
    max_plies: int = Field(ge=1, le=MAX_PLIES_LIMIT)
    nodes_per_move: int = Field(gt=0)
    book_version: str = Field(min_length=1)

    # The standard variant's clock. Standard chess is the network's one variant
    # and is not a parameter *list*: its rules, schedule and asset are the
    # network's own (:attr:`standard_variant`), and only the clock its games are
    # played under is configured here. Every other variant -- C960 included -- is
    # a chain-registered token in ``State.tokens`` and never a network parameter.
    standard_time_control_initial_ms: int = Field(
        default=DEFAULT_TIME_CONTROL_INITIAL_MS, ge=1, le=MAX_CLOCK_MS
    )
    """Main time each seat starts with in a standard game, in milliseconds."""
    standard_time_control_increment_ms: int = Field(
        default=DEFAULT_TIME_CONTROL_INCREMENT_MS, ge=0, le=MAX_CLOCK_MS
    )
    """Time added after every standard move, in milliseconds."""
    standard_time_control_delay_ms: int = Field(
        default=DEFAULT_TIME_CONTROL_DELAY_MS, ge=0, le=MAX_CLOCK_MS
    )
    """Per-move delay in a standard game, in milliseconds."""

    # Beacon. ``drand_chain`` is a network-wide switch, never a per-epoch
    # choice: when it is set every epoch beacon must carry the pinned
    # signature for the derived round, and when it is unset no beacon may.
    # A per-beacon flag would let the miner of the epoch's opening block pick
    # whichever of the two valid beacons pairs it with a colluding account,
    # which is exactly the grinding drand exists to prevent (PROTOCOL.md 6).
    drand_chain: str | None = None
    drand_period_seconds: int | None = Field(default=None, ge=1)
    drand_genesis_time: int | None = Field(default=None, ge=0)
    # The chain's genesis_time: round 1 exists at this second. Without it a
    # block's median time past cannot become a round number, and a guessed
    # origin names a round nobody publishes.

    # Size caps
    max_block_bytes: int = Field(gt=0)
    max_pgn_bytes: int = Field(gt=0)
    max_tx_bytes: int = Field(gt=0)

    # Ledger: pinned genesis and storage policy
    genesis_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    mempool_ttl_blocks: int = Field(default=64, ge=1)
    snapshot_interval: int = Field(default=100, ge=1)
    reorg_depth: int = Field(default=10, ge=1)

    # Coordinated upgrades. A rule that changes what a block may contain has to
    # name the height it starts at: blocks below it were built and validated
    # under the old rule, and a node that applied the new one to them would
    # derive a different state root and reject its own history.
    balance_invariant_height: int | None = Field(default=None, ge=1)
    """First height at which a fee must be covered by the sender's balance.

    ``None`` means every block, which is what a chain launched by this tree
    gets: the rule is part of the protocol, not a flag. A running chain sets
    this to the height of its coordinated upgrade instead, so its history
    replays exactly as it was validated (see
    :meth:`sccp.chain.state.State.repair_negative_balances` for the other half
    of that upgrade).
    """

    @property
    def drand_required(self) -> bool:
        """Whether every epoch beacon on this network must carry a drand signature.

        The rule is a parameter, not a per-beacon decision, so no epoch can opt
        out of the beacon it would have got (see the field comment above).
        """
        return self.drand_chain is not None

    @property
    def max_money(self) -> int | None:
        """Supply cap in base units, or ``None`` when the network is uncapped."""
        if self.max_supply is None:
            return None
        return self.max_supply * UNITS_PER_COIN

    def balance_invariant_active(self, height: int) -> bool:
        """Whether a fee must be covered by the sender's balance at ``height``.

        The one predicate the validator, the applier and the state repair all
        read, so a coordinated upgrade cannot half-apply: a block either has the
        rule or it does not, and every node answers the same way.
        """
        return self.balance_invariant_height is None or height >= self.balance_invariant_height

    def onboarding_rebate_active(self, height: int) -> bool:
        """Whether a slice of ``height``'s fees funds the onboarding reserve.

        One predicate the coinbase split, the block builder and the transaction
        validator all read, so a coordinated upgrade cannot half-apply: a block
        either routes the slice to the reserve or it does not, and every node
        answers the same way.
        """
        if self.onboarding_rebate_bps <= 0:
            return False
        return self.onboarding_rebate_height is None or height >= self.onboarding_rebate_height

    def fee_burn_active(self, height: int) -> bool:
        """Whether a slice of ``height``'s fees is burned instead of paid to the miner.

        One predicate the coinbase split, the block builder and ``connect_block``
        all read, so a coordinated upgrade cannot half-apply: a block either burns
        its slice or it does not, and every node answers the same way.
        """
        if self.fee_burn_bps <= 0:
            return False
        return self.fee_burn_height is None or height >= self.fee_burn_height

    @property
    def rules_hash(self) -> str:
        """Digest of every consensus-relevant field of this parameter set.

        The genesis header commits this value, so two nodes that agree on the
        genesis hash necessarily agree on the rules it was built under --
        including the activation heights, which are otherwise invisible in a
        header (audit D-14). It is also what ``/v1/status`` publishes for a peer
        to compare before planning a pull.
        """
        return rules_hash(self)

    @property
    def standard_variant(self) -> VariantParams:
        """The network's own variant: native standard chess, the unit of account.

        Built from the network's own schedule and rules, never from a list a
        caller supplies, so standard chess cannot be redefined into a second
        asset or a different ruleset by configuration. Every other variant --
        C960 included -- is a chain-registered token, not a network parameter.
        """
        return VariantParams(
            name=STANDARD_VARIANT,
            rules="chess",
            asset=None,
            symbol="ZQWX",
            display_name="ZQWX",
            subsidy=self.subsidy,
            halving_interval=self.halving_interval,
            max_supply=self.max_supply,
            min_plies=self.min_plies,
            opening_book=self.book_version,
            time_control_initial_ms=self.standard_time_control_initial_ms,
            time_control_increment_ms=self.standard_time_control_increment_ms,
            time_control_delay_ms=self.standard_time_control_delay_ms,
        )

    def variant(self, name: str) -> VariantParams:
        """Resolve the network's own variant by name, or raise :class:`ConfigError`.

        Only standard chess is a network parameter. A chain-registered token,
        C960 included, is consensus state: :meth:`sccp.chain.state.State.variant`
        resolves those, and a caller holding only the parameters is asking for a
        variant the network itself does not declare.
        """
        if name == STANDARD_VARIANT:
            return self.standard_variant
        raise ConfigError(
            f"unknown variant {name!r}; this network has: {STANDARD_VARIANT} "
            "(a chain-registered token is resolved from ledger state)"
        )

    def variant_names(self) -> tuple[str, ...]:
        """Every variant this network declares: standard chess and nothing else."""
        return (STANDARD_VARIANT,)

    def variant_for_asset(self, asset: str) -> VariantParams:
        """Resolve the variant the network itself installs for ``asset``.

        Native ZQWX is standard chess and the only asset a network parameter
        names; a custom token's asset is resolved from ledger state
        (:meth:`sccp.chain.state.State.variant_for_asset`).
        """
        if asset == "ZQWX":
            return self.standard_variant
        raise ConfigError(f"unknown asset id {asset!r}")

    @model_validator(mode="after")
    def _check_invariants(self) -> Self:
        if self.retarget_interval % self.epoch_length != 0:
            raise ConfigError("retarget_interval must be a multiple of epoch_length")
        if self.finality_min_weight > 0 and self.network_id in PUBLIC_NETWORK_IDS:
            # The default is 0 and the shipped public networks already pass 0; this
            # is the guard that keeps a hand-built params object, a model_copy or a
            # fourth network from reopening the H-05 hole (audit C-04).
            raise ConfigError(
                f"finality_min_weight must be 0 on {self.network_id!r}: a floor of 1 gives "
                "every free identity a finality vote, so 60 zero-win seats outvote 3 miners "
                "with 10 wins each (audit H-05)"
            )
        if not self.k_min <= self.wins_required <= self.k_max:
            raise ConfigError("wins_required must satisfy k_min <= k <= k_max")
        if self.min_plies > self.max_plies:
            raise ConfigError("min_plies must not exceed max_plies")
        if self.onboarding_rebate_bps + self.fee_burn_bps > 10_000:
            raise ConfigError(
                "onboarding_rebate_bps + fee_burn_bps must not exceed 10000 "
                "(the miner must keep at least the rest of its fees)"
            )
        if self.max_block_bytes <= max(self.max_pgn_bytes, self.max_tx_bytes):
            raise ConfigError("max_block_bytes must exceed the PGN and tx caps")
        quota_bytes = self.k_max * (self.max_pgn_bytes + PROOF_ENVELOPE_BYTES)
        if quota_bytes + BLOCK_ENVELOPE_BYTES > self.max_block_bytes:
            # The quota is not size-checked before it is selected: a miner that
            # can fill it must be able to settle it, or the builder raises on
            # every poll and the chain stops at that height. A PGN cap that does
            # not fit k_max proofs is therefore an incoherent parameter set, not
            # a limit: at k_max = 10 the old 256 KiB cap needed 2.9 MB of a 1 MiB
            # block, and a padded but valid PGN (comments are not hashed) reached
            # it.
            raise ConfigError(
                f"k_max {self.k_max} proofs of {self.max_pgn_bytes} bytes need "
                f"{quota_bytes + BLOCK_ENVELOPE_BYTES} bytes ({self.max_pgn_bytes} of PGN "
                f"plus {PROOF_ENVELOPE_BYTES} of signatures per proof, and "
                f"{BLOCK_ENVELOPE_BYTES} for the header and coinbase), over the "
                f"{self.max_block_bytes}-byte block cap: lower max_pgn_bytes or raise "
                "max_block_bytes"
            )
        if (self.max_supply is None) != (self.halving_interval is None):
            raise ConfigError("max_supply and halving_interval are set together or not at all")
        drand_fields = (self.drand_period_seconds, self.drand_genesis_time)
        if self.drand_chain is None and any(field is not None for field in drand_fields):
            raise ConfigError("drand timing constants require drand_chain")
        if self.drand_chain is not None and any(field is None for field in drand_fields):
            raise ConfigError("drand_chain requires drand_period_seconds and drand_genesis_time")
        if self.drand_chain is not None and self.drand_chain != "quicknet":
            raise ConfigError(
                f"drand_chain {self.drand_chain!r} has no pinned verifier: only 'quicknet' "
                "is bundled, and an unpinned chain cannot be checked offline"
            )

        max_money = self.max_money
        if max_money is not None:
            for name, amount in (
                ("subsidy", self.subsidy),
                ("min_fee", self.min_fee),
                ("timeout_dispute_bond", self.timeout_dispute_bond),
            ):
                if amount > max_money:
                    raise ConfigError(f"{name} exceeds MAX_MONEY ({max_money})")

        if self.fee_ceiling is not None and self.fee_ceiling < self.min_fee:
            # A ceiling below the floor makes every transaction invalid, which is
            # a chain that cannot be used rather than a chain with a fee policy.
            raise ConfigError("fee_ceiling must not be below min_fee")

        # Standard chess is the network's own unit of account and the only
        # variant the parameters declare. Building it here makes an impossible
        # clock or schedule fail at import rather than at the first block that
        # reads it; every other variant is a chain-registered token.
        _ = self.standard_variant
        return self


TESTNET: Final = NetworkParams(
    network_id="testnet",
    address_hrp="sccpt",
    epoch_length=5,
    rounds_per_epoch=3,
    availability_lead=2,
    availability_grace_epochs=2,
    wins_required=1,
    k_min=1,
    k_max=5,
    claim_window=128,
    # Testnet blocks are 30 s. Every block- or epoch-denominated window that
    # protects liveness is doubled from the old 60 s schedule, so a proof, a
    # pending transaction, a maturity, a dispute and a snapshot keep the same
    # wall-clock lifetime they had before; only inclusion gets faster.
    mempool_ttl_blocks=128,
    snapshot_interval=200,
    seal_bits=0,
    target_block_seconds=30,
    retarget_interval=10,
    proof_starvation_retarget=True,
    subsidy=coins_to_units(50),
    coinbase_maturity=40,
    # Testnet keeps the epoch-schedule-only bootstrap window: its genesis funds the
    # public faucet, so a fee is payable from height 0 and the maturity floor has
    # nothing to fix. Keeping the window at the last block of the first matchable
    # epoch is also what ``deploy/bootstrap_testnet_stack.py`` hands over to the
    # relay at (see ``BOOTSTRAP_EPOCH`` there). Mainnet, which funds nobody, sets
    # the floor and runs a 101-block window instead of 79.
    bootstrap_covers_maturity=False,
    ban_blocks=100,
    min_fee=1_000,
    onboarding_rebate_bps=1_000,
    fee_burn_bps=1_000,
    lag_grace_ms=250,
    timeout_dispute_window=4,
    timeout_dispute_bond=coins_to_units(10),
    witness_time_forfeit_share_bps=1_000,
    clock_witness_quorum=1,
    # Weight is settled wins and nothing else: a floor of 1 would give every free
    # identity one vote and hand a 2/3 quorum to 60 zero-win seats (audit H-05).
    finality_min_weight=0,
    # Fifteen moves a side. Every decisive proof is now held to the floor, time
    # forfeits included: the exemption that let a flag settle a two-move game
    # (WHITEPAPER 8.4) is what turned a flapping relay clock into a stream of
    # 3- and 4-ply "wins" on this chain, and it had to go. The relay stops
    # awarding a flag below the floor at the same time (matchmaker._flag_locked),
    # so a game too short to prove is abandoned as a no-show rather than won.
    min_plies=30,
    max_plies=300,
    nodes_per_move=50_000,
    book_version="dev-1",
    # Testnet runs drand for one reason: to rehearse mainnet's mandatory path
    # before mainnet exists. Blocks are 30 s and the round derives from median
    # time past, so the round a boundary needs is minutes old and already
    # published -- there is no race against quicknet. A drand outage stalls the
    # testnet, which is the accepted cost of the rehearsal; the escape hatch is
    # redeploying with drand_chain=None, because the stack resets anyway.
    #
    # 1692803367 is quicknet's genesis_time from GET /{chain-hash}/info: the
    # second round 1 was sealed. Round derivation needs it (PROTOCOL.md 6.5);
    # the literals are here because protocol.beacon imports config, not the
    # other way around, and tests pin the pair against the constants.
    drand_chain="quicknet",
    drand_period_seconds=3,
    drand_genesis_time=1_692_803_367,
    max_block_bytes=1_048_576,
    # Sixteen kilobytes: five times the longest transcript the ply ceiling
    # allows. A 400-ply game measures at most 3,256 bytes over five seeds and a
    # 300-ply one less than that, so no legal game comes near this cap. The old
    # 256 KiB was 3.5x the room a proof has at k_max -- ten of them would have
    # needed 2.9 MB of a 1 MiB block -- and a padded transcript validated,
    # because comments are not hashed. `_check_invariants` now refuses a PGN cap
    # that does not fit k_max proofs (docs/design/CAPACITY.md 3).
    max_pgn_bytes=16_384,
    max_tx_bytes=131_072,
    # Ten minutes a side, sudden death: the network default, which is what the
    # standard game is played under unless a network overrides it (devnet below
    # does not, and pins its genesis fixtures on the default). Testnet ran twenty
    # minutes a side for one release (0.80.5) to carry a deliberately slow seat
    # (36 s a move, since removed with the extra-miner fleet in 0.80.6) over a
    # forty-ply floor that ten minutes could not reach: it flagged on its
    # seventeenth move, at thirty-four plies. The floor is fifteen moves now, so
    # ten minutes clears it with two plies to spare and the clock goes back to
    # what the rest of the fleet expects. Pinned by
    # tests/unit/test_config.py::test_testnet_plays_ten_minutes_a_side.
    standard_time_control_initial_ms=DEFAULT_TIME_CONTROL_INITIAL_MS,
    genesis_hash="5bffd6fbd1b76f477de06aef03812890feec271e61ab139e89feebe7003f6839",
)

MAINNET: Final = NetworkParams(
    network_id="mainnet",
    address_hrp="sccp",
    epoch_length=20,
    rounds_per_epoch=5,
    availability_lead=2,
    availability_grace_epochs=2,
    wins_required=3,
    k_min=1,
    k_max=10,
    claim_window=144,
    seal_bits=16,
    target_block_seconds=600,
    retarget_interval=40,
    proof_starvation_retarget=True,
    subsidy=coins_to_units(50),
    halving_interval=210_000,
    max_supply=21_000_000,
    coinbase_maturity=100,
    ban_blocks=1_000,
    min_fee=1_000,
    onboarding_rebate_bps=1_000,
    fee_burn_bps=1_000,
    lag_grace_ms=250,
    timeout_dispute_window=6,
    timeout_dispute_bond=coins_to_units(10),
    witness_time_forfeit_share_bps=1_000,
    clock_witness_quorum=3,
    # Wins only, for the reason spelled out on TESTNET (audit H-05); mainnet's
    # three-witness quorum does not make a seat-count finality weight safe.
    finality_min_weight=0,
    min_plies=30,
    max_plies=400,
    nodes_per_move=250_000,
    book_version="v1",
    drand_chain="quicknet",
    drand_period_seconds=3,
    drand_genesis_time=1_692_803_367,
    max_block_bytes=1_048_576,
    # Sixteen kilobytes, for the reason spelled out on TESTNET: ten proofs of
    # that size leave more than half the block for extras and transactions.
    max_pgn_bytes=16_384,
    max_tx_bytes=131_072,
    genesis_hash="790f850ddd39ef0e509837288a25492453826d65e0f387f9a79ba5bb4c71876b",
)

DEVNET: Final = NetworkParams.model_validate(
    {
        **TESTNET.model_dump(),
        "network_id": "devnet",
        # Fully deterministic: one-block epochs, no retargeting, fixed genesis time.
        "epoch_length": 1,
        "target_block_seconds": 1,
        "retarget_enabled": False,
        # The onboarding/recovery machinery is off on devnet so fixtures and
        # pinned block hashes stay identical to a chain without it; the unit
        # tests that exercise it build a params copy with the fields enabled.
        "availability_grace_epochs": 0,
        "proof_starvation_retarget": False,
        "onboarding_rebate_bps": 0,
        "onboarding_rebate_height": None,
        "fee_burn_bps": 0,
        "fee_burn_height": None,
        # The public networks run a finality floor of 0 (audit H-05); devnet keeps
        # 1 so its pinned genesis and block fixtures stay byte-identical.
        "finality_min_weight": 1,
        "wins_required": 1,
        "k_min": 1,
        # Devnet is its own deterministic network; pin the windows so changing
        # testnet's block cadence cannot rewrite a devnet fixture's history.
        "claim_window": 64,
        "mempool_ttl_blocks": 64,
        "snapshot_interval": 100,
        "coinbase_maturity": 20,
        # Devnet keeps the twenty-ply schedule it was pinned on. It inherits
        # testnet's fields wholesale, and testnet's floor is thirty plies
        # (fifteen moves a side); without this the devnet rules hash -- and every
        # block hash and genesis fixture built on it -- would move with a change
        # that is about testnet's flag pathology, not about devnet.
        "min_plies": 20,
        # Devnet plays its games against a fixed fake clock and inherits the
        # ten-minute standard clock it pinned its genesis fixtures on; both are
        # the network defaults, so nothing here overrides them.
        # Devnet keeps the epoch-schedule-only bootstrap window. Its scripted
        # stack (deploy/bootstrap_devnet_stack.py) ends the window exactly at the
        # first matchable epoch, which is what its relay config assumes, and the
        # genesis faucet funds every fee the bootstrap needs -- the maturity floor
        # in ``bootstrap_covers_maturity`` exists for a chain with no premine and
        # is inert here. Flipping it would move BOOTSTRAP_HEIGHT and every pinned
        # devnet fixture for no gain.
        "bootstrap_covers_maturity": False,
        "ban_blocks": 50,
        "timeout_dispute_window": 2,
        # Devnet inherits testnet's parameters wholesale, so the drand switch has
        # to be turned off explicitly: fixtures pin block hashes, and a drand
        # round would make every devnet history depend on a public beacon.
        "drand_chain": None,
        "drand_period_seconds": None,
        "drand_genesis_time": None,
        "genesis_timestamp": 1_700_000_000,
        "genesis_hash": "e07ad40f8ef7d2031b6ef590f99a4e2f3edce5afd47660a8a49f4420eda37e06",
    }
)
"""In-process network for tests and CI: mock engines, zero seal difficulty."""

NETWORKS: Final[dict[str, NetworkParams]] = {
    params.network_id: params for params in (TESTNET, MAINNET, DEVNET)
}


RULES_HASH_EXCLUDED: Final[frozenset[str]] = frozenset(
    {
        # Identity and deployment, not rules. ``genesis_hash`` would be circular
        # (the header that commits the digest *is* what the pin names), and
        # ``genesis_timestamp`` is committed by the genesis document instead.
        "network_id",
        "address_hrp",
        "genesis_timestamp",
        "genesis_hash",
        # Node policy: what this process keeps and how much it fetches. A node
        # with a different mempool TTL validates every block identically.
        "snapshot_interval",
        "mempool_ttl_blocks",
        "reorg_depth",
    }
)
"""Fields of :class:`NetworkParams` that are not part of the rule set.

Everything else is consensus: two nodes that disagree about one of the remaining
fields will disagree about some block, and the genesis header's ``rules_hash``
is what makes that disagreement visible at connect instead of at height N
(audit D-14).
"""


def rules_hash(params: NetworkParams) -> str:
    """``H("sccp/v1/rules", consensus-relevant NetworkParams)`` as lowercase hex."""
    payload = params.model_dump(mode="json", exclude=set(RULES_HASH_EXCLUDED))
    return domain_hex(Domain.RULES, payload)


def get_network(network: str | NetworkParams) -> NetworkParams:
    """Resolve a network id (or pass a :class:`NetworkParams` through)."""
    if isinstance(network, NetworkParams):
        return network
    try:
        return NETWORKS[network]
    except KeyError:
        known = ", ".join(sorted(NETWORKS))
        raise NetworkError(f"unknown network {network!r}; known networks: {known}") from None


def network_ids() -> tuple[str, ...]:
    """All known network ids, sorted."""
    return tuple(sorted(NETWORKS))
