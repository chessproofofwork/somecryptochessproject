"""Assemble a claim into a block (PROTOCOL.md sections 9 and 12).

The builder never invents consensus: it computes the scheduled difficulty, asks
the mempool for ``k`` proofs won by this miner, applies the body to a copy of the
tip state to learn the resulting ``state_root``, and only then writes the header
and seals it.

A miner with fewer than ``k`` eligible proofs builds a proofless heartbeat block
instead (one that carries at least one transaction and mints no subsidy), or
``None`` when there is nothing to carry either: the protocol stalls rather than
lowering ``k``.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sccp.chain.block import (
    HEADER_VERSION,
    apply_block_body,
    apply_block_rewards,
    block_hash,
    block_size,
    epoch_beacon,
    expected_drand_round,
    merkle_root_of,
    open_block_view,
    proofless_allowed,
    required_proofs,
    settle_block_rewards,
    weighed_proofs,
)
from sccp.chain.chain import Chain, Reorg
from sccp.chain.difficulty import (
    Difficulty,
    next_difficulty,
    seal_valid,
)
from sccp.chain.finality import apply_finality_set
from sccp.chain.mempool import Mempool
from sccp.chain.state import (
    ZERO_HASH,
    EpochRecord,
    State,
    first_matchable_epoch,
)
from sccp.chain.tx import make_coinbase
from sccp.config import NetworkParams
from sccp.crypto.address import encode_address
from sccp.crypto.pq import HybridKeypair
from sccp.errors import BlockValidationError, ChainError
from sccp.protocol.models import Block, BlockHeader, FinalitySet, Transaction, WinProof

MAX_SEAL_ATTEMPTS: int = 1 << 24
"""Upper bound on seal nonces before giving up; ``seal_bits = 0`` needs one."""

_BODY_SIZE_MARGIN: int = 1024
"""Bytes kept back for the real roots, seal nonce and reward fields of a block.

