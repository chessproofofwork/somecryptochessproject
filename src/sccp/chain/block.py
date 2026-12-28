"""Header and block validation (PROTOCOL.md sections 9 and 12).

``connect_block`` is the single entry point that turns a parent state plus a
block into a child state. It runs cheap checks first and expensive chess replay
last, in this order:

1. header shape, network, height, parent hash;
2. timestamp against median time past and the two-hour future bound;
3. epoch arithmetic, the epoch beacon and the roster root;
4. declared ``wins_required``/``seal_bits`` against the retarget schedule;
5. the seal;
6. body size, tx ids, merkle root;
7. coinbase maturity, transactions, proofs (the expensive part), coinbase value;
8. ``state_root`` against the state the block actually produces.

A block that reaches step 8 but disagrees on ``state_root`` is invalid, not
"almost valid": the root is what a light client would trust later.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import lru_cache
from typing import Final, NoReturn

from sccp.chain.difficulty import (
    Difficulty,
    earned_block_work,
    next_difficulty,
    recent_timestamp_window,
    seal_valid,
)
from sccp.chain.finality import FinalityCheckpoint, apply_finality_set
from sccp.chain.retention import (
    EPOCH_COMMITMENT_RETENTION_EPOCHS,
    TIMEOUT_CLAIM_RETENTION_WINDOWS,
    prune_epoch_commitments,
    prune_epochs,
    prune_settled_timeout_claims,
)
from sccp.chain.state import (
    ZERO_HASH,
    EpochRecord,
    MatchRecord,
    ProofRecord,
    State,
    epoch_end_height,
    epoch_of,
    first_matchable_epoch,
)
from sccp.chain.tx import (
    HTLC_CLOSE_RETENTION_BLOCKS,
    apply_transaction,
    onboarding_reserve_address,
    plan_swaps,
    tx_size,
    txid,
    validate_transaction,
)
from sccp.chess.openings import OpeningBook, book_for
from sccp.config import NetworkParams, VariantParams, units_per_coin
from sccp.errors import (
    BlockValidationError,
    ConfigError,
    FinalityError,
    OpeningBookError,
    ProofVerificationError,
    SerializationError,
    StateError,
    TimeoutClaimError,
    TxValidationError,
)
from sccp.protocol.beacon import (
    MTP_WINDOW,
    compute_beacon,
    derive_drand_round,
    median_time_past,
)
from sccp.protocol.drand import QUICKNET_VERIFIER
from sccp.protocol.models import (
    Beacon,
    BeaconReveal,
    Block,
    BlockHeader,
    Transaction,
    WinProof,
)
from sccp.protocol.pairing import RosterEntry
from sccp.protocol.verification import ProofContext, verify_win_proof
from sccp.serialization import (
    DIGEST_SIZE,
    Domain,
    canonical_json,
    domain_hex,
    merkle_leaf,
    merkle_node,
)
from sccp.variants import STANDARD_VARIANT

HEADER_VERSION: Final = 1
"""The only block header version this implementation accepts."""

MAX_FUTURE_SECONDS: Final = 2 * 60 * 60
"""A timestamp may be at most two hours ahead of the verifier's clock."""


class BlockFailure(StrEnum):
    """Stable machine-readable reasons a block can fail."""

    SCHEMA = "schema"
    NETWORK = "network"
    HEIGHT = "height"
    PREV_HASH = "prev-hash"
    MERKLE = "merkle"
    STATE_ROOT = "state-root"
    ROSTER_ROOT = "roster-root"
    TIMESTAMP = "timestamp"
    EPOCH = "epoch"
    BEACON = "beacon"
    DRAND = "drand"
    DIFFICULTY = "difficulty"
    SEAL = "seal"
    SIZE = "size"
    COINBASE = "coinbase"
    PROOFS = "proofs"
    TRANSACTIONS = "transactions"
    FINALITY = "finality"
    DUPLICATE = "duplicate"
    GENESIS = "genesis"


def _fail(reason: BlockFailure, message: str, *, txid: str | None = None) -> NoReturn:
    raise BlockValidationError(reason, message, txid=txid)


def header_payload(header: BlockHeader, *, include_finality: bool = True) -> dict[str, object]:
    """The exact mapping a header hash commits to.

    The drand attestation is present in the preimage only when the header
    carries one, i.e. on the opening block of an epoch on a drand network.
    Everywhere else the two keys are omitted rather than null, so a header
    without an attestation encodes exactly as it did before drand became a
    network parameter and existing histories keep their hashes.

    ``include_finality=False`` is how a checkpoint is signed: the attestations
    in a header cannot be part of the digest they themselves carry, and omitting
    the key when the set is absent keeps every old block hash stable.
    """
    payload: dict[str, object] = {
        "version": header.version,
        "network": header.network,
        "height": header.height,
        "prev_hash": header.prev_hash,
        "merkle_root": header.merkle_root,
        "state_root": header.state_root,
        "roster_root": header.roster_root,
        "timestamp": header.timestamp,
        "epoch": header.epoch,
        "beacon_hash": header.beacon_hash,
        "wins_required": header.wins_required,
        "seal_bits": header.seal_bits,
        "seal_nonce": header.seal_nonce,
        "proofs_settled": header.proofs_settled,
        "miner": header.miner,
    }
    if header.drand_signature is not None:
        payload["drand_round"] = header.drand_round
        payload["drand_signature"] = header.drand_signature
    if header.rules_hash is not None:
        payload["rules_hash"] = header.rules_hash
    if include_finality and header.finality is not None:
        payload["finality"] = header.finality.model_dump(mode="json")
    return payload


def block_hash(header: BlockHeader) -> str:
    """``H("sccp/v1/header", header)`` as lowercase hex."""
    return domain_hex(Domain.HEADER, header_payload(header))


def checkpoint_hash(header: BlockHeader) -> str:
    """The header hash a finality attestation signs, without its finality set."""
    return domain_hex(Domain.HEADER, header_payload(header, include_finality=False))


def body_root(items: list[str] | tuple[str, ...]) -> str:
    """Merkle root of an ordered list of txids/proof ids.

    The shared construction is keyed by a string, so the key is the
    item's position: leaves are ``sha256(0x00 || str(i) || 0x00 || json(item))``
    in *given* order (no sorting), an odd node is promoted unchanged.
    """
    if not items:
        return ZERO_HASH
    level = [merkle_leaf(str(index), item) for index, item in enumerate(items)]
    while len(level) > 1:
        level = [
            merkle_node(level[i], level[i + 1]) if i + 1 < len(level) else level[i]
            for i in range(0, len(level), 2)
        ]
    return level[0].hex()


def body_merkle_path(items: Sequence[str], index: int) -> tuple[str | None, ...]:
    """The sibling digests proving ``items[index]`` is committed by :func:`body_root`.

    One entry per level, leaf first. ``None`` marks a level where the node had
    no sibling, because :func:`body_root` promotes an odd last node unchanged:
    there is nothing to multiply by. A verifier that does not hold the whole
    body therefore needs only ``index``, ``count`` and this path to check that
    one transaction or proof is in a block it has a header for.
    """
    if not 0 <= index < len(items):
        raise StateError(f"index {index} is outside the {len(items)} body items")
    level = [merkle_leaf(str(at), item) for at, item in enumerate(items)]
    at = index
    path: list[str | None] = []
    while len(level) > 1:
        sibling = at ^ 1
        path.append(level[sibling].hex() if sibling < len(level) else None)
        level = [
            merkle_node(level[i], level[i + 1]) if i + 1 < len(level) else level[i]
            for i in range(0, len(level), 2)
        ]
        at //= 2
    return tuple(path)


def verify_body_merkle_path(
    root: str,
    *,
    index: int,
    count: int,
    item: str,
    path: Sequence[str | None],
) -> bool:
    """Whether ``item`` at ``index`` of ``count`` folds to ``root``.

    The promotion rule is checked rather than assumed: a level of odd width has
    no sibling for its last node, so a path that supplies one is refused, and a
    node in the middle of a level may not be promoted either. ``count`` is part
    of the proof even though it is not hashed on its own -- a different count
    gives a different tree, so a lie about it cannot reproduce the root.
    """
    if count < 1 or not 0 <= index < count or not isinstance(root, str):
        return False
    width = count
    levels = 0
    while width > 1:
        width = (width + 1) // 2
        levels += 1
    if len(path) != levels:
        return False
    digest = merkle_leaf(str(index), item)
    at = index
    width = count
    for sibling in path:
        if at ^ 1 < width:
            if sibling is None:
                return False
            try:
                other = bytes.fromhex(sibling)
            except ValueError:
                return False
            if len(other) != DIGEST_SIZE:
                return False
            digest = merkle_node(digest, other) if at % 2 == 0 else merkle_node(other, digest)
        elif sibling is not None:
            # Nothing was promoted at this level, or this node was.
            return False
        at //= 2
        width = (width + 1) // 2
    return digest.hex() == root


