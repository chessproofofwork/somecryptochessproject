"""Finality checkpoints, attestations and the equivocation slash.

Finality is the one consensus feature that signs a statement about an *earlier*
block. A roster seat signs::

    H("sccp/v1/checkpoint", {network, height, block_hash})

where ``block_hash`` is the checkpoint header's hash **without** its optional
finality set. Excluding that set is deliberate: the header already exists when
the signature is produced, and a block cannot commit to signatures over itself.
The attestations then ride in a later block header, where they are covered by
that block's normal hash.

The quorum is finality weight, not a count: a checkpoint is final when

    3 * attested_weight >= 2 * total_weight

over the miners eligible at the checkpoint height. A set below the threshold is
valid -- that is how signatures accumulate -- but it does not finalise anything.
Once a checkpoint is final, :class:`sccp.chain.chain.Chain` refuses to adopt a
branch whose block at that height is a different checkpoint.

The slash is separate from score slashing: one entity signing two different
block hashes for the same checkpoint height is a contradiction no honest seat
can produce, so its unvested coinbase is burned and the seat is de-registered.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from sccp.chain.slashing import forfeit_pending_rewards
from sccp.chain.state import State, epoch_end_height, epoch_of
from sccp.config import NetworkParams
from sccp.crypto.pq import HybridKeypair, hybrid_sign_domain, hybrid_verify_domain
from sccp.errors import FinalityError
from sccp.protocol.models import FinalityAttestation, FinalitySet, RosterMember, Transaction
from sccp.serialization import Domain, domain_hex

FINALITY_NUMERATOR = 2
FINALITY_DENOMINATOR = 3
"""The 2/3 finality-weight threshold in :func:`threshold_reached`."""

EQUIVOCATION_KEYS = frozenset({"first", "second", "public_key"})
"""Exactly the payload keys a ``slash_equivocation`` transaction may carry."""


@dataclass(frozen=True, slots=True)
class FinalityCheckpoint:
    """The checkpoint header a block's attestations refer to.

    ``block_hash`` is :func:`sccp.chain.block.checkpoint_hash`, which excludes
    the checkpoint header's own finality set. ``state`` is the state **after**
    the checkpoint block, because the eligible roster and bonds are read from
    that exact height, not from the block that carries the signatures.
    """

    height: int
    block_hash: str
    state: State


@dataclass(frozen=True, slots=True)
class FinalityResult:
    """What one attestation set contributes at a checkpoint."""

    total_weight: int
    attested_weight: int
    threshold_met: bool


def checkpoint_payload(network: str, height: int, block_hash: str) -> dict[str, object]:
    """The exact payload a roster seat signs for one checkpoint."""
    return {"block_hash": block_hash, "height": height, "network": network}


def checkpoint_digest(network: str, height: int, block_hash: str) -> str:
    """``H("sccp/v1/checkpoint", payload)`` as lowercase hex."""
    return domain_hex(Domain.CHECKPOINT, checkpoint_payload(network, height, block_hash))


def checkpoint_height_for_tip(tip_height: int, params: NetworkParams) -> int | None:
    """The greatest epoch-end height at or below ``tip_height``.

    Finality is defined only at an epoch boundary, and a checkpoint can only be
    attested by a block *after* it. A tip before the first boundary returns
    ``None``.
    """
    if tip_height < params.epoch_length - 1:
        return None
    return ((tip_height + 1) // params.epoch_length) * params.epoch_length - 1


def sign_attestation(
    keypair: HybridKeypair,
    *,
    network: str,
    height: int,
    block_hash: str,
    signer: str,
) -> FinalityAttestation:
    """Build and hybrid-sign one checkpoint attestation."""
    signature = hybrid_sign_domain(
        keypair, Domain.CHECKPOINT, checkpoint_payload(network, height, block_hash)
    )
    return FinalityAttestation(
        network=network,
        height=height,
        block_hash=block_hash,
        signer=signer,
        signature=signature.hex(),
    )


def _checkpoint_roster(state: State, height: int) -> tuple[int, Mapping[str, RosterMember]]:
    """The eligible roster at ``height`` and its epoch number."""
    epoch = epoch_of(height, state.params)
    record = state.epochs.get(epoch)
    if record is None or not record.matchable:
        return epoch, {}
    return epoch, record.roster


def eligible_weights(state: State, height: int) -> dict[str, int]:
    """``address -> settled-win weight`` for miners eligible at ``height``.

    Weight is ``max(finality_min_weight, wins)`` over the checkpoint's own
    eligible roster (docs/design/NO_BOND.md §4). A seat's weight is the games it
    has actually won, read from consensus state (``miner_stats[wins]``), not the
    capital it once locked, so buying finality means buying *wins* -- the same
    skill-and-compute cost honest mining pays.

    The floor is ``0`` on the public networks: at ``1`` every zero-win seat
    carries a vote, which *is* the zero-bond seat-count fallback that let a fleet
    of free identities buy a 2/3 quorum (audit H-05). With the floor at ``0`` a
    seat that has won nothing contributes nothing to either side of the fraction,
    and a roster of only zero-win seats cannot finalise at all --
    :func:`threshold_reached` refuses a zero total. A zero-weight seat stays in
    the map, so an attestation from one is a valid but worthless signature rather
    than a distinct error class.

    Weight is wins in the network's own variants. A win in a chain-registered
    token is counted in :attr:`MinerStats.wins` and subtracted here
    (``wins - token_wins``): a mate-in-one token registered for one fee would
    otherwise mint a 2/3 quorum out of games no one had to play, which is the
    same zero-cost identity hole audit H-05 closed, one registration later.
    """
    epoch, roster = _checkpoint_roster(state, height)
    weights: dict[str, int] = {}
    floor = state.params.finality_min_weight
    for address in roster:
        if not state.matchable(address, epoch):
            continue
        if address not in state.accounts:
            continue
        stats = state.miner_stats.get(address)
        wins = max(0, stats.wins - stats.token_wins) if stats is not None else 0
        weights[address] = max(floor, wins)
    return weights


def threshold_reached(attested_weight: int, total_weight: int) -> bool:
    """Whether ``attested_weight`` is at least two thirds of ``total_weight``."""
    if total_weight <= 0:
        return False
    return attested_weight * FINALITY_DENOMINATOR >= total_weight * FINALITY_NUMERATOR


def verify_attestations(
    checkpoint: FinalityCheckpoint,
    finality: FinalitySet,
    *,
    network: str,
    block_height: int,
) -> FinalityResult:
    """Verify every attestation against the checkpoint's eligible roster.

    Raises :class:`~sccp.errors.FinalityError` for a wrong network, non-boundary
    checkpoint, a checkpoint older than ``attestation_window_epochs``, a signer
    outside the eligible roster, a signer the roster still names but the
    checkpoint no longer weights, a duplicate signer, or a bad signature. A valid
    set with less than 2/3 of the weight returns ``threshold_met=False`` and is
    still a legal block.
    """
    params = checkpoint.state.params
    if checkpoint.height != finality.height or checkpoint.block_hash != finality.block_hash:
        raise FinalityError("attestations name a different checkpoint than the chain supplied")
    if finality.height >= block_height:
        raise FinalityError("a checkpoint must be older than the block carrying its attestations")
    epoch = epoch_of(finality.height, params)
    if epoch_end_height(epoch, params) != finality.height:
        raise FinalityError(f"height {finality.height} is not an epoch-boundary checkpoint")
    # A checkpoint is only attestable while it is inside the network's window. The
    # bound exists so ``retention.prune_epochs`` can drop old epoch records without
    # ever invalidating a block that used to be valid: the roster this check needs
    # is the one the record holds. It is arithmetic on heights and a committed
    # parameter, so every node draws the line in the same place (audit L-07).
    age = epoch_of(block_height, params) - epoch
    if age > params.attestation_window_epochs:
        raise FinalityError(
            f"the checkpoint at {finality.height} is {age} epochs old; this network "
            f"attests at most {params.attestation_window_epochs}"
        )
    _, roster = _checkpoint_roster(checkpoint.state, finality.height)
    weights = eligible_weights(checkpoint.state, finality.height)
    if not weights:
        raise FinalityError("the checkpoint has no eligible finality roster")
    payload = checkpoint_payload(network, finality.height, finality.block_hash)
    seen: set[str] = set()
    attested = 0
    for attestation in finality.attestations:
        if attestation.network != network:
            raise FinalityError(
                f"attestation is for {attestation.network!r}, this block is {network!r}"
            )
        if attestation.height != finality.height or attestation.block_hash != finality.block_hash:
            raise FinalityError("an attestation names a different checkpoint")
        if attestation.signer in seen:
            raise FinalityError(f"{attestation.signer} attests twice in one set")
        member = roster.get(attestation.signer)
        if member is None:
            raise FinalityError(f"{attestation.signer} is not on the checkpoint roster")
        if attestation.signer not in weights:
            # The roster is snapshotted when the epoch opens, but eligibility is
            # re-checked against the checkpoint's own state. A seat slashed
            # inside that epoch (``block.py`` opens the epoch before it applies
            # the body) is still on the roster and still signs a valid payload,
            # so without this guard the weight lookup below raised ``KeyError``
            # and took the block connection with it.
            raise FinalityError(
                f"{attestation.signer} is on the checkpoint roster but carries no weight there"
            )
        try:
            valid = hybrid_verify_domain(
                bytes.fromhex(member.public_key),
                Domain.CHECKPOINT,
                payload,
                bytes.fromhex(attestation.signature),
            )
        except ValueError as exc:
            raise FinalityError(f"{attestation.signer} has malformed key or signature") from exc
        if not valid:
            raise FinalityError(f"{attestation.signer}'s checkpoint signature does not verify")
        seen.add(attestation.signer)
        attested += weights[attestation.signer]
    total = sum(weights.values())
    return FinalityResult(
        total_weight=total,
        attested_weight=attested,
        threshold_met=threshold_reached(attested, total),
    )


def apply_finality_set(
    state: State,
    finality: FinalitySet,
    checkpoint: FinalityCheckpoint,
    *,
    block_height: int,
) -> FinalityResult:
    """Verify ``finality`` and advance ``state``'s finalised checkpoint if due."""
    result = verify_attestations(
        checkpoint, finality, network=state.network, block_height=block_height
    )
    if not result.threshold_met:
        return result
    if finality.height < state.finalized_height:
        return result
    if finality.height == state.finalized_height:
        if finality.block_hash != state.finalized_hash:
            raise FinalityError(
                f"checkpoint {finality.height} is already final as {state.finalized_hash}, "
                f"not {finality.block_hash}"
            )
        return result
    state.finalized_height = finality.height
    state.finalized_hash = finality.block_hash
    state.mark_finality()
    return result