The selection budget sizes a skeleton with a placeholder coinbase, so the final
block can differ by a few digits in the coinbase amount and token rewards, the
header roots and the seal nonce. The builder still checks the finished block
against ``max_block_bytes`` and retries with a smaller budget if that estimate
was somehow exceeded.
"""

_BODY_SIZE_ATTEMPTS: int = 8
"""How many times a builder may shrink the selection budget to fit the cap."""


def ordered_proofs(*groups: Sequence[WinProof]) -> tuple[WinProof, ...]:
    """One block body's proofs, in the order every validator requires.

    ``sccp.chain.block._check_body`` refuses a body whose proofs are not sorted
    by ``proof_id``, and the builder takes them in groups that know nothing
    about each other: the weighed quota first, then the custom-token extras.
    Each group is ordered only within itself, so their concatenation is not:
    on 2026-12-27 every body the node's miner built for the testnet carried a
    standard win beside a Chess960 extra whose proof id sorted first, the
    validator refused the whole body, and the chain moved by heartbeats alone
    until a token seat's proofless block won the race. Every body is assembled
    through this one function so that cannot come back.
    """
    return tuple(
        sorted(
            (proof for group in groups for proof in group),
            key=lambda proof: proof.proof_id,
        )
    )


@dataclass(frozen=True, slots=True)
class DrandAttestation:
    """A drand round the caller has already fetched for an epoch boundary.

    The builder does no network I/O and no consensus work: it mixes the round
    into ``B_e`` exactly as :func:`sccp.chain.block.epoch_beacon` will, and is
    the block that will be rejected if the round or signature is wrong.
    """

    round: int
    signature: str


@dataclass(slots=True)
class BlockBuilder:
    """Builds the next block for one miner from a chain and a mempool.

    A miner normally supplies its ``keypair``. A node that settles proofs for
    miners it does not hold keys for can instead pass ``miner_address``; block
    headers and coinbases carry an address, not a signature, so this is the same
    consensus object either way.
    """

    params: NetworkParams
    chain: Chain
    mempool: Mempool
    keypair: HybridKeypair | None = None
    miner_address: str | None = None
    finality: FinalitySet | None = None
    """Checkpoint attestations to include and apply, collected by the node."""

    @property
    def miner(self) -> str:
        """The address the coinbase pays and every proof must belong to."""
        if self.miner_address is not None:
            return self.miner_address
        if self.keypair is None:  # pragma: no cover - guarded by __post_init__
            raise ChainError("a block builder needs a keypair or a miner address")
        return encode_address(self.keypair.public_key_bytes, self.params)

    def __post_init__(self) -> None:
        if self.keypair is None and self.miner_address is None:
            raise ChainError("a block builder needs a keypair or a miner address")

    def next_difficulty(self, height: int) -> Difficulty:
        """The difficulty the block at ``height`` must declare."""
        state = self.chain.state
        parent = state.difficulty
        if parent is None:  # pragma: no cover - state always sets it
            parent = Difficulty(
                wins_required=self.params.wins_required, seal_bits=self.params.seal_bits
            )
        return next_difficulty(
            self.params,
            parent,
            height=height,
            timestamps=state.timestamps,
            last_k_change_height=state.last_k_change_height,
            proof_counts=state.proof_counts,
        )

    def _epoch_view(
        self,
        epoch: int,
        height: int,
        prev_hash: str,
        drand: DrandAttestation | None = None,
    ) -> tuple[str, str]:
        """The beacon hash and roster root a block at ``height`` must declare."""
        params = self.params
        probe = self.chain.state.copy()
        record: EpochRecord | None
        if height % params.epoch_length == 0:
            if epoch < first_matchable_epoch(params):
                if drand is not None:
                    raise ChainError(
                        f"epoch {epoch} has no beacon, so an attestation cannot be mixed in"
                    )
                beacon = None
            else:
                expected = expected_drand_round(params, probe)
                if params.drand_required:
                    if drand is None:
                        raise ChainError(
                            f"epoch {epoch} opens on a drand network: "
                            f"round {expected} must be fetched before the boundary block"
                        )
                    if drand.round != expected:
                        raise ChainError(
                            f"attestation is for drand round {drand.round}, "
                            f"this history derives round {expected}"
                        )
                elif drand is not None:
                    raise ChainError(f"{params.network_id} does not use drand")
                beacon = epoch_beacon(
                    params,
                    probe,
                    epoch,
                    prev_hash,
                    drand_round=drand.round if drand is not None else None,
                    drand_signature=drand.signature if drand is not None else None,
                )
            record = probe.open_epoch(epoch, beacon=beacon, height=height)
        else:
            if drand is not None:
                raise ChainError("a drand attestation belongs to the block that opens an epoch")
            record = probe.epochs.get(epoch)
            if record is None:
                raise ChainError(f"epoch {epoch} was never opened")
        beacon_hash = record.beacon.hash if record.beacon is not None else ZERO_HASH
        return beacon_hash, record.roster_root

    def _seal(self, header: BlockHeader) -> BlockHeader:
        """Increment ``seal_nonce`` until the header meets its seal target."""
        for nonce in range(MAX_SEAL_ATTEMPTS):
            candidate = header.model_copy(update={"seal_nonce": nonce})
            if seal_valid(block_hash(candidate), header.seal_bits):
                return candidate
        raise ChainError(f"no seal nonce under {MAX_SEAL_ATTEMPTS} meets {header.seal_bits} bits")

    def _transaction_budget(self, *, height: int) -> int:
        """How many pending transactions a proof-carrying block should also take.

        A block is also the chain's clock: an epoch of ``epoch_length`` blocks
        only ends once that many blocks have been built, and one ledger
        transaction or one proof buys at most one block. Packing a whole pool
        into a block therefore spends an epoch's work without buying the
        epoch's blocks, and an epoch that cannot reach its last block cannot
        open the next one -- so the proofs that only become settleable at that
        boundary (see :func:`sccp.chain.mempool._settleable`) stay stranded
        until another transaction arrives.

        A block that already carries its proofs is one of the epoch's blocks
        without touching the pool, so it only carries the transactions the
        epoch can spare above one per remaining block. The epoch's *last* block
        protects nothing and flushes what is left. Depth is not throttled: a
        pool deeper than the epoch is long is carried in full, bounded only by
        the block size cap.
        """
        params = self.params
        pending = self.mempool.pending_transaction_count
        blocks_left = (height // params.epoch_length + 1) * params.epoch_length - height
        if blocks_left == 1:
            return pending
        return max(0, pending - blocks_left)

    def build(
        self,
        *,
        timestamp: int,
        now: int | None = None,
        drand: DrandAttestation | None = None,
    ) -> Block | None:
        """Build the next block, or ``None`` when this miner cannot claim one.

        A miner without an eligible proof builds a heartbeat block instead: one
        pending transaction, no proofs and no subsidy. With no pending
        transaction either there is nothing to build, and ``None`` is returned.

        ``now`` is accepted for symmetry with
        :meth:`sccp.chain.chain.Chain.add_block` and is not used to choose the
        timestamp; the caller owns that. ``drand`` is the attestation the block
        carries when it opens an epoch on a drand network; on such a network a
        boundary block cannot be built without it.
        """
        del now
        params = self.params
        height = self.chain.height + 1
        miner = self.miner
        difficulty = self.next_difficulty(height)

        needed = required_proofs(params, height, difficulty.wins_required)
        # The quota is weighed proofs only: standard-chess wins by this miner.
        # A custom token's proofs ride along beside it as extras -- anyone's, at
        # most as many as the block owes and never while the quota is zero
        # (see sccp.chain.block.weighed_proofs).
        quota = tuple(self.mempool.select_proofs(miner, needed, height=height))
        heartbeat = len(quota) < needed
        if heartbeat:
            # No eligible proof for this miner. A heartbeat block carries one
            # pending transaction and mints no subsidy (PROTOCOL.md 12.2); it is
            # the chain's clock and only exists to move the ledger.
            if not proofless_allowed(params, height):
                return None
            limit: int | None = 1
        else:
            # A proof-carrying block still only carries the transactions the
            # epoch can spare (see :meth:`_transaction_budget`). Bootstrapping is
            # the exception: no proof is required yet and the deploy scripts seed
            # those blocks offline, one scripted height at a time.
            budget = None if needed == 0 else self._transaction_budget(height=height)
            limit = 0 if budget == 0 else budget

        epoch = height // params.epoch_length
        prev_hash = self.chain.tip_hash
        beacon_hash, roster_root = self._epoch_view(epoch, height, prev_hash, drand)
        provisional = BlockHeader(
            version=HEADER_VERSION,
            network=params.network_id,
            height=height,
            prev_hash=prev_hash,
            merkle_root=ZERO_HASH,
            state_root=ZERO_HASH,
            roster_root=roster_root,
            timestamp=timestamp,
            epoch=epoch,
            beacon_hash=beacon_hash,
            drand_round=drand.round if drand is not None else None,
            drand_signature=drand.signature if drand is not None else None,
            finality=self.finality,
            wins_required=difficulty.wins_required,
            seal_bits=difficulty.seal_bits,
            seal_nonce=0,
            # The weighed count, not the whole proof list: the validator checks
            # this against ``weighed_proofs`` and the proof-count retarget reads
            # the header, so extra token proofs earn nothing. Extras never change
            # it, which is why it is settled from the quota alone.
            proofs_settled=weighed_proofs(quota, miner),
            miner=miner,
        )
        if heartbeat or needed == 0:
            proofs: tuple[WinProof, ...] = ()
        else:
            # A custom token's proofs are unweighed extras, and a stranger's
            # transcript is up to ``max_pgn_bytes`` (16 KiB) with its signatures on
            # top: they are selected against the room the quota leaves in the
            # block, not against the count alone, so a large proof cannot push the
            # block past ``max_block_bytes``. Extras are chosen before the
            # transactions, so a block with a full quota of extras carries
            # fewer fee-paying transactions -- the sealer's settlement share
            # (``token_settlement_share_bps``) is what it is paid in return.
            room = self._selection_budget(provisional, quota)
            extras = tuple(
                self.mempool.select_extras(
                    len(quota),
                    height=height,
                    max_bytes=room,
                    # A block's proofs need distinct opponents, and an extra is a
                    # stranger's win: the same seat can be the loser of a weighed
                    # proof and of an extra, so the quota's losers are off limits.
                    opponents=frozenset(proof.loser for proof in quota),
                )
            )
            # One body, one proof order: the validator requires the list to be
            # sorted by proof_id, and the quota and the extras are two separate
            # selections (see :func:`ordered_proofs`).
            proofs = ordered_proofs(quota, extras)
        transaction_budget = self._selection_budget(provisional, proofs)

        def select() -> tuple[Transaction, ...]:
            """The body the pool offers right now, under this block's budget."""
            if limit == 0 or transaction_budget <= 0:
                return ()
            if limit is None:
                return tuple(
                    self.mempool.select_transactions(height=height, max_bytes=transaction_budget)
                )
            return tuple(
                self.mempool.select_transactions(
                    height=height, max_bytes=transaction_budget, limit=limit
                )
            )

        for _ in range(_BODY_SIZE_ATTEMPTS):
            body = self._priced_body(provisional, select, proofs, heartbeat=heartbeat)
            if body is None:
                return None
            transactions, work, fees = body
            # One call, shared with the validator: the coinbase value and the
            # variant rewards are the same arithmetic ``connect_block`` checks the
            # coinbase against, and ``apply_block_rewards`` makes the same credits
            # in the same order (audit C-01).
            rewards = settle_block_rewards(
                work, params, provisional, proofs, fees=fees, minted=self.chain.state.minted
            )
            coinbase = make_coinbase(
                miner,
                rewards.coinbase_value,
                params.network_id,
                variant_rewards=rewards.variant_rewards,
            )
            apply_block_rewards(work, params, provisional, rewards)

            if self.finality is not None:
                checkpoint = self.chain.finality_checkpoint_at(
                    self.finality.height, self.finality.block_hash
                )
                if checkpoint is None:
                    raise ChainError(
                        "the finality set names a checkpoint that is not on this chain"
                    )
                apply_finality_set(
                    work,
                    self.finality,
                    checkpoint,
                    block_height=height,
                )

            draft = Block(
                header=provisional,
                coinbase=coinbase,
                transactions=transactions,
                proofs=proofs,
            )
            header = provisional.model_copy(
                update={"merkle_root": merkle_root_of(draft), "state_root": work.state_root()}
            )
            sealed = Block(
                header=self._seal(header),
                coinbase=coinbase,
                transactions=transactions,
                proofs=proofs,
            )
            over = block_size(sealed) - params.max_block_bytes
            if over <= 0:
                return sealed
            if not transactions:
                break
            transaction_budget = max(0, transaction_budget - over - 1)
        raise ChainError(
            f"block {height}: no body fits the {params.max_block_bytes}-byte cap "
            f"after {_BODY_SIZE_ATTEMPTS} attempt(s)"
        )

    def _selection_budget(self, header: BlockHeader, proofs: tuple[WinProof, ...]) -> int:
        """Bytes left for selected transactions once the rest of the block fits.

        ``max_block_bytes`` bounds the whole canonical block, not only its
        transaction list. Selecting transactions against the full cap left no
        room for the header, coinbase and proofs, so a full mempool produced a
        block that :func:`connect_block` refused as oversized -- and the node's
        settlement miner retried the same body forever. The skeleton uses the
        real provisional header, proofs and a placeholder coinbase; the small
        margin covers the roots, seal nonce and the real coinbase's reward
        fields.
        """
        coinbase = make_coinbase(header.miner, 0, self.params.network_id)
        skeleton = Block(header=header, coinbase=coinbase, transactions=(), proofs=proofs)
        return max(0, self.params.max_block_bytes - block_size(skeleton) - _BODY_SIZE_MARGIN)

    def _priced_body(
        self,
        header: BlockHeader,
        select: Callable[[], tuple[Transaction, ...]],
        proofs: tuple[WinProof, ...],
        *,
        heartbeat: bool,
    ) -> tuple[tuple[Transaction, ...], State, int] | None:
        """Apply a candidate body exactly as the validator will, dropping refusals.

        The pool prices a swap at the marginal price against its running
        projection (``chain/tx.py: _apply_swap`` without an auction), while a
        block settles every swap for a pool at one clearing price fixed from the
        block's start-of-block reserves. A body the pool selects can therefore
        spend proceeds the block does not pay, and the validator refuses it.

        Rebuilding that body on every poll is a network-wide halt (audit H-02),
        so the builder runs the *real* :func:`apply_block_body` on a scratch
        state and, when it names the transaction the chain refuses, drops that
        transaction from the pool and selects again. The loop is bounded by the
        pool, so it terminates, and what it returns is by construction a body
        this chain accepts. ``None`` means the block has nothing left to carry.
        """
        attempts = self.mempool.pending_transaction_count + 1
        for _ in range(attempts):
            transactions = select()
            if heartbeat and not transactions:
                # A heartbeat block exists to carry a transaction; with the pool
                # empty, or emptied by the drops above, there is no block.
                return None
            work = self.chain.state.copy()
            # The validator's own view of the child block: height, timestamps,
            # tip and proof window, advanced by the one function both paths call
            # (audits C-02, C-03). Anything this omits is a field the body path
            # would see differently here than in ``connect_block``.
            open_block_view(work, self.params, header)
            try:
                fees = apply_block_body(
                    work, self.params, header, transactions, proofs, book=self.chain.book
                )
            except BlockValidationError as exc:
                offender = exc.txid
                if offender is None or not self.mempool.has_transaction(offender):
                    # Not a body problem this builder can fix: a proof the block
                    # cannot settle, or a transaction the pool no longer holds.
                    # Raising keeps the failure loud, with the txid in the text.
                    raise
                self.mempool.remove_transaction(offender)
                continue
            return transactions, work, fees
        raise ChainError(
            f"no body the mempool offers for height {header.height} passes "
            f"validation after dropping {attempts - 1} transaction(s)"
        )

    def build_and_append(self, *, timestamp: int) -> tuple[Block, Reorg | None] | None:
        """Build the next block and append it to the chain."""
        block = self.build(timestamp=timestamp)
        if block is None:
            return None
        return block, self.chain.add_block(block)


__all__ = ["MAX_SEAL_ATTEMPTS", "BlockBuilder", "DrandAttestation", "ordered_proofs"]