def merkle_root_of(block: Block) -> str:
    """``[coinbase_txid, txids..., proof_ids...]`` in that order (plan 5.11)."""
    items: list[str] = []
    if block.coinbase is not None:
        items.append(txid(block.coinbase))
    items.extend(txid(tx) for tx in block.transactions)
    items.extend(proof.proof_id for proof in block.proofs)
    return body_root(items)


def block_size(block: Block) -> int:
    """Canonical byte size of the whole block."""
    return len(canonical_json(block.model_dump(mode="json", by_alias=True)))


def block_subsidy(params: NetworkParams, height: int, minted: int) -> int:
    """``subsidy >> (height // halving_interval)``, clamped to the supply cap."""
    if params.halving_interval is None:
        amount = params.subsidy
    else:
        amount = params.subsidy >> (height // params.halving_interval)
    cap = params.max_money
    if cap is not None:
        amount = min(amount, max(0, cap - minted))
    return amount


def bootstrap_end_height(params: NetworkParams) -> int:
    """Last height at which a block may carry no proofs at all.

    Availability is committed two epochs ahead (plan 5.5.8), so epoch 2 is the
    first nominal matchable epoch but no availability transaction for it can
    exist: epoch 0 has no antecedent. Nothing is lost -- the reveal for epoch 2
    would have to be committed in epoch 0 as well -- so the first epoch that can
    actually hold a roster is ``first_matchable_epoch + 1``.

    Proofs additionally may only reference an epoch that has *ended*
    (plan 5.10), so the first block that can carry a proof is the first block of
    the epoch after that. Both facts collapse into this one bound: up to and
    including the last block of the first realizable matchable epoch ``k`` cannot
    be met by anybody, and demanding it would deadlock a fresh chain forever.
    "The protocol stalls rather than lowering ``k``" (plan 5.10) is about roster
    depth; it cannot mean a chain that can never leave genesis.

    The roster bound is not the only thing a fresh chain owes, though. A
    transaction -- including the ``register``/``availability``/``reveal`` that
    build that first roster -- has to pay a fee, and the only balance a chain
    with no premine can pay one with is a coinbase older than
    ``coinbase_maturity``. The first coinbase a chain mints is credited at height
    1, so the first spendable unit exists at ``1 + coinbase_maturity``; on
    mainnet the roster bound above stops at 79 and that height is 101. Blocks
    80-100 would therefore owe three proofs at a height where nobody can buy the
    transactions that make one, and the chain would stop 21 blocks short of its
    own first coin (GA-12-01 in docs/audits/GOAL_ALIGNMENT_12_8_26.md). When
    ``bootstrap_covers_maturity`` is set the window reaches the first spendable
    coinbase, which is also why the heartbeat exists above it: one fee-paying
    transaction per block is enough to carry the ledger from there until the
    first roster can win a game.

    The exemption is a pure function of the parameters and height, so every node
    derives the same answer and no miner can extend it.
    """
    scheduled = epoch_end_height(first_matchable_epoch(params) + 1, params)
    if not params.bootstrap_covers_maturity:
        return scheduled
    return max(scheduled, params.coinbase_maturity + 1)


def required_proofs(params: NetworkParams, height: int, wins_required: int) -> int:
    """How many proofs a block at ``height`` must carry (zero during bootstrap)."""
    if height <= bootstrap_end_height(params):
        return 0
    return wins_required


def weighed_proofs(proofs: Sequence[WinProof], miner: str) -> int:
    """How many of ``proofs`` are *weighed* at this block's miner.

    There are two kinds of token on this chain. Native **ZQWX** is standard
    chess: the trusted game, the asset the block subsidy is paid in, and the
    only thing a block's proof quota is filled from. Everything else -- C960
    included -- is a **custom token**, an ordinary chain-registered asset whose
    proofs are unweighed extras: they settle a game, credit the winner and mint
    their own token, and buy nothing ZQWX buys -- no quota slot, no chain work,
    no finality weight.

    A proof is weighed when it is a standard-chess win by the miner that seals
    the block. A standard proof won by anyone else is not allowed at all
    (:func:`check_proof`), and a custom token's proof is never weighed whoever
    won it.

    This is the number the header's ``proofs_settled`` commits, the count the
    block's proof quota is checked against and the count the chess term of
    chain work is credited for. Committing it (rather than ``len(block.proofs)``)
    is what keeps the proof-count retarget a pure function of headers: a light
    client that holds no bodies still replays the same schedule, and a token's
    extra proofs cannot mask a starved roster's window.
    """
    return sum(1 for proof in proofs if proof.variant == STANDARD_VARIANT and proof.winner == miner)


def proofless_allowed(params: NetworkParams, height: int) -> bool:
    """Whether a block at ``height`` may be a heartbeat: no proofs, no subsidy.

    Past :func:`bootstrap_end_height` a block owes ``wins_required`` proofs, but
    a chain can run out of them: a two-miner roster plays fewer games per epoch
    than the epoch has blocks, and every settled proof is spent once. Demanding
    a proof unconditionally then deadlocks the chain -- no block may be added, so
    the availability and reveal transactions that build the next roster can
    never be mined, so no proof is ever produced again (plan 5.10 is about
    roster depth; it cannot mean a chain that can never leave the state it is
    in).

    A proofless block is therefore admissible above the bootstrap window, on two
    conditions the validator enforces: it must carry exactly one transaction
    (it exists to move the ledger, not to pad the chain), and it mints no
    subsidy (:func:`minted_subsidy`). Skipping proofs never pays, so the rule
    cannot be farmed; it only unblocks a chain that has no proof to spend. The
    block also earns its seal work only, never the chess term (see
    :func:`sccp.chain.difficulty.earned_block_work`), so a branch made of
    proofless blocks cannot outrun a branch of equal length that carries proofs.

    Exactly one transaction is a consensus rule, not a builder policy: blocks
    are also the chain's clock, and an epoch of ``epoch_length`` blocks can only
    end if the ledger supplies that many blocks' worth of work. Folding a whole
    pool into one proofless block would spend that work while producing one
    block, leaving the chain unable to reach the next boundary until another
    transaction arrives.
    """
    return height > bootstrap_end_height(params)


def variant_subsidy(
    params: NetworkParams,
    variant: str,
    height: int,
    minted: int,
    *,
    variants: Mapping[str, VariantParams] | None = None,
) -> int:
    """``variant.subsidy >> (height // halving_interval)``, clamped to its cap."""
    selected = variants[variant] if variants is not None else params.variant(variant)
    if selected.halving_interval is None:
        amount = selected.subsidy
    else:
        amount = selected.subsidy >> (height // selected.halving_interval)
    if selected.max_supply is not None:
        cap = selected.max_supply * units_per_coin(selected.decimals)
        amount = min(amount, max(0, cap - minted))
    return amount


def minted_subsidy(
    params: NetworkParams, height: int, *, proofs: Sequence[WinProof], minted: int
) -> int:
    """The **native** subsidy a block mints, given the proofs it carries.

    Only a standard-chess proof mints ZQWX. A block whose proofs are all custom
    tokens' mints those tokens instead (see :func:`minted_variant_rewards`) and
    pays its block miner the fees.
    """
    if not proofs:
        # A proofless heartbeat mints nothing; a bootstrap block still earns the
        # native subsidy, which is the behaviour every pre-variant chain has.
        return 0 if proofless_allowed(params, height) else block_subsidy(params, height, minted)
    if not any(proof.variant == STANDARD_VARIANT for proof in proofs):
        return 0
    return block_subsidy(params, height, minted)


def _forfeit_witnesses(work: State, proofs: Sequence[WinProof]) -> tuple[str, ...]:
    """The clock witnesses a block's time-forfeit proofs pay, sorted.

    Witnesses are read from the finalised claim's ``clock_evidence.final.witnesses``;
    a proof that names no claim (or a block with no time-forfeit) names nobody. A
    named address counts only when it could have witnessed the epoch the proof's
    certificate belongs to (:meth:`State.active_witnesses`, which applies the age
    rule and the roster fold). Paying every address a claim names would reimburse
    a seat bought inside that epoch for the very block it helped forge
    (audit H-06).
    """
    witnesses: set[str] = set()
    for proof in proofs:
        if proof.termination != "time_forfeit" or proof.timeout_claim_id is None:
            continue
        claim = work.timeout_claims.get(proof.timeout_claim_id)
        evidence = claim.clock_evidence if claim is not None else proof.clock_evidence
        if evidence is None:
            continue
        eligible = work.active_witnesses(proof.certificate.epoch)
        witnesses.update(
            signature.witness
            for signature in evidence.final.witnesses
            if signature.witness in eligible
        )
    return tuple(sorted(witnesses))


def _split_slice(amount: int, addresses: Sequence[str]) -> dict[str, int]:
    """``amount`` divided evenly over ``addresses``, remainder to the first.

    The rounding remainder goes to the lowest address so the credits sum to
    exactly ``amount`` and the coinbase arithmetic stays exact. An amount that
    cannot give every address a positive share pays nobody: the slice is not
    worth a unit per head, so it stays where it was rather than becoming dust.
    """
    if amount <= 0 or not addresses:
        return {}
    ordered = sorted(set(addresses))
    each = amount // len(ordered)
    if each <= 0:
        return {}
    payouts = {address: each for address in ordered}
    payouts[ordered[0]] += amount - each * len(ordered)
    return payouts


def witness_forfeit_payouts(
    work: State, params: NetworkParams, proofs: Sequence[WinProof], subsidy: int
) -> dict[str, int]:
    """Split the time-forfeit witness slice of ``subsidy`` across the witnesses.

    When a block carries at least one **standard-chess** ``time_forfeit`` proof,
    the witnesses that settled the claims it finalises share ``subsidy *
    witness_time_forfeit_share_bps / 10000`` (docs/design/NO_BOND.md §6). The
    miner's coinbase is reduced by exactly the returned total, so total issuance
    is unchanged, and the split is a deterministic function of the block's proofs
    and the state they leave -- the same reason the old stall slash was
    deterministic.

    The slice is a share of the *native* subsidy, so only a standard-chess forfeit
    earns it. A custom token's forfeit pays its witnesses the same slice of that
    token's own mint (:func:`token_reward_payouts`): a token's flag games never
    reach into ZQWX accounting, and a ZQWX witness is never paid in a token.
    """
    if subsidy <= 0:
        return {}
    slice_total = subsidy * params.witness_time_forfeit_share_bps // 10_000
    witnesses = _forfeit_witnesses(
        work, [proof for proof in proofs if proof.variant == STANDARD_VARIANT]
    )
    return _split_slice(slice_total, witnesses)


def minted_variant_rewards(
    params: NetworkParams,
    height: int,
    *,
    proofs: Sequence[WinProof],
    minted_assets: Mapping[str, int],
    variants: Mapping[str, VariantParams] | None = None,
) -> dict[str, int]:
    """The non-native tokens a block at ``height`` mints, keyed by asset id.

    Every variant represented in the block mints its scheduled subsidy once.
    Standard proofs are native and never appear here. ``variants`` extends the
    network's built-in registry with chain-registered tokens.
    """
    rewards: dict[str, int] = {}
    seen: set[str] = set()
    for proof in proofs:
        if proof.variant in seen:
            continue
        seen.add(proof.variant)
        selected = (
            variants[proof.variant] if variants is not None else params.variant(proof.variant)
        )
        if selected.native or selected.asset is None:
            continue
        amount = variant_subsidy(
            params,
            selected.name,
            height,
            minted_assets.get(selected.asset, 0),
            variants={selected.name: selected},
        )
        if amount:
            rewards[selected.asset] = amount
    return rewards


def token_reward_payouts(
    work: State,
    params: NetworkParams,
    miner: str,
    proofs: Sequence[WinProof],
    minted: Mapping[str, int],
    variants: Mapping[str, VariantParams],
) -> tuple[dict[str, dict[str, int]], dict[str, dict[str, int]]]:
    """Divide each custom token's block mint between sealer, witnesses and winners.

    Returns ``(credits, witness_payouts)``, both keyed ``asset -> address ->
    amount``. ``credits`` mature like the native coinbase -- the sealer's
    settlement share and the shares of the proofs that earned the mint -- while
    ``witness_payouts`` are spendable service income, exactly as the native
    witness slice is.

    A custom token's proofs are unweighed extras: any miner who filled the quota
    may carry them, whoever won them. So the variant's minted subsidy for the
    block (:func:`minted_variant_rewards`, minted once per variant) is divided by
    a rule that does not depend on *whose* proof it is, which is what makes the
    result a deterministic function of the block:

    * the time-forfeit witness slice first, in the token itself, when the block
      carries a forfeit proof of that variant --
      :data:`~sccp.config.NetworkParams.witness_time_forfeit_share_bps` of that
      variant's mint, across the same eligible witnesses as the native slice;
    * then the sealer's settlement share
      (:data:`~sccp.config.NetworkParams.token_settlement_share_bps`) to
      ``miner``, for the block space and the settlement;
    * then what is left, divided evenly across the proofs of that variant the
      block carries, remainder to the lowest ``proof_id``, each share to its
      winner.

    A miner who won every proof of that variant in the block still receives the
    whole mint (settlement share plus every winner share), so a self-mined token
    pays exactly what it paid before custom tokens could be carried for someone
    else. The shares sum to the minted amount to the unit, which is what keeps
    :attr:`State.minted_assets` equal to the coinbase's ``variant_rewards``.
    """
    by_asset = {
        candidate.asset: candidate for candidate in variants.values() if candidate.asset is not None
    }
    credits: dict[str, dict[str, int]] = {}
    witness_payouts: dict[str, dict[str, int]] = {}
    for asset, amount in minted.items():
        if amount <= 0:
            continue
        selected = by_asset.get(asset)
        variant = selected.name if selected is not None else None
        earned = sorted(
            (proof for proof in proofs if proof.variant == variant),
            key=lambda proof: proof.proof_id,
        )
        if not earned:
            # No proof names this variant, which ``minted_variant_rewards`` cannot
            # produce; credit the whole amount to the sealer rather than drop a
            # minted unit on the floor (issuance must match the coinbase).
            credits[asset] = {miner: amount}
            continue
        slice_total = amount * params.witness_time_forfeit_share_bps // 10_000
        paid_witnesses = _split_slice(slice_total, _forfeit_witnesses(work, earned))
        remainder = amount - sum(paid_witnesses.values())
        settlement = remainder * params.token_settlement_share_bps // 10_000
        pool = remainder - settlement
        shares: dict[str, int] = {}
        if settlement > 0:
            shares[miner] = shares.get(miner, 0) + settlement
        each = pool // len(earned)
        for index, proof in enumerate(earned):
            share = each + (pool - each * len(earned) if index == 0 else 0)
            if share > 0:
                shares[proof.winner] = shares.get(proof.winner, 0) + share
        if paid_witnesses:
            witness_payouts[asset] = paid_witnesses
        if shares:
            credits[asset] = shares
    return credits, witness_payouts


@dataclass(frozen=True, slots=True)
class ConnectedBlock:
    """A block that passed every check, with the state it produces."""

    block: Block
    block_hash: str
    #: Seal work plus chess work only when the block carried its proofs.
    work: int
    state: State


def epoch_beacon(
    params: NetworkParams,
    state: State,
    epoch: int,
    parent_hash: str,
    *,
    drand_round: int | None = None,
    drand_signature: str | None = None,
) -> Beacon | None:
    """``B_e`` from the reveals recorded for ``epoch`` and the hash at ``H_e``.

    ``state`` must be the state at ``H_e`` (the parent of the epoch's first
    block). Epochs before :func:`first_matchable_epoch` have no beacon at all.
    ``drand_round``/``drand_signature`` are the attestation the opening block
    carries; on a drand network they are mandatory and :func:`connect_block`
    checks them before this function mixes them in.
    """
    if epoch < first_matchable_epoch(params):
        return None
    availability = state.availability.get(epoch, {})
    entries: list[BeaconReveal] = []
    for miner, nonce in sorted(state.reveals.get(epoch, {}).items()):
        committed = availability.get(miner)
        if committed is None:
            continue
        entries.append(BeaconReveal(miner=miner, commitment=committed.commitment, nonce=nonce))
    return compute_beacon(
        network=params.network_id,
        epoch=epoch,
        block_hash=parent_hash,
        reveals=entries,
        drand_round=drand_round,
        drand_signature=drand_signature,
    )


def expected_drand_round(params: NetworkParams, parent_state: State) -> int | None:
    """The pinned round an epoch's opening block must attest to, if any.

    The round is derived from the median time past over the parent's last
    :data:`~sccp.protocol.beacon.MTP_WINDOW` timestamps, so every node computes
    the same round from the same history with no clock of its own. It is always
    a *past* round: the boundary cannot be sealed before its parent exists, and
    the parent's median is older than the parent. A quicknet outage therefore
    delays a boundary; it can never make the attestation unavailable while the
    block that needs it is still being built.
    """
    if not params.drand_required or not parent_state.timestamps:
        return None
    period = params.drand_period_seconds
    genesis_time = params.drand_genesis_time
    assert period is not None and genesis_time is not None  # NetworkParams validates the pair
    return derive_drand_round(
        median_time_past(parent_state.timestamps[-MTP_WINDOW:]),
        period_seconds=period,
        genesis_time=genesis_time,
    )


@lru_cache(maxsize=64)
def _quicknet_signature(round_number: int, signature: str) -> bool:
    """The pinned verifier, memoised: replays, reorgs and proofs re-ask the same round.

    A verdict is a pure function of the pinned key, the round and the signature,
    and the pairing behind it is pure Python -- ~240 ms, asked once per block for
    the epoch's own beacon besides the boundary block's attestation. The cache
    holds sixty-four pairs and is keyed on the signature too, so a forged one
    misses its way to the verifier instead of riding a neighbour's verdict.
    """
    return QUICKNET_VERIFIER(round_number, signature)


def drand_signature_valid(chain: str, round_number: int, signature: str) -> bool:
    """Whether ``signature`` is the pinned drand signature for ``round_number``.

    Only chains with a bundled verifier are accepted; :class:`NetworkParams`
    refuses any other value, so the ``False`` here is unreachable defence.
    """
    if chain != "quicknet":
        return False
    return _quicknet_signature(round_number, signature)


def _check_drand(params: NetworkParams, header: BlockHeader, parent_state: State) -> None:
    """Enforce the network's drand rule on the block that opens an epoch.

    The switch is the parameter, in both directions: a drand network's beacon
    without an attestation is invalid, and an attestation on a beacon-only
    network is equally invalid. Letting one epoch opt out would be a free bit
    for the colluding roster that controls the reveal nonces, which is the
    whole reason the beacon is mixed with drand in the first place.
    """
    if not params.drand_required:
        if header.drand_round is not None or header.drand_signature is not None:
            _fail(
                BlockFailure.DRAND,
                f"drand is not a consensus input on {params.network_id}, "
                "but the opening block carries an attestation",
            )
        return
    expected = expected_drand_round(params, parent_state)
    if header.drand_round is None or header.drand_signature is None:
        _fail(
            BlockFailure.DRAND,
            "this network's epoch beacon requires a drand round and signature",
        )
    if expected is not None and header.drand_round != expected:
        _fail(
            BlockFailure.DRAND,
            f"drand round is {header.drand_round}, the parent history derives {expected}",
        )
    if not drand_signature_valid(
        params.drand_chain or "", header.drand_round, header.drand_signature
    ):
        _fail(
            BlockFailure.DRAND,
            f"drand signature does not verify for round {header.drand_round} "
            f"against the pinned {params.drand_chain} key",
        )


def _reject_drand(header: BlockHeader) -> None:
    """No attestation outside the block that opens a beacon-carrying epoch."""
    if header.drand_round is not None or header.drand_signature is not None:
        _fail(
            BlockFailure.DRAND,
            "only the block that opens an epoch may carry a drand attestation",
        )


def _check_header_shape(
    block: Block,
    params: NetworkParams,
    parent_state: State,
    parent_hash: str,
) -> None:
    header = block.header
    if header.version != HEADER_VERSION:
        _fail(BlockFailure.SCHEMA, f"unsupported header version {header.version}")
    if header.network != params.network_id:
        _fail(
            BlockFailure.NETWORK,
            f"block is for {header.network!r}, this verifier is on {params.network_id!r}",
        )
    if header.height != parent_state.height + 1:
        _fail(
            BlockFailure.HEIGHT,
            f"block height {header.height} does not follow parent height {parent_state.height}",
        )
    if header.prev_hash != parent_hash:
        _fail(
            BlockFailure.PREV_HASH,
            f"block names parent {header.prev_hash}, expected {parent_hash}",
        )
    if header.epoch != epoch_of(header.height, params):
        _fail(
            BlockFailure.EPOCH,
            f"height {header.height} is in epoch {epoch_of(header.height, params)}, "
            f"header declares {header.epoch}",
        )
    if header.rules_hash is not None:
        # Only height 0 commits the rule set; a later header carrying one would
        # be a second, ambiguous signal for the same fact (audit D-14).
        _fail(BlockFailure.SCHEMA, "only the genesis header may commit a rule set")


def _check_timestamp(block: Block, parent_state: State, now: int | None) -> None:
    header = block.header
    if parent_state.timestamps:
        median = median_time_past(parent_state.timestamps[-MTP_WINDOW:])
        if header.timestamp <= median:
            _fail(
                BlockFailure.TIMESTAMP,
                f"timestamp {header.timestamp} is not after the median time past {median}",
            )
    if now is not None and header.timestamp > now + MAX_FUTURE_SECONDS:
        _fail(
            BlockFailure.TIMESTAMP,
            f"timestamp {header.timestamp} is more than {MAX_FUTURE_SECONDS} s in the future",
        )


def _check_difficulty(block: Block, params: NetworkParams, parent_state: State) -> Difficulty:
    parent = parent_state.difficulty or Difficulty(
        wins_required=params.wins_required, seal_bits=params.seal_bits
    )
    expected = next_difficulty(
        params,
        parent,
        height=block.header.height,
        timestamps=parent_state.timestamps,
        last_k_change_height=parent_state.last_k_change_height,
        proof_counts=parent_state.proof_counts,
    )
    header = block.header
    if (header.wins_required, header.seal_bits) != (
        expected.wins_required,
        expected.seal_bits,
    ):
        _fail(
            BlockFailure.DIFFICULTY,
            f"header declares k={header.wins_required} seal_bits={header.seal_bits}, "
            f"the schedule says k={expected.wins_required} seal_bits={expected.seal_bits}",
        )
    return expected


def _proof_context(
    work: State,
    params: NetworkParams,
    record_epoch: int,
    book: OpeningBook | None = None,
) -> ProofContext:
    record = work.epochs.get(record_epoch)
    if record is None or record.beacon is None:
        _fail(BlockFailure.PROOFS, f"no beacon recorded for epoch {record_epoch}")
    if book is None:
        try:
            book = book_for(params)
        except OpeningBookError:
            book = None
    return ProofContext(
        params=params,
        beacon=record.beacon,
        # The variant travels with the seat: a Chess960 proof is checked against
        # the same-variant half of the roster (PROTOCOL.md section 12.1), so
        # dropping it here would fail every C960 seat as "registered for
        # 'standard'".
        roster={
            address: RosterEntry(
                address=address,
                max_games=member.max_games,
                variant=member.variant,
            )
            for address, member in record.roster.items()
        },
        public_keys=work.public_keys(),
        # Seat and result signatures are checked against every key the chain
        # trusts, but the clock evidence is a witness statement: it must come
        # from the seats that could witness this epoch, which is the roster plus
        # the registrations that predate it (audit H-06).
        witnesses=work.active_witnesses(record_epoch),
        book=book,
        quotas=record.quotas,
        availability=record.availability,
        seen_game_hashes=work.known_game_hashes(),
        seen_proof_ids=work.known_proof_ids(),
        variants=work.variant_params(),
        # The proof carries the epoch's beacon, which on a drand network holds
        # the quicknet round and signature the opening block attested to.
        # Re-deriving the beacon from its reveals therefore needs the pinned
        # verifier; without it every proof on mainnet or testnet is refused
        # ("drand signature cannot be verified without a pinned verifier"),
        # settling no game at all. It is passed unconditionally because a
        # beacon without a drand mix never calls it, and a mixed beacon is one
        # the chain has already checked with the same key: a forged signature
        # fails here instead of being waved through. The round itself needs no
        # ``expected_drand_round``: ``_check_drand`` derived and checked it
        # against the parent's median time past when the boundary block was
        # accepted, and this record is that accepted state.
        #
        # The memoised verifier, not the bare singleton: every proof of an epoch
        # re-checks *that epoch's* beacon, the same round and signature the
        # header path already verified through this cache, and the live testnet
        # chain paid a pairing per block for it -- 250-500 ms a block on a fast
        # laptop, seconds on the node's two vCPUs, all inside ``write_lock``.
        drand_verifier=_quicknet_signature,
    )


def check_proof(  # noqa: C901  complexity 25
    work: State,
    params: NetworkParams,
    header: BlockHeader,
    proof: WinProof,
    *,
    opponents: Set[str],
    game_hashes: Set[str],
    proof_ids: Set[str],
    book: OpeningBook | None = None,
    context: ProofContext | None = None,
) -> None:
    """Run every proof rule that needs the chain, not just the proof.

    ``context`` is the block-level :class:`ProofContext` when the caller has one:
    :func:`apply_block_body` builds it once per epoch per block, because the
    ledger-wide indexes inside it (``public_keys``, the known game and proof id
    sets, the variant registry) cannot change while one block is being validated
    and rebuilding them per proof is O(k x ledger) work for nothing. The live
    ``opponents``/``game_hashes``/``proof_ids`` sets are layered on top, so a
    proof is still checked against everything already applied *in this block*.
    """
    if proof.network != params.network_id:
        _fail(BlockFailure.PROOFS, f"proof is for {proof.network!r}")
    if proof.variant not in work.variant_names():
        _fail(BlockFailure.PROOFS, f"proof is for unknown variant {proof.variant!r}")
    if proof.certificate.variant != proof.variant:
        _fail(BlockFailure.PROOFS, "certificate and proof name different variants")
    if proof.opening.variant != proof.variant:
        _fail(BlockFailure.PROOFS, "opening and proof name different variants")
    if proof.variant == STANDARD_VARIANT and proof.winner != header.miner:
        _fail(
            BlockFailure.PROOFS,
            f"weighed standard proof winner {proof.winner} is not the block miner {header.miner}",
        )
    if proof.epoch >= header.epoch:
        _fail(
            BlockFailure.PROOFS,
            f"proof references epoch {proof.epoch}, which has not ended before epoch "
            f"{header.epoch}",
        )
    record = work.epochs.get(proof.epoch)
    if record is None or not record.matchable:
        _fail(BlockFailure.PROOFS, f"epoch {proof.epoch} has no matchable roster")
    if proof.winner not in record.roster:
        _fail(
            BlockFailure.PROOFS,
            f"winner {proof.winner} was not on the epoch {proof.epoch} roster",
        )
    if record.roster[proof.winner].variant != proof.variant:
        _fail(
            BlockFailure.PROOFS,
            f"winner {proof.winner} registered for {record.roster[proof.winner].variant!r}",
        )
    if proof.loser not in record.roster or record.roster[proof.loser].variant != proof.variant:
        _fail(BlockFailure.PROOFS, "loser is not on the same variant roster")
    opponent = proof.loser
    if opponent in opponents:
        _fail(
            BlockFailure.PROOFS,
            f"opponent {opponent} appears twice in one block; proofs need distinct opponents",
        )
    if proof.game_hash in game_hashes:
        _fail(BlockFailure.DUPLICATE, f"game {proof.game_hash} is already on this chain")
    if proof.proof_id in proof_ids:
        _fail(BlockFailure.DUPLICATE, f"proof {proof.proof_id} is already on this chain")

    ended = epoch_end_height(proof.epoch, params)
    if header.height < ended:
        _fail(BlockFailure.PROOFS, f"epoch {proof.epoch} ends at height {ended}")
    if header.height > ended + params.claim_window:
        _fail(
            BlockFailure.PROOFS,
            f"win from height {ended} is older than the {params.claim_window}-block claim window",
        )
    variant_params = work.variant(proof.variant)
    if proof.low_ply != (proof.plies < variant_params.min_plies):
        _fail(
            BlockFailure.PROOFS,
            f"low_ply is {proof.low_ply} for a {proof.plies}-ply game "
            f"(variant {proof.variant!r} min_plies {variant_params.min_plies})",
        )
    if proof.termination != "checkmate" and proof.move_evidence:
        _fail(BlockFailure.PROOFS, "move_evidence is only valid for a checkmate finish")
    if proof.termination == "time_forfeit" and proof.clock_evidence is None:
        _fail(BlockFailure.PROOFS, "a time forfeit needs clock_evidence")
    if proof.termination == "time_forfeit" and proof.timeout_claim_id is not None:
        claim = work.timeout_claims.get(proof.timeout_claim_id)
        if claim is None:
            _fail(BlockFailure.PROOFS, f"unknown timeout claim {proof.timeout_claim_id}")
        if claim.certificate != proof.certificate:
            _fail(BlockFailure.PROOFS, "the timeout claim carries a different certificate")
        if claim.claimant != proof.winner:
            _fail(BlockFailure.PROOFS, "the timeout claim was opened by the other seat")
        if claim.disputed_without_answer:
            _fail(BlockFailure.PROOFS, "the timeout claim was disputed")

    try:
        verify_win_proof(
            proof,
            replace(
                _proof_context(work, params, proof.epoch, book) if context is None else context,
                seen_game_hashes=game_hashes,
                seen_proof_ids=proof_ids,
            ),
        )
    except ProofVerificationError as exc:
        _fail(BlockFailure.PROOFS, f"proof {proof.proof_id} failed verification: {exc}")


def _apply_proof(
    work: State,
    params: NetworkParams,
    header: BlockHeader,
    proof: WinProof,
) -> None:
    """Register an already-checked proof and update the miner statistics."""
    from sccp.chain import timeout

    seats = tuple(sorted((proof.certificate.white, proof.certificate.black)))
    work.proofs[proof.game_hash] = ProofRecord(
        proof_id=proof.proof_id,
        game_hash=proof.game_hash,
        height=header.height,
        winner=proof.winner,
        miner=header.miner,
        variant=proof.variant,
    )
    work.proof_ids[proof.proof_id] = proof.game_hash
    work.matches[proof.match_id] = MatchRecord(
        epoch=proof.epoch,
        round=proof.round,
        seats=(seats[0], seats[1]),
    )
    for address, delta in ((proof.winner, 1), (proof.loser, 0)):
        stats = work.stats(address)
        stats.games += 1
        stats.wins += delta
    if proof.variant != STANDARD_VARIANT:
        # A custom token's win is a win on the board and nothing more: no proof
        # quota, no chain work, no finality weight (see weighed_proofs). It is
        # still counted in ``wins`` so the ledger keeps one number per miner.
        work.stats(proof.winner).token_wins += 1
    if proof.termination == "time_forfeit" and proof.timeout_claim_id is not None:
        try:
            timeout.finalise_claim(work, proof.timeout_claim_id, header.height)
            # No stall slash (docs/design/NO_BOND.md §6): the staller loses the
            # game and earns nothing, which is punishment enough, and settlement
            # never depended on touching the loser's purse. The witnesses are
            # paid from this block's subsidy slice in ``connect_block``.
        except TimeoutClaimError as exc:
            _fail(BlockFailure.PROOFS, f"timeout claim cannot finalise: {exc}")


def _check_proof_count(params: NetworkParams, block: Block) -> None:
    """Enforce the scheduled proof count, and the heartbeat exemption for zero.

    A proofless block must carry exactly one transaction. Blocks are the chain's
    clock, so letting one block absorb the whole pool would spend an epoch's
    ledger work without producing the blocks that work was meant to buy; a
    miner could then leave the chain unable to reach the next boundary until
    another transaction arrived (PROTOCOL.md 12.2). This is a consensus rule,
    and the builder's limit is only a mirror of it.

    The quota is filled by *weighed* proofs only: standard-chess wins by the
    miner that seals the block (:func:`weighed_proofs`). A custom token's proofs
    ride along as *extras* -- any winner's, at most as many as the block owes
    weighed proofs, and none at all while the quota is zero -- so a token is
    still mined, but a mate-in-one token cannot be what fills the block: without
    the split one cheap registration would buy blocks, and with them chain work,
    difficulty and finality votes for ZQWX. A standard proof won by someone else
    is rejected outright (:func:`check_proof`), so an extra is always a custom
    token's.
    """
    header = block.header
    required = required_proofs(params, header.height, header.wins_required)
    count = len(block.proofs)
    weighed = weighed_proofs(block.proofs, header.miner)
    if weighed == required and count - weighed <= required:
        return
    if count == 0 and proofless_allowed(params, header.height):
        if not block.transactions:
            _fail(
                BlockFailure.PROOFS,
                f"a proofless block at height {header.height} must carry a transaction "
                f"(height {header.height} requires {required} proofs)",
            )
        if len(block.transactions) != 1:
            _fail(
                BlockFailure.PROOFS,
                f"a proofless block at height {header.height} must carry exactly one "
                f"transaction, not {len(block.transactions)}",
            )
        return
    _fail(
        BlockFailure.PROOFS,
        f"block carries {count} proofs, {weighed} weighed, "
        f"height {header.height} requires {required}",
    )


def _coinbase_variant_rewards(block: Block) -> dict[str, int]:
    """Read the coinbase's ``variant_rewards`` map without resolving assets.

    Asset resolution is deferred until after the block's transactions have been
    applied: a token registered in this block may be the very variant a proof
    settles, so the parent state need not know its asset id yet.
    """
    coinbase = block.coinbase
    assert coinbase is not None  # callers run after the coinbase shape checks
    raw_rewards = coinbase.payload.get("variant_rewards", {})
    if not isinstance(raw_rewards, Mapping):
        _fail(BlockFailure.COINBASE, "coinbase variant_rewards must be an object")
    rewards: dict[str, int] = {}
    for asset, amount in raw_rewards.items():
        if not isinstance(asset, str) or not asset:
            _fail(BlockFailure.COINBASE, "coinbase variant_rewards keys must be asset ids")
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            _fail(BlockFailure.COINBASE, "coinbase variant rewards must be positive integers")
        rewards[asset] = amount
    return rewards


def _check_variant_rewards(work: State, params: NetworkParams, block: Block) -> None:
    """Check coinbase token rewards against the state the body just produced.

    This runs after :func:`apply_block_body` because a registration in the same
    block changes which variants exist and where their supply caps start. The
    block builder applies transactions before it computes rewards, so validating
    against the pre-body registry would reject an otherwise valid block.
    """
    header = block.header
    actual: dict[str, int] = {}
    for asset, amount in _coinbase_variant_rewards(block).items():
        try:
            variant = work.variant_for_asset(asset)
        except ConfigError as exc:
            _fail(BlockFailure.COINBASE, str(exc))
        if variant.native:
            _fail(BlockFailure.COINBASE, "native ZQWX cannot appear in variant_rewards")
        actual[asset] = amount
    try:
        expected = minted_variant_rewards(
            params,
            header.height,
            proofs=block.proofs,
            minted_assets=work.minted_assets,
            variants=work.variant_params(),
        )
    except ConfigError as exc:
        _fail(BlockFailure.PROOFS, f"a proof names an unknown variant: {exc}")
    if actual != expected:
        _fail(
            BlockFailure.COINBASE,
            f"coinbase variant rewards are {actual}, expected {expected}",
        )


def _check_body(work: State, params: NetworkParams, block: Block) -> None:
    header = block.header
    if block.coinbase is None:
        _fail(BlockFailure.COINBASE, "every non-genesis block carries exactly one coinbase")
    if block.coinbase.signature is not None:
        _fail(BlockFailure.COINBASE, "a coinbase is authorised by the seal, not a signature")
    if block.coinbase.type.value != "transfer":
        _fail(BlockFailure.COINBASE, "the coinbase must be a transfer to the miner")
    if block.coinbase.sender != header.miner:
        _fail(BlockFailure.COINBASE, "the coinbase must pay the block miner")
    if block.coinbase.nonce != 0 or block.coinbase.fee != 0:
        _fail(BlockFailure.COINBASE, "the coinbase has no nonce and no fee")
    if block.coinbase.network != params.network_id:
        _fail(BlockFailure.COINBASE, "the coinbase must name the chain's network")
    if block.coinbase.payload.get("to") != header.miner:
        _fail(BlockFailure.COINBASE, "the coinbase must pay the block miner")
    _coinbase_variant_rewards(block)
    _check_proof_count(params, block)
    weighed = weighed_proofs(block.proofs, header.miner)
    if header.proofs_settled != weighed:
        _fail(
            BlockFailure.PROOFS,
            f"header declares {header.proofs_settled} settled proofs, "
            f"the body carries {weighed} weighed",
        )
    try:
        size = block_size(block)
    except SerializationError as exc:
        # A payload holding a float, an out-of-range integer or a surrogate has no
        # canonical bytes, so the block has no merkle root either. Report that as a
        # schema rejection instead of letting the encoder's error escape untyped.
        _fail(BlockFailure.SCHEMA, f"the block body is not canonical JSON: {exc}")
    if size > params.max_block_bytes:
        _fail(BlockFailure.SIZE, f"block is {size} bytes, cap is {params.max_block_bytes}")

    # One encoding pass for both answers below. ``merkle_root_of`` and the
    # duplicate scan want the same txids, and a txid is a canonical encode plus a
    # hash, so asking twice encodes every transaction twice on the ingest path
    # (audit P-02). ``body_root`` is the same construction ``merkle_root_of`` uses.
    ids = [txid(tx) for tx in ((block.coinbase,) if block.coinbase is not None else ())]
    ids.extend(txid(tx) for tx in block.transactions)
    if header.merkle_root != body_root([*ids, *(proof.proof_id for proof in block.proofs)]):
        _fail(BlockFailure.MERKLE, "merkle_root does not match the block body")
    if len(set(ids)) != len(ids):
        _fail(BlockFailure.DUPLICATE, "the block repeats a transaction id")
    for tx in block.transactions:
        if tx.nonce == 0 and tx.sender == header.miner and tx.type.value == "transfer":
            _fail(BlockFailure.DUPLICATE, "a body transaction imitates the coinbase")
        if tx_size(tx) > params.max_tx_bytes:
            _fail(BlockFailure.TRANSACTIONS, "a body transaction exceeds max_tx_bytes")
        if tx.sender == "" or not tx.signature:
            _fail(BlockFailure.TRANSACTIONS, "every body transaction must be signed")
    if len(block.proofs) != len({proof.proof_id for proof in block.proofs}):
        _fail(BlockFailure.DUPLICATE, "the block repeats a proof id")
    if len(block.proofs) != len({proof.game_hash for proof in block.proofs}):
        _fail(BlockFailure.DUPLICATE, "the block repeats a game hash")

    ordered = [proof.proof_id for proof in block.proofs]
    if ordered != sorted(ordered):
        _fail(BlockFailure.PROOFS, "proofs must be ordered by proof_id")


def apply_block_body(
    work: State,
    params: NetworkParams,
    header: BlockHeader,
    transactions: tuple[Transaction, ...] = (),
    proofs: tuple[WinProof, ...] = (),
    *,
    book: OpeningBook | None = None,
) -> int:
    """Apply maturity, transactions and proofs to ``work``; return total fees.

    ``work`` must already carry the block's height, timestamp and tip so that
    window rules, maturity and median-time-past behave as they will in
    :func:`connect_block`. This is the shared path for validation and for the
    block builder, so a builder can compute ``state_root`` before it has a header
    to put it in.
    """
    work.release_matured(header.height)
    # Commit-reveal orders whose salt can no longer be revealed leave the state
    # before the block's transactions run, so a record expiring at ``h`` is still
    # revealable at ``h`` and every node prunes the same keys from the same
    # height (PROTOCOL.md section 10.8).
    work.expire_swap_commits(header.height)
    # A claimed or refunded hash lock is deleted once it is buried under
    # HTLC_CLOSE_RETENTION_BLOCKS blocks (audit L-04). Like the sweep above it
    # runs before the transactions and depends only on the record and the block
    # height, so the delete height is deterministic and every node derives the
    # same root; the delete itself is part of the root this block commits.
    work.reclaim_closed_htlcs(header.height, retention=HTLC_CLOSE_RETENTION_BLOCKS)
    # The rewrite's per-claim and per-epoch records were write-only: a timeout
    # claim nothing can name again, the raw availability/reveal entries that one
    # block already turned into an epoch record, and -- once attestations were
    # bounded by ``attestation_window_epochs`` -- the epoch records themselves.
    # All three sweeps read only the state and the block's height, so every node
    # drops the same keys at the same height, and none of the maps is a leaf of
    # ``state_root`` -- they change what a node remembers, not the root this block
    # commits.
    from sccp.chain import timeout

    timeout.release_dispute_bonds(work, header.height)
    prune_settled_timeout_claims(
        work,
        header.height,
        retention=TIMEOUT_CLAIM_RETENTION_WINDOWS * params.claim_window,
    )
    prune_epoch_commitments(work, header.height, retention_epochs=EPOCH_COMMITMENT_RETENTION_EPOCHS)
    prune_epochs(work, header.height, retention_epochs=params.attestation_window_epochs)
    # A chain that ran before the fee-coverage rule can carry an account whose
    # balance went negative, which no snapshot can represent. The upgrade height
    # is where every node forgets those debts instead of refusing to replay, and
    # doing it before the block's transactions means the block's own state root
    # already covers the repair (audit C-01, decision D3).
    if params.balance_invariant_active(header.height):
        work.repair_negative_balances()
    fees = 0
    # The clearing auction is fixed before any transaction is applied, from the
    # state the block starts from: every swap for a pool in this block is filled
    # at this one price, whatever order the block lists them in.
    swap_plan = plan_swaps(work, transactions, fee_bps=params.dex_fee_bps)
    for tx in transactions:
        try:
            validate_transaction(tx, params, work, height=header.height)
        except TxValidationError as exc:
            # The offending txid travels with the failure so a builder can drop
            # exactly the transaction this body cannot carry and re-select,
            # rather than rebuilding the same body until the pool is cleared by
            # hand (audit H-02).
            _fail(
                BlockFailure.TRANSACTIONS,
                f"transaction {txid(tx)} is invalid at height {header.height}: {exc}",
                txid=txid(tx),
            )
        apply_transaction(work, tx, height=header.height, swap_plan=swap_plan)
        fees += tx.fee

    opponents: set[str] = set()
    game_hashes = set(work.proofs)
    proof_ids = set(work.proof_ids)
    # One context per epoch per block, not one per proof: the ledger-wide indexes
    # it carries are the expensive part and cannot change while this block is
    # validated. A block whose proofs span two epochs builds two, which is what
    # the rules need; ten proofs in one epoch build one.
    contexts: dict[int, ProofContext] = {}
    for proof in proofs:
        context = contexts.get(proof.epoch)
        if context is None:
            context = _proof_context(work, params, proof.epoch, book)
            contexts[proof.epoch] = context
        check_proof(
            work,
            params,
            header,
            proof,
            opponents=opponents,
            game_hashes=game_hashes,
            proof_ids=proof_ids,
            book=book,
            context=context,
        )
        _apply_proof(work, params, header, proof)
        opponents.add(proof.loser)
        game_hashes.add(proof.game_hash)
        proof_ids.add(proof.proof_id)
    return fees


@dataclass(frozen=True, slots=True)
class BlockRewards:
    """What a block's rewards pay, computed once (audit C-01).

    The same struct is the validator's expectation and the producer's
    instruction: :func:`settle_block_rewards` builds it, :func:`apply_block_rewards`
    credits it, ``connect_block`` compares :attr:`coinbase_value` against the
    coinbase the block carries, and the builder passes that value *and*
    :attr:`variant_rewards` to :func:`~sccp.chain.tx.make_coinbase`. There is one
    arithmetic, so there is one answer.
    """

    subsidy: int
    """The native subsidy this block mints, before the witness slice."""
    witness_payouts: dict[str, int]
    """The time-forfeit slice, split across the witnesses that earned it."""
    witness_slice: int
    """``sum(witness_payouts.values())``: subtracted from the coinbase."""
    reserve_share: int
    """The fee slice credited to the onboarding reserve."""
    burn_share: int
    """The fee slice credited to nobody and recorded in ``burned``."""
    fees: int
    """The fees the block's transactions paid."""
    coinbase_value: int
    """What the coinbase transaction must pay (see :func:`settle_block_rewards`)."""
    variant_rewards: dict[str, int]
    """Token rewards keyed by asset id: what the coinbase commits to minting."""
    token_payouts: dict[str, dict[str, int]]
    """``asset -> address -> amount`` credited to immature token balances.

    The sealer's settlement share and the shares of the proofs that earned that
    variant's mint (:func:`token_reward_payouts`). It sums, with
    :attr:`token_witness_payouts`, to :attr:`variant_rewards` exactly.
    """
    token_witness_payouts: dict[str, dict[str, int]]
    """``asset -> witness -> amount`` paid spendable, the token's time-forfeit slice."""


def open_block_view(
    work: State, params: NetworkParams, header: BlockHeader, *, tip_hash: str | None = None
) -> None:
    """Advance ``work`` from the parent's view to the child block's, in place.

    ``connect_block`` and :class:`~sccp.miner.block_builder.BlockBuilder` both
    apply a body to a scratch copy of the parent, and the fields they prime are
    consensus: a producer that primes a different set than the validator is a
    producer whose own node refuses its blocks. This is the one place that
    advances them (audits C-02, C-03).

    Call it *after* everything parent-scoped -- ``_check_header_shape``,
    ``_check_timestamp``, ``_check_difficulty``, the epoch helpers (which take an
    explicit ``height`` precisely because ``work.height`` is still the parent's)
    and ``_check_body`` -- and *before* :func:`apply_block_body`, which is the
    first code that must see the child's view. ``State.matchable()`` and the
    epoch helpers read ``state.height``, so advancing it early changes what the
    body is checked against.

    ``tip_hash`` is passed only when the caller has the finished header hash: a
    validator does, a builder's provisional header has no merkle root yet. It
    commits no leaf (``State.state_root`` covers accounts, pools, hash locks,
    swap commits, tokens and the finality record), so which of the two passes it
    cannot change a root.
    """
    window = recent_timestamp_window(params)
    work.height = header.height
    if tip_hash is not None:
        work.tip_hash = tip_hash
    work.timestamps = [*work.timestamps, header.timestamp][-window:]
    work.proof_counts = [*work.proof_counts, header.proofs_settled][-window:]


def settle_block_rewards(
    work: State,
    params: NetworkParams,
    header: BlockHeader,
    proofs: Sequence[WinProof],
    *,
    fees: int,
    minted: int,
) -> BlockRewards:
    """Compute every reward a block pays, without crediting any of it (audit C-01).

    ``work`` is the state *after* :func:`apply_block_body`, because a token
    registered by the block's own transactions is already part of the registry
    its variant rewards are minted against. ``minted`` is the supply before this
    block -- the parent's figure, as the subsidy schedule requires; the body path
    does not mint, but taking it as a parameter keeps that a decision rather than
    an assumption.

    The caller decides what to do with the result: the validator compares
    :attr:`BlockRewards.coinbase_value` against the coinbase the block carries and
    then calls :func:`apply_block_rewards`; the builder writes the same value into
    the coinbase it builds and credits the same struct.
    """
    height = header.height
    subsidy = minted_subsidy(params, height, proofs=proofs, minted=minted)
    payouts = witness_forfeit_payouts(work, params, proofs, subsidy)
    witness_slice = sum(payouts.values())
    # A slice of the fees funds the onboarding reserve instead of the miner, so a
    # zero-balance newcomer's first transactions can be paid from recycled fees
    # rather than a premine. Minting is unchanged: the slice only moves fees the
    # block already collected (docs/design/ONBOARDING.md).
    reserve_share = (
        fees * params.onboarding_rebate_bps // 10_000
        if params.onboarding_rebate_active(height)
        else 0
    )
    # A further slice of the fees may be burned: credited to no account, so it
    # leaves circulating supply and is recorded in ``burned`` for display. Like
    # the reserve slice it only moves fees the block already collected -- minting
    # is unchanged (docs/design/ONBOARDING.md).
    burn_share = fees * params.fee_burn_bps // 10_000 if params.fee_burn_active(height) else 0
    variants = work.variant_params()
    token_rewards = minted_variant_rewards(
        params,
        height,
        proofs=proofs,
        minted_assets=work.minted_assets,
        variants=variants,
    )
    token_payouts, token_witness_payouts = token_reward_payouts(
        work, params, header.miner, proofs, token_rewards, variants
    )
    return BlockRewards(
        subsidy=subsidy,
        witness_payouts=payouts,
        witness_slice=witness_slice,
        reserve_share=reserve_share,
        burn_share=burn_share,
        fees=fees,
        coinbase_value=subsidy - witness_slice + fees - reserve_share - burn_share,
        variant_rewards=token_rewards,
        token_payouts=token_payouts,
        token_witness_payouts=token_witness_payouts,
    )


def apply_block_rewards(
    work: State, params: NetworkParams, header: BlockHeader, rewards: BlockRewards
) -> None:
    """Credit :func:`settle_block_rewards`' struct to ``work``, in this order.

    The miner's coinbase matures over ``coinbase_maturity``; the witness slice is
    paid as spendable service income *and* counted as minted, so total issuance is
    the subsidy plus the fees either way; the reserve slice is a balance the
    reserve may spend; the burn slice is a counter and no balance. A custom
    token's mint splits the same two ways: the sealer's settlement share and each
    winning proof's share mature like the native coinbase, and the token's
    time-forfeit witness slice is spendable service income counted as minted.
    """
    work.credit_coinbase(header.miner, rewards.coinbase_value, header.height)
    for address, amount in rewards.witness_payouts.items():
        work.ensure(address).balance += amount
        work.minted += amount
    if rewards.reserve_share:
        work.ensure(onboarding_reserve_address(params)).balance += rewards.reserve_share
    if rewards.burn_share:
        work.burned += rewards.burn_share
    for asset, payouts in rewards.token_payouts.items():
        for address, amount in payouts.items():
            work.credit_asset_coinbase(address, asset, amount, header.height)
    for asset, payouts in rewards.token_witness_payouts.items():
        for address, amount in payouts.items():
            work.credit_asset(address, asset, amount)
            work.minted_assets[asset] = work.minted_assets.get(asset, 0) + amount


def connect_block(
    block: Block,
    *,
    params: NetworkParams,
    parent_state: State,
    parent_hash: str,
    now: int | None = None,
    book: OpeningBook | None = None,
    checkpoint: FinalityCheckpoint | None = None,
) -> ConnectedBlock:
    """Validate ``block`` against its parent and return the child state.

    ``now`` is the verifier's Unix time; it is only used for the two-hour future
    bound and may be ``None`` in deterministic tests and replays. ``checkpoint``
    is the ancestor a block's finality set names, resolved by the chain before
    validation; a block carrying attestations without it is invalid.
    """
    header = block.header
    _check_header_shape(block, params, parent_state, parent_hash)
    _check_timestamp(block, parent_state, now)
    expected_difficulty = _check_difficulty(block, params, parent_state)

    hash_hex = block_hash(header)
    if not seal_valid(hash_hex, header.seal_bits):
        _fail(
            BlockFailure.SEAL,
            f"hash {hash_hex} does not meet the {header.seal_bits}-bit seal target",
        )

    work = parent_state.copy()
    record: EpochRecord | None
    if header.height % params.epoch_length == 0:
        if header.epoch < first_matchable_epoch(params):
            # No beacon exists yet, so there is nothing for drand to attest to.
            _reject_drand(header)
            beacon = None
        else:
            # The attestation is checked before it is mixed in: a wrong round
            # or a signature from the wrong key is a different failure than a
            # beacon hash that does not match, and the reason should say which.
            _check_drand(params, header, parent_state)
            beacon = epoch_beacon(
                params,
                parent_state,
                header.epoch,
                parent_hash,
                drand_round=header.drand_round,
                drand_signature=header.drand_signature,
            )
        record = work.open_epoch(header.epoch, beacon=beacon, height=header.height)
    else:
        _reject_drand(header)
        record = work.epochs.get(header.epoch)
        if record is None:
            _fail(BlockFailure.EPOCH, f"epoch {header.epoch} was never opened")
    expected_beacon = record.beacon.hash if record.beacon is not None else ZERO_HASH
    if header.beacon_hash != expected_beacon:
        _fail(
            BlockFailure.BEACON,
            f"header beacon is {header.beacon_hash}, the epoch computes {expected_beacon}",
        )
    if header.roster_root != record.roster_root:
        _fail(
            BlockFailure.ROSTER_ROOT,
            f"header roster root is {header.roster_root}, the epoch computes {record.roster_root}",
        )

    _check_body(work, params, block)

    # Everything above this line is parent-scoped: the difficulty, timestamp and
    # epoch checks must see the parent's window, `_check_body` judges a body whose
    # effects are not applied, and the epoch helpers take an explicit `height`
    # because `work.height` is still the parent's. `open_block_view` is the one
    # place these four fields become the child's, and it must stay immediately
    # before `apply_block_body` -- the first code that has to see them as the
    # child's (audit C-03).
    open_block_view(work, params, header, tip_hash=hash_hex)
    fees = apply_block_body(work, params, header, block.transactions, block.proofs, book=book)
    _check_variant_rewards(work, params, block)

    rewards = settle_block_rewards(
        work, params, header, block.proofs, fees=fees, minted=parent_state.minted
    )
    coinbase = block.coinbase
    assert coinbase is not None  # _check_body rejected the alternative
    if coinbase.payload.get("amount") != rewards.coinbase_value:
        _fail(
            BlockFailure.COINBASE,
            f"coinbase pays {coinbase.payload.get('amount')}, expected "
            f"{rewards.coinbase_value} (subsidy {rewards.subsidy} - witness slice "
            f"{rewards.witness_slice} + fees {rewards.fees})",
        )
    apply_block_rewards(work, params, header, rewards)

    if header.finality is not None:
        if checkpoint is None:
            _fail(
                BlockFailure.FINALITY,
                "the header carries finality attestations for a checkpoint "
                "this branch does not have",
            )
        try:
            apply_finality_set(
                work,
                header.finality,
                checkpoint,
                block_height=header.height,
            )
        except FinalityError as exc:
            _fail(BlockFailure.FINALITY, f"finality attestations are invalid: {exc}")

    root = work.state_root()
    if header.state_root != root:
        _fail(
            BlockFailure.STATE_ROOT,
            f"header state root is {header.state_root}, the block applies to {root}",
        )

    parent_difficulty = parent_state.difficulty
    if parent_difficulty is not None and header.wins_required != parent_difficulty.wins_required:
        work.last_k_change_height = header.height
    work.difficulty = Difficulty(wins_required=header.wins_required, seal_bits=header.seal_bits)
    assert work.difficulty == expected_difficulty
    # The chess term of chain work is credited for the block's *weighed* proofs
    # only: a custom token's proofs ride along as extras and earn nothing, so a
    # rigged token cannot inflate a branch's fork-choice weight.
    return ConnectedBlock(
        block=block,
        block_hash=hash_hex,
        work=earned_block_work(
            header.seal_bits,
            header.wins_required,
            weighed_proofs(block.proofs, header.miner),
        ),
        state=work,
    )


__all__ = [
    "HEADER_VERSION",
    "MAX_FUTURE_SECONDS",
    "BlockFailure",
    "BlockRewards",
    "ConnectedBlock",
    "apply_block_body",
    "apply_block_rewards",
    "block_hash",
    "block_size",
    "block_subsidy",
    "body_merkle_path",
    "body_root",
    "bootstrap_end_height",
    "check_proof",
    "checkpoint_hash",
    "connect_block",
    "drand_signature_valid",
    "epoch_beacon",
    "expected_drand_round",
    "header_payload",
    "merkle_root_of",
    "minted_subsidy",
    "open_block_view",
    "proofless_allowed",
    "required_proofs",
    "settle_block_rewards",
    "token_reward_payouts",
    "verify_body_merkle_path",
    "weighed_proofs",
    "witness_forfeit_payouts",
]