def _parse_attestation(value: object, name: str) -> FinalityAttestation:
    try:
        return FinalityAttestation.model_validate(value)
    except ValueError as exc:
        raise FinalityError(f"{name} is not a valid finality attestation: {exc}") from None


def validate_equivocation(
    state: State, tx: Transaction, height: int
) -> tuple[str, str, FinalityAttestation, FinalityAttestation]:
    """Validate two conflicting attestations by one registered seat.

    Returns ``(signer, public_key, first, second)``. The signatures are checked
    here, so :func:`apply_equivocation` can only ever burn a bond the evidence
    actually proves.
    """
    del height
    unknown = sorted(set(tx.payload) - EQUIVOCATION_KEYS)
    if unknown:
        raise FinalityError(f"unknown slash_equivocation payload fields: {unknown}")
    first = _parse_attestation(tx.payload.get("first"), "first")
    second = _parse_attestation(tx.payload.get("second"), "second")
    if first.network != state.network or second.network != state.network:
        raise FinalityError("equivocation evidence is for another network")
    if first.signer != second.signer:
        raise FinalityError("equivocation evidence names two different signers")
    if first.height != second.height:
        raise FinalityError("equivocation evidence must name the same checkpoint height")
    if first.block_hash == second.block_hash:
        raise FinalityError("the two attestations name the same block, which proves nothing")
    account = state.accounts.get(first.signer)
    if account is None or account.public_key is None:
        raise FinalityError(f"{first.signer} has no registered public key")
    payload = checkpoint_payload(state.network, first.height, first.block_hash)
    other = checkpoint_payload(state.network, second.height, second.block_hash)
    try:
        first_valid = hybrid_verify_domain(
            bytes.fromhex(account.public_key),
            Domain.CHECKPOINT,
            payload,
            bytes.fromhex(first.signature),
        )
        second_valid = hybrid_verify_domain(
            bytes.fromhex(account.public_key),
            Domain.CHECKPOINT,
            other,
            bytes.fromhex(second.signature),
        )
    except ValueError as exc:
        raise FinalityError("equivocation evidence has malformed key or signature") from exc
    if not first_valid or not second_valid:
        raise FinalityError("equivocation evidence has a signature that does not verify")
    return first.signer, account.public_key, first, second


def apply_equivocation(state: State, tx: Transaction, height: int) -> None:
    """Punish an equivocating seat without a bond.

    There is no bond to burn (docs/design/NO_BOND.md §5), so the cost is what a
    seat accrues by playing: its unvested coinbase earnings -- native *and*
    every variant-token coinbase (audit M-08) -- are forfeited, and its finality
    weight -- ``miner_stats.wins`` less the token wins that never carried weight
    -- is reset to zero. It is then banned for ``ban_blocks``. A seat only has
    weight worth attacking after it has won many games, and this destroys
    exactly that.
    """
    signer, _, _, _ = validate_equivocation(state, tx, height)
    forfeit_pending_rewards(state, signer)
    account = state.ensure(signer)
    stats = state.miner_stats.get(signer)
    if stats is not None:
        stats.wins = 0
        stats.token_wins = 0
    account.banned_until = max(account.banned_until, height + state.params.ban_blocks)
    # A witness record left behind would keep the seat in the clock-witness set
    # after it has been shown to equivocate, so it leaves with the ban.
    state.witnesses.pop(signer, None)


__all__ = [
    "EQUIVOCATION_KEYS",
    "FINALITY_DENOMINATOR",
    "FINALITY_NUMERATOR",
    "FinalityCheckpoint",
    "FinalityResult",
    "apply_equivocation",
    "apply_finality_set",
    "checkpoint_digest",
    "checkpoint_height_for_tip",
    "checkpoint_payload",
    "eligible_weights",
    "sign_attestation",
    "threshold_reached",
    "validate_equivocation",
    "verify_attestations",
]
