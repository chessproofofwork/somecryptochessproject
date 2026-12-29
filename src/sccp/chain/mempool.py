"""The mempool: transaction and proof pools (PROTOCOL.md sections 10 and 9).

Admission runs the full block checklist against a *projection* of the tip state,
so a transaction that depends on an earlier pending transaction from the same
sender is admitted and a transaction that double-spends the sender's projected
nonce is not. The pool keeps one entry per ``(sender, nonce)`` and one entry per
``game_hash``/``proof_id``, which is what makes "exactly one transaction per
``(from, nonce)``" true above the chain as well as on it.

Ordering is deterministic and takes the roster first: a proofless block carries
exactly one transaction (PROTOCOL.md 12.2), so the transaction a block picks is
the whole of that block's ledger work, and an epoch of five such blocks can only
complete two seats' worth of ``availability``+``reveal`` pairs. Selection
therefore ranks a sender's *next* transaction by what the epoch loses if it is
missed -- window-closing work (``reveal``, the timeout family) and the focused
pair first, then the weighed variant's seat work, then any other variant's, then
ordinary traffic -- and only then by fee and by the height-rotated turn that keeps
one sender from owning every slot. Each sender's transactions stay in nonce order,
so a seat's reveal can never be picked ahead of the availability it needs.

Two completed seats are only a game if they play the *same variant*, and an
epoch has fewer slots than a six-seat, two-variant roster needs. Selection
therefore also picks the two seats it will pay for before it looks at anything
else: two seats of one variant aimed at the same epoch, and the variant is the one
the chain says is short of seats -- standard, whose wins are the only ones that
fill a block's proof quota -- or, once it is not, the one that has waited longest
to be on a roster again. No part of that choice reads the pool's own composition,
so a crowd of token variants cannot move the turn, and a variant that cannot field
two seats for one epoch never holds it. Everything outside that focus waits, so
the epoch cannot spend all five slots on halves the pairing rule then refuses.
Matching is within a variant (:func:`sccp.protocol.pairing.pair`), so two seats of
different variants are two half-games, not one -- the live testnet sat at epoch 553
with a roster that held one standard and one Chess960 seat and had not opened a
game since epoch 81, and again at epoch 1810 with an empty roster and five
availabilities two epochs out per epoch. Two nodes with the same pool therefore
build the same block body.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Final

from sccp.chain.block import check_proof
from sccp.chain.state import State, epoch_end_height
from sccp.chain.tx import apply_transaction, tx_size, txid, validate_transaction
from sccp.chess.openings import OpeningBook
from sccp.config import NetworkParams
from sccp.errors import LedgerError, MempoolError, SerializationError, TxValidationError
from sccp.protocol.models import BlockHeader, Transaction, TxType, WinProof
from sccp.serialization import canonical_json
from sccp.variants import STANDARD_VARIANT

DEFAULT_MAX_BYTES = 16 * 1024 * 1024
"""Default cap on the canonical size of the pending transactions, in bytes."""

DEFAULT_MAX_PROOF_BYTES = 16 * 1024 * 1024
"""Default cap on the canonical size of the pending proofs, in bytes."""

DEFAULT_MAX_PER_SENDER = 128
"""Default cap on how many transactions one sender may keep pending."""

ONE_SHOT_TYPES: Final[frozenset[TxType]] = frozenset(
    {TxType.REVEAL, TxType.TIMEOUT_CLAIM, TxType.TIMEOUT_DISPUTE, TxType.TIMEOUT_ANSWER}
)
"""Transactions an epoch can **lose**, not defer (selection rank 0).

Each one names state that is already committed -- the availability a reveal
opens, the clock evidence a claim spends, the claim a dispute answers -- and a
closed window cannot be re-created by signing again. Missing one costs the epoch
the game, the win or the dispute permanently, so these outrank everything else.
"""

ROSTER_TYPES: Final[frozenset[TxType]] = frozenset({TxType.AVAILABILITY})
"""Transactions that decide which seats can play at all (selection rank 1).

An availability commitment that misses its window costs its seat that epoch and
nothing more: the miner commits again for a later epoch. It still ranks above
ordinary traffic, because a heartbeat stretch that spends every slot on
transfers leaves the roster empty, and an empty roster produces no games -- which
is the only thing that ever returns capacity to the pool.
"""


def selection_rank(tx: Transaction) -> int:
    """How much this epoch loses if ``tx`` misses its window: 0 first, 2 last.

    The rank is a property of the *type*, which is what makes it a pure function
    of the pool: two nodes rank the same pool identically. A sender's queue is
    ranked by its head only, so a seat's reveal (rank 0) stays invisible until
    the availability it depends on (rank 1) has been applied -- nonce order, not
    preference, is what keeps a reveal from arriving before its commitment.
    """
    if tx.type in ONE_SHOT_TYPES:
        return 0
    if tx.type in ROSTER_TYPES:
        return 1
    return 2


def proof_size(proof: WinProof) -> int:
    """Canonical byte size of ``proof``, used for the pool's size cap."""
    return len(canonical_json(proof.model_dump(mode="json")))


def _settleable(proof: WinProof, *, height: int, params: NetworkParams) -> bool:
    """Whether a block at ``height`` may settle ``proof`` (PROTOCOL.md 12.2).

    A proof is valid in blocks *after* its epoch: :func:`sccp.chain.block.check_proof`
    rejects ``proof.epoch >= header.epoch``, and the header at
    ``epoch_end_height(e)`` still belongs to epoch ``e``. Settlement therefore
    starts at the first block of epoch ``e + 1`` and closes
    ``claim_window`` blocks after the epoch's last one. Admission, selection and
    re-basing all use this one test for the epoch window, so the pool is never
    stricter than a block (which would strand a proof the next block would
    accept) and never looser (which would offer a builder a proof its block
    cannot carry). A ``time_forfeit`` proof has a second window, the dispute
    window of the claim it finalises: see :func:`_waiting_for_its_claim`.
    """
    ended = epoch_end_height(proof.epoch, params)
    return ended < height <= ended + params.claim_window


def _waiting_for_its_claim(proof: WinProof, state: State, *, height: int) -> bool:
    """Whether ``proof``'s timeout claim is still inside its dispute window.

    A ``time_forfeit`` proof that names a claim is also that claim's
    finalisation (PROTOCOL.md 10.4): :func:`sccp.chain.block._apply_proof` runs
    :func:`sccp.chain.timeout.finalise_claim` and refuses the whole body when it
    says no. A claim finalises only in a block *past* its ``deadline_height`` --
    ``timeout_dispute_window`` blocks after it was opened -- and that is a clock
    the proof's own epoch window (:func:`_settleable`) knows nothing about, so the
    pool could hold a proof inside the epoch window that no block could carry.

    A body the chain refuses is normally rebuilt without the transaction it
    named (H-02), but a proof has no fee and no txid to drop: the builder raised
    on every poll, for every miner, and the chain stopped at that height (the
    2026-12-06 testnet halt at height 174, where the pool offered a
    ``time_forfeit`` proof whose claim could not finalise yet).

    The claim's certificate, claimant and dispute state are what
    :func:`sccp.chain.block.check_proof` already checked at admission, so the
    deadline is what is left to wait for; a claim the pool's projection does not
    hold at all cannot be finalised by any block either, so that proof waits too,
    until a re-base brings the claim into view. Waiting is not dropping: the proof
    stays in the pool and the first block past the deadline may settle it.
    """
    if proof.termination != "time_forfeit" or proof.timeout_claim_id is None:
        return False
    record = state.timeout_claims.get(proof.timeout_claim_id)
    if record is None:
        return True
    if record.disputed_without_answer:
        return True
    return height <= record.deadline_height


@dataclass(slots=True)
class MempoolEntry:
    """A pending transaction and the height it entered the pool at."""

    tx: Transaction
    txid: str
    added_height: int
    size: int


def _current_txid(tx: Transaction) -> str | None:
    """The txid of ``tx`` as it stands, or ``None`` if its payload cannot be encoded.

    A frozen model still exposes its nested payload, so every maintenance path
    compares the current txid with the admitted one and drops an entry that
    changed. A payload that no longer canonicalizes is such a change, not a reason
    to abort a selection pass or a re-base.
    """
    try:
        return txid(tx)
    except SerializationError:
        return None


def _variant_of(state: State, sender: str) -> str | None:
    """The variant ``sender`` registered for, or ``None`` if unregistered."""
    account = state.account(sender)
    if account.public_key is None:
        return None
    return account.variant or "standard"


def _pending_index(entries: list[MempoolEntry], kind: TxType, epoch: int) -> int | None:
    """Index of the first pending ``kind`` transaction naming ``epoch``, or ``None``."""
    for index, entry in enumerate(entries):
        if entry.tx.type is kind and entry.tx.payload.get("epoch") == epoch:
            return index
    return None


ROTATION_MEMORY_EPOCHS: Final = 32
"""How far back the focus looks for the epoch a variant was last on a roster.

The turn goes to the variant that has waited longest, so this is a memory and not
a rule: a variant whose reveals kept failing to land has no entry in the window
and keeps the turn, which is what lets it come back. Epoch records outlive
``attestation_window_epochs`` (256 on every network), so a window of this size is
short enough to walk on every block and long enough that no variant served
recently looks unserved.
"""


def _seat_stages(
    queues: dict[str, list[MempoolEntry]],
    work: State,
    *,
    current: int,
) -> dict[str, dict[int, list[tuple[int, int, str]]]]:
    """``variant -> the epoch a seat is aimed at -> (stage, cost, sender)``.

    A seat can serve the roster of one epoch, and the epoch it serves is the one it
    is revealed for: ``current + 1`` for a seat whose availability is already on
    chain, and any epoch in ``[current + lead, current + lead + grace]`` for one
    still committing -- a commitment inside the grace window is as good as one at
    the lead, and a reveal is valid for any epoch whose availability is on chain,
    so a focus that only looked at ``current + lead`` was blind to every seat that
    committed late. Two seats are a game only if they play the same variant *and*
    aim at the same epoch, which is why both are part of the key.

    Within one epoch a seat is in one of four states, cheapest first:

    * 0 -- already revealed for it: the seat is on that roster and costs no slot;
    * 1 -- finishable: its availability is on chain and a reveal for it is pending
      behind whatever precedes that reveal in its queue, so it costs the position
      of that reveal plus one slot;
    * 2 -- already seeded: its availability for a later epoch is on chain and
      nothing of this epoch's work is pending, so it costs no slot and becomes
      finishable when that epoch comes round;
    * 3 -- seedable: an availability for a later epoch is pending, so it costs the
      position of that availability plus one slot.

    An already seeded seat still counts on purpose. The focus is recomputed by
    every block of the epoch, and a seat whose availability this epoch's first
    blocks mined has *nothing* left pending: without its own stage it would drop
    out of the ranking and a third seat of the same variant would take its place,
    so one variant's seeding would soak up slot after slot while the pair it was
    holding is what the epoch actually paid for.
    """
    params = work.params
    lead = params.availability_lead
    reveal_epoch = current + 1
    seeding = range(current + lead, current + lead + params.availability_grace_epochs + 1)
    revealed = work.reveals.get(reveal_epoch, {})
    committed = work.availability.get(reveal_epoch, {})
    seeded = {epoch: work.availability.get(epoch, {}) for epoch in seeding}
    senders = set(queues) | set(revealed) | set(committed)
    for seats in seeded.values():
        senders.update(seats)
    stages: dict[str, dict[int, list[tuple[int, int, str]]]] = {}
    for sender in sorted(senders):
        variant = _variant_of(work, sender)
        if variant is None:
            continue
        by_epoch = stages.setdefault(variant, {})
        if sender in revealed:
            by_epoch.setdefault(reveal_epoch, []).append((0, 0, sender))
            continue
        entries = queues.get(sender, [])
        reveal_at = _pending_index(entries, TxType.REVEAL, reveal_epoch)
        if sender in committed and reveal_at is not None:
            by_epoch.setdefault(reveal_epoch, []).append((1, reveal_at + 1, sender))
            continue
        on_chain = next((epoch for epoch in seeding if sender in seeded[epoch]), None)
        if on_chain is not None:
            by_epoch.setdefault(on_chain, []).append((2, 0, sender))
            continue
        for epoch in seeding:
            at = _pending_index(entries, TxType.AVAILABILITY, epoch)
            if at is not None:
                by_epoch.setdefault(epoch, []).append((3, at + 1, sender))
                break
    return stages


def _served_memory(work: State, *, current: int, variants: Collection[str]) -> dict[str, int]:
    """The newest epoch before this turn in which each variant held a seat.

    The turn is held for ``availability_lead`` epochs -- one full commitment round
    trip -- so the memory is read as it stood when the turn began, at
    ``(current // availability_lead) * availability_lead``: what the holder does
    during its own turn must not be what takes the next turn away from it. A
    variant that won a game is therefore served for the *next* turn, and one whose
    reveals never landed looks unserved for ever inside the window and keeps the
    turn until they do -- the 2026-12-29 freeze, where the two standard seats lost
    one epoch to the Chess960 seats and the focus never came back to them.

    A seat counts as served when it reached a roster (:attr:`State.epochs`) or when
    its reveal landed (:attr:`State.reveals`): the two agree wherever both are
    kept, and the reveal is what a node replaying pool work alone has.
    """
    lead = work.params.availability_lead
    start = (current // lead) * lead
    floor = max(0, start - ROTATION_MEMORY_EPOCHS)
    served = {variant: -1 for variant in variants}
    unresolved = set(variants)
    for epoch in range(start - 1, floor - 1, -1):
        record = work.epochs.get(epoch)
        if record is not None:
            for member in record.roster.values():
                if member.variant in unresolved:
                    served[member.variant] = epoch
                    unresolved.discard(member.variant)
        for address in work.reveals.get(epoch, {}):
            variant = _variant_of(work, address)
            if variant in unresolved:
                served[variant] = epoch
                unresolved.discard(variant)
        if not unresolved:
            break
    return served


def _weighed_short(
    stages: dict[str, dict[int, list[tuple[int, int, str]]]], work: State, *, current: int
) -> bool:
    """Whether the weighed variant is short of the seats that refill proof blocks.

    A block's quota is filled by standard chess wins alone
    (:func:`sccp.chain.block.weighed_proofs`), so an epoch whose standard roster
    cannot field ``epoch_length * k_min`` games never gets the quota back down to
    ``k_min`` and stays in proofless blocks -- whose single slot is a twentieth of
    the ledger work a proof-carrying block holds. The focus therefore stops
    rotating while the weighed variant has fewer seats ready for ``current + 1``
    than ``2 * ceil(epoch_length * k_min / rounds_per_epoch)``: the seats an epoch
    needs to fill its quota at k_min, with a game per seat per round as the pairing
    rule allows, capped at the ``epoch_length // 2`` seats a proofless epoch can
    complete at all (a floor above that could never be met, and would hold the turn
    for ever on a network whose heartbeats cannot carry it).
    """
    params = work.params
    proofs = params.epoch_length * params.k_min
    seats = 2 * -(-proofs // params.rounds_per_epoch)
    buckets = stages.get(STANDARD_VARIANT, {})
    in_play = sum(len(bucket) for bucket in buckets.values())
    need = min(seats, params.epoch_length // 2, in_play)
    return len(buckets.get(current + 1, ())) < need


def _focus_variant(
    candidates: dict[str, dict[int, list[tuple[int, int, str]]]],
    stages: dict[str, dict[int, list[tuple[int, int, str]]]],
    work: State,
    *,
    current: int,
) -> str:
    """Which variant's pair this epoch pays for: the turn, and the weighed floor.

    Every variant with two seats aimed at one epoch can be paid for; none other
    can. The turn goes to the candidate that has waited longest
    (:func:`_served_memory`), read as it stood when the turn began, so what a
    variant does with a turn is not what decides the next one. Two things break a
    tie: a candidate whose two seats are aimed at ``current + 1``, because that is
    a pair the last turn already paid for and this is the turn that has to land it
    (the six-seat replay lost a variant's pair whenever the other variant's needs
    were louder), and then the variant name, which only ever decides the first
    turn a set of never-served variants take. A variant that has never held a seat
    therefore outranks one that has, which is how a variant left off the roster
    comes back -- and a new token is served the same way, once it can field two
    seats for one epoch.

    The floor overrides the turn while :func:`_weighed_short` says the weighed
    variant cannot yet refill a proof block: a token variant's win weighs nothing,
    so a chain that spends its heartbeat slots on tokens while standard is short
    never regains the capacity that would let tokens ride in a proof-carrying block
    at all. It yields to a pair already in flight -- the turn that seeded it is the
    turn that has to land it -- and it lifts the moment the weighed variant holds
    the seats it needs, because its seats keep coming from the slots the focus
    does not spend (:func:`_variant_priority` puts them ahead of every other
    variant's roster work).

    The rotation is a rotation and not a score on purpose. A variant that is one
    seat ahead stays ahead for ever if the focus is given to whoever is ahead: the
    seat it completes this epoch is the seat that wins it the next epoch's focus,
    the other variant's reveals wait behind those slots, and a variant whose
    reveals never land is off the roster for good (the live testnet at epoch 553,
    and the three-hour proofless run that followed). Registering a token to take a
    turn it has not waited for costs a registration per turn and gains it nothing
    but the seats it could have had from the ordinary rotation.
    """
    served = _served_memory(work, current=current, variants=candidates)

    def key(variant: str) -> tuple[int, int, str]:
        # A pair that can finish this epoch outranks one that cannot, but only
        # inside one memory value: a variant that finishes every epoch would
        # otherwise hold the turn for ever and the rotation would never reach
        # anybody else.
        in_flight = 0 if current + 1 in candidates[variant] else 1
        return (served[variant], in_flight, variant)

    turn = min(candidates, key=key)
    if (
        STANDARD_VARIANT in candidates
        and current + 1 not in candidates[turn]
        and _weighed_short(stages, work, current=current)
    ):
        # The floor yields to a pair already in flight: the turn that seeded it is
        # the turn that has to land it, and the weighed roster's seats keep coming
        # from the slots the focus does not spend (they outrank every other
        # variant's roster work; :func:`_variant_priority`).
        return STANDARD_VARIANT
    return turn


def _epoch_focus(
    queues: dict[str, list[MempoolEntry]],
    work: State,
    *,
    current: int,
) -> frozenset[str]:
    """The seats this epoch's slots belong to: at most two of one variant.

    ``epoch_length`` slots cannot carry a six-seat, two-variant roster: every seat
    needs an availability and a reveal, a reveal still pending when the epoch ends
    is dropped at the boundary and never retried, and a seat whose availability was
    never mined has nothing to reveal at all. Five slots spread over five seats'
    availabilities complete no seat, so the next roster is empty; an empty roster
    matches no game, a game is the only thing that wins a proof, and a proof is the
    only thing that returns capacity to the pool. The live testnet sat there at
    epoch 1810: every block after it carried one availability for an epoch two out,
    the rosters of epochs 1810, 1811 and 1812 were empty, and the last match opened
    before epoch 1809. Selection must therefore *choose* a pair and pay for it
    rather than let the fee market choose five halves.

    The pair is chosen in two steps. :func:`_seat_stages` groups the seats by the
    variant and the epoch each is aimed at; a variant without two seats for one
    epoch is not a candidate at all, because two slots are the whole of the focus
    and one seat of a variant turns them into nothing the pairing rule can use.
    :func:`_focus_variant` then names the variant -- the weighed one while its
    roster is short, and otherwise the one that has waited longest -- and the two
    cheapest of that variant's seats for the nearest epoch it can reach are the
    focus: their transactions outrank everything but window-closing work, which is
    what lets two of them complete inside one epoch of single-transaction blocks.
    """
    stages = _seat_stages(queues, work, current=current)
    pairs = {
        variant: {epoch: sorted(seats) for epoch, seats in by_epoch.items() if len(seats) > 1}
        for variant, by_epoch in stages.items()
    }
    candidates = {variant: units for variant, units in pairs.items() if units}
    if not candidates:
        return frozenset()
    variant = _focus_variant(candidates, stages, work, current=current)
    seats = candidates[variant][min(candidates[variant])]
    return frozenset(sender for _stage, _cost, sender in seats[:2])


def _variant_priority(tx: Transaction, focus: frozenset[str], variant: str | None) -> int:
    """Where ``tx`` sits in the focus ordering: 0 first, 3 last.

    * 0 -- the focused seats' roster work, and the timeout family (a claim,
      dispute or answer), whose window closes on state the chain already holds and
      cannot be re-signed: the focused pair *is* the next game, and a missed
      dispute is a game lost for good;
    * 1 -- the weighed variant's roster work: standard chess is the only variant
      whose wins fill a block's quota, so its seats are the chain's capacity;
    * 2 -- every other variant's roster work: the turn above already pays for one
      pair of each variant in rotation, and an unbounded crowd of token variants
      must not be able to outrank the weighed roster's leftovers;
    * 3 -- ordinary traffic, which is always the most expendable.

    ``variant`` is the sender's registered variant. The order is a pure function of
    the transaction, the focus and the chain's account registry, so two nodes with
    the same pool still build the same body.
    """
    if tx.type in (TxType.AVAILABILITY, TxType.REVEAL):
        if tx.sender in focus:
            return 0
        return 1 if variant == STANDARD_VARIANT else 2
    return 0 if tx.type in ONE_SHOT_TYPES else 3


@dataclass(slots=True)
class Mempool:
    """Pending transactions and proofs for one chain tip.

    The pool is bounded. ``max_bytes``, ``max_proof_bytes`` and
    ``max_per_sender`` are node policy, not consensus: two nodes on one network
    accept the same blocks, but an operator decides how much unconfirmed work
    this one holds. When the byte cap is reached the sender whose queue a builder
    values least is dropped first -- ordinary traffic before roster work, then
    lowest fee, newest arrival, txid -- and admission is transactional: a
    transaction that would displace others is checked against the state that
    displacement would leave, and a rejected admission changes nothing at all.
    """

    params: NetworkParams
    tip_state: State
    book: OpeningBook | None = None
    max_bytes: int = DEFAULT_MAX_BYTES
    """Cap on the canonical size of pending transactions (0: unbounded)."""
    max_proof_bytes: int = DEFAULT_MAX_PROOF_BYTES
    """Cap on the canonical size of pending proofs (0: unbounded)."""
    max_per_sender: int = DEFAULT_MAX_PER_SENDER
    """Cap on one sender's pending transactions (0: unbounded)."""
    fee_per_byte: int = 0
    """Node floor above the consensus minimum, per canonical byte (0: none)."""
    transactions: dict[str, MempoolEntry] = field(default_factory=dict)
    proofs: dict[str, WinProof] = field(default_factory=dict)
    _proof_sizes: dict[str, int] = field(default_factory=dict)
    _game_hashes: set[str] = field(default_factory=set)
    _nonces: dict[tuple[str, int], str] = field(default_factory=dict)
    _projection: State | None = None

    def __post_init__(self) -> None:
        self._projection = self.tip_state.copy()
        for digest, entry in self.transactions.items():
            self._nonces[(entry.tx.sender, entry.tx.nonce)] = digest
        self._proof_sizes = {proof_id: proof_size(proof) for proof_id, proof in self.proofs.items()}

    @property
    def projection(self) -> State:
        """The tip state with every pending transaction applied."""
        if self._projection is None:  # pragma: no cover - defensive
            self._projection = self.tip_state.copy()
        return self._projection

    def __len__(self) -> int:
        """Number of pending transactions plus pending proofs."""
        return len(self.transactions) + len(self.proofs)

    @property
    def next_height(self) -> int:
        """The height of the block these transactions would enter.

        Admission uses it rather than the tip height because epoch windows,
        maturity and median-time-past are judged against the block a transaction
        lands in; at an epoch boundary the two differ by one epoch.
        """
        return self.tip_state.height + 1

    @property
    def pending_transaction_count(self) -> int:
        """How many transactions wait in the pool (proofs are counted apart)."""
        return len(self.transactions)

    @property
    def transaction_bytes(self) -> int:
        """Canonical size of the pending transactions, in bytes."""
        return sum(entry.size for entry in self.transactions.values())

    @property
    def proof_bytes(self) -> int:
        """Canonical size of the pending proofs, in bytes."""
        return sum(self._proof_sizes.values())

    def _sender_count(self, sender: str) -> int:
        """How many of ``sender``'s transactions are pending."""
        return sum(1 for entry in self.transactions.values() if entry.tx.sender == sender)

    def _evictable(self, size: int, sender: str) -> tuple[str, ...]:
        """The txids that would make room for ``size`` bytes from ``sender``.

        A victim is always a *different* sender and its whole queue goes: a
        sender's transactions are only valid in nonce order, so dropping one of
        them would orphan the rest and leave the projection disagreeing with the
        pool. Proofs are not evicted here; they have their own bound and cannot
        be re-created cheaply.

        Ranking is by what a builder reads first. A queue of ordinary traffic goes
        before any queue whose head is roster work (:func:`selection_rank` 0 or 1):
        a transfer that is refused is signed again at the next height, while a seat
        whose availability or reveal is evicted has lost its epoch, and a
        selection-time focus cannot recover a transaction that admission already
        dropped. A token variant's roster work is in the same class as standard's
        here, because the pool is not what decides which variant holds the focus --
        the chain is (:func:`_epoch_focus`), and it cannot decide for a seat that is
        no longer pending. Inside a class the fee a builder reads first wins -- the
        queue's cheapest transaction standing for the whole queue -- with arrival
        order as the tie-break: the newest queue goes before an older one. Per-byte
        ranking was the proxy this used to use, and with flat fees (every ordinary
        transaction pays ``min_fee``) it degenerates to ``1 / size``, which evicts
        exactly the large transactions a builder wants most (audit I-05). The txid
        is the final tie-break, so two nodes holding the same pool choose the same
        victims.

        Nothing is mutated and nothing is re-projected: whether these victims are
        dropped is the caller's decision, taken only once the newcomer has passed
        its checks (audit M-03). The pool is never left smaller than it started by
        a transaction that was then refused.

        Raises :class:`MempoolError` when even evicting every other sender would
        not make room, and the message then reports the pool as it stands.
        """
        if self.max_bytes <= 0:
            return ()
        total = self.transaction_bytes
        if total + size <= self.max_bytes:
            return ()
        queues: dict[str, list[MempoolEntry]] = {}
        for entry in self.transactions.values():
            if entry.tx.sender != sender:
                queues.setdefault(entry.tx.sender, []).append(entry)

        def rank(entries: list[MempoolEntry]) -> tuple[int, int, int, str]:
            head = min(entries, key=lambda entry: entry.tx.nonce)
            return (
                0 if selection_rank(head.tx) >= 2 else 1,
                min(entry.tx.fee for entry in entries),
                -max(entry.added_height for entry in entries),
                min(entry.txid for entry in entries),
            )

        victims: list[str] = []
        for entries in sorted(queues.values(), key=rank):
            if total + size <= self.max_bytes:
                break
            total -= sum(entry.size for entry in entries)
            victims.extend(entry.txid for entry in entries)
        if total + size > self.max_bytes:
            raise MempoolError(
                f"mempool is full: {self.transaction_bytes} of {self.max_bytes} bytes "
                f"are pending and this transaction needs {size}"
            )
        return tuple(victims)

    # -- transactions -------------------------------------------------------

    def add_transaction(
        self,
        tx: Transaction,
        *,
        height: int | None = None,
        verify_signature: bool = True,
        size: int | None = None,
    ) -> str:
        """Admit a transaction and return its txid.

        ``verify_signature=False`` and ``size`` are for re-admitting an entry the
        pool already validated at this or an earlier tip: the transaction is
        frozen, and :meth:`reset` checks its txid before taking this path. Public
        admission always verifies the signature.

        Admission is atomic with respect to eviction: either the transaction
        enters and the room it needed is made, or it is refused and the pool is
        exactly as it was. See :meth:`_evictable`.
        """
        height = self.next_height if height is None else height
        try:
            digest = txid(tx)
        except SerializationError as exc:
            raise MempoolError(f"transaction rejected (schema): {exc}") from exc
        if digest in self.transactions:
            raise MempoolError(f"transaction {digest} is already in the mempool")
        key = (tx.sender, tx.nonce)
        existing = self._nonces.get(key)
        if existing is not None and existing in self.transactions:
            raise MempoolError(
                f"{tx.sender} already has a pending transaction with nonce {tx.nonce}"
            )
        if size is None:
            size = tx_size(tx)
        if self.max_per_sender > 0 and self._sender_count(tx.sender) >= self.max_per_sender:
            raise MempoolError(
                f"{tx.sender} already has {self.max_per_sender} transactions pending; "
                "wait for a block before sending more"
            )
        if self.fee_per_byte > 0:
            floor = self.fee_per_byte * size
            if tx.fee < floor:
                raise MempoolError(
                    f"transaction fee {tx.fee} is below this node's policy of "
                    f"{self.fee_per_byte} per byte ({floor} for {size} bytes)"
                )
        # Eviction is a decision, not a side effect. ``_evictable`` names the
        # queues that would go and mutates nothing; the newcomer is validated
        # against the state those evictions would leave; only a newcomer that
        # passes drops anybody. A rejected transaction must leave the pool exactly
        # as it found it: evicting first and validating second let one unsigned
        # 128 KiB payload empty other senders' queues for free (audit M-03).
        victims = self._evictable(size, tx.sender)
        projection = self.projection
        dropped: tuple[str, ...] = ()
        if victims:
            projection, dropped = self._rebuild(exclude=frozenset(victims))
        try:
            validate_transaction(
                tx,
                self.params,
                projection,
                height=height,
                for_mempool=True,
                verify_signature=verify_signature,
                size=size,
            )
        except TxValidationError as exc:
            raise MempoolError(f"transaction rejected ({exc.reason}): {exc}") from exc
        if dropped:
            for victim in dropped:
                self._drop_entry(victim)
            self._projection = projection
            # A pending proof can be admissible only because of a transaction
            # that just left (a token registration, say), so the proof checklist
            # is re-run against the projection the pool now holds.
            self._recheck_proofs(projection)
        self.transactions[digest] = MempoolEntry(tx=tx, txid=digest, added_height=height, size=size)
        self._nonces[key] = digest
        apply_transaction(self.projection, tx, height=height)
        return digest

    def remove_transaction(self, digest: str) -> None:
        """Drop a transaction by txid; re-project the remaining pool."""
        if digest not in self.transactions:
            return
        self._drop_entry(digest)
        self._reproject()

    def _drop_entry(self, digest: str) -> None:
        """Remove one entry and its nonce index, without re-projecting."""
        entry = self.transactions.pop(digest, None)
        if entry is None:
            return
        key = (entry.tx.sender, entry.tx.nonce)
        if self._nonces.get(key) == digest:
            self._nonces.pop(key, None)

    def has_transaction(self, digest: str) -> bool:
        """Whether this txid is pending."""
        return digest in self.transactions

    # -- proofs -------------------------------------------------------------

    def add_proof(self, proof: WinProof) -> str:
        """Admit a win proof after the same checks a block would apply.

        The proof is checked against a synthetic header for the next block won by
        ``proof.winner``, which is exactly the context a block builder would give
        it. Expensive chess replay therefore happens at admission, not at build
        time, and an invalid proof never reaches a block.

        The replay is the expensive half of that, and a caller that must not hold
        a lock across it splits the call: :meth:`check_proof` against a snapshot
        taken under the lock, then :meth:`admit_proof` to take the lock again for
        the uniqueness re-check and the insert (audit S-01). Both halves run the
        same checks; only the moment they run differs.
        """
        self.check_proof(proof, self.projection)
        return self.admit_proof(proof)

    def check_proof(self, proof: WinProof, state: State) -> None:
        """The expensive half of admission: the cheap checks, then the chess replay.

        ``state`` is the state the proof is judged against -- callers pass
        :attr:`projection`, or a :meth:`proof_view` snapshot of it. Nothing is
        inserted, so a refusal leaves the pool exactly as it was.

        The projection rather than the bare tip is what admission uses, and
        deliberately: a block applies its transactions before its proofs, so a
        token registered by a pending transaction is already part of the state a
        proof in the same block is checked against. Using ``tip_state`` would
        reject a proof for a variant whose ``register_token`` is waiting here.
        """
        self._reserve_proof(proof)
        self._check_proof(proof, state)

    def proof_view(self) -> State:
        """A snapshot of :attr:`projection` to replay a proof against, lock-free.

        ``State.copy()`` is copy-on-write, so taking one is cheap and the caller
        can spend hundreds of milliseconds of chess replay against it without
        holding the node's write lock (audit S-01). The snapshot goes stale the
        moment the pool or the tip moves, which admission already tolerates: a
        proof is judged against the projection, never against the tip.
        """
        return self.projection.copy()

    def admit_proof(self, proof: WinProof) -> str:
        """The cheap half of admission: re-check uniqueness and the bound, then insert.

        Raises :class:`MempoolError` for exactly the states the caller's lock
        exists to keep true -- a proof id or game hash that arrived while an
        earlier replay was running, a pool that filled up in the meantime -- so
        two concurrent admissions of the same game cannot both land. The replay
        is *not* repeated here; see :meth:`add_proof`.
        """
        return self._insert_proof(proof, self._reserve_proof(proof))

    def _reserve_proof(self, proof: WinProof) -> int:
        """The cheap admission checks; return the proof's canonical size."""
        if proof.proof_id in self.proofs:
            raise MempoolError(f"proof {proof.proof_id} is already in the mempool")
        if proof.game_hash in self._game_hashes:
            raise MempoolError(f"game {proof.game_hash} already has a pending proof")
        size = proof_size(proof)
        if self.max_proof_bytes > 0 and self.proof_bytes + size > self.max_proof_bytes:
            raise MempoolError(
                f"the proof pool is full: {self.proof_bytes} of {self.max_proof_bytes} "
                f"bytes are pending and this proof needs {size}"
            )
        return size

    def _insert_proof(self, proof: WinProof, size: int) -> str:
        """Record an admitted proof and its accounting."""
        self.proofs[proof.proof_id] = proof
        self._proof_sizes[proof.proof_id] = size
        self._game_hashes.add(proof.game_hash)
        return proof.proof_id

    def _check_proof(self, proof: WinProof, state: State) -> None:
        """Run the block's proof checklist against ``state``.

        Admission uses the projection; maintenance uses it after a removal has
        rebuilt the projection, which is how a proof that depended on an evicted
        transaction (a token registration, say) leaves the pool instead of
        reaching a block that can no longer settle it.
        """
        if proof.network != self.params.network_id:
            raise MempoolError(f"proof is for {proof.network!r}")
        next_height = state.height + 1
        if not _settleable(proof, height=next_height, params=self.params):
            ended = epoch_end_height(proof.epoch, self.params)
            if next_height <= ended:
                # Too early: the proof only settles once its epoch has ended, and
                # the node answers with the height it becomes usable at so a miner
                # can hold on to it instead of dropping it (PROTOCOL.md 12.2).
                raise MempoolError(
                    f"proof references epoch {proof.epoch}, which ends at height {ended}; "
                    f"settlement starts at height {ended + 1} and the next block is "
                    f"{next_height}"
                )
            raise MempoolError(
                f"win from height {ended} is older than the {self.params.claim_window}-block "
                f"claim window, which closed at height {ended + self.params.claim_window}; "
                f"the next block is {next_height}"
            )
        synthetic = BlockHeader(
            version=1,
            network=self.params.network_id,
            height=next_height,
            prev_hash=state.tip_hash,
            merkle_root="00" * 32,
            state_root="00" * 32,
            roster_root="00" * 32,
            timestamp=state.timestamps[-1] if state.timestamps else 0,
            epoch=next_height // self.params.epoch_length,
            beacon_hash="00" * 32,
            wins_required=self.params.wins_required,
            seal_bits=self.params.seal_bits,
            seal_nonce=0,
            miner=proof.winner,
        )
        others = [item for item in self.proofs.values() if item.proof_id != proof.proof_id]
        try:
            check_proof(
                state,
                self.params,
                synthetic,
                proof,
                # Distinct opponents is a *block* rule, not a pool rule: every
                # pending proof is settled in a block of its own, so two of them
                # may share a loser. Applying it across the pool refused the
                # second proof against any seat already named as a loser, and on
                # a two-seat standard roster one seat is always the loser: after
                # one pending proof per seat the node took no proof at all
                # (2026-12-27 testnet, three rounds an epoch with nothing to
                # settle them).
                opponents=frozenset(),
                game_hashes=state.known_game_hashes()
                | frozenset(item.game_hash for item in others),
                proof_ids=state.known_proof_ids() | frozenset(item.proof_id for item in others),
                book=self.book,
            )
        except LedgerError as exc:
            raise MempoolError(f"proof rejected: {exc}") from exc

    def _drop_proof(self, proof_id: str) -> WinProof | None:
        """Remove one proof and its byte accounting."""
        proof = self.proofs.pop(proof_id, None)
        if proof is None:
            return None
        self._proof_sizes.pop(proof_id, None)
        self._game_hashes.discard(proof.game_hash)
        return proof

    def remove_proof(self, proof_id: str) -> None:
        """Drop a proof by id."""
        self._drop_proof(proof_id)

    def has_proof(self, proof_id: str) -> bool:
        """Whether this proof id is pending."""
        return proof_id in self.proofs

    # -- selection ----------------------------------------------------------

    def select_transactions(
        self, *, height: int, max_bytes: int | None = None, limit: int | None = None
    ) -> list[Transaction]:
        """A deterministic block body of transactions that fit the size cap.

        ``limit`` caps how many transactions the body may carry; a proofless
        heartbeat block asks for one at a time. Transactions are ranked by
        :func:`_variant_priority` before :func:`selection_rank` and before fee, so
        the availability+reveal work of the epoch's focus (:func:`_epoch_focus`)
        comes before anything else, the weighed variant's roster work comes before
        any token variant's, and all of it comes before traffic -- a
        single-transaction block spends the epoch's slot on the pair that gets a
        game opened.
        """
        if limit is not None and limit < 1:
            raise MempoolError(f"limit must be positive, not {limit}")
        cap = self.params.max_block_bytes if max_bytes is None else max_bytes
        queues: dict[str, list[MempoolEntry]] = {}
        for entry in self.transactions.values():
            queues.setdefault(entry.tx.sender, []).append(entry)
        for entries in queues.values():
            entries.sort(key=lambda entry: entry.tx.nonce)
        work = self.tip_state.copy()
        current = height // self.params.epoch_length
        focus = _epoch_focus(queues, work, current=current)
        chosen: list[Transaction] = []
        used = 0
        deferred: set[str] = set()
        progressed = True
        while True:
            if limit is not None and len(chosen) >= limit:
                break
            ready = [
                (selection_rank(entries[0].tx), entries[0].tx.fee, entries[0].tx.sender, entries)
                for entries in queues.values()
                if entries and entries[0].tx.sender not in deferred
            ]
            if not ready:
                if deferred and progressed:
                    # A sender we deferred may be payable now that somebody else
                    # applied. Retry once per round of progress, then stop: the
                    # pool never drops a still-valid transaction just because it
                    # was ready out of order.
                    deferred.clear()
                    progressed = False
                    continue
                break
            # Least expendable last. A proofless block carries exactly one
            # transaction, so this order *is* an epoch's ability to finish a seat
            # and open a game: five slots spread over five seats' availabilities
            # complete no seat at all and leave the roster empty, which is the
            # deadlock this ranking exists to break. The order is
            # :func:`_variant_priority` first -- the focused pair and every
            # window-closing transaction, then the weighed variant's seat work,
            # then any other variant's, then traffic -- and :func:`selection_rank`
            # inside it, so a reveal that is about to close still outranks an
            # availability that can be signed again. The focused pair goes first
            # because two completed seats of different variants are still no game
            # and the epoch cannot afford both pairs: the pool pays for one pair
            # and lets the rest wait a block. A crowd of token variants cannot
            # take the weighed roster's slots, because its seat work ranks below
            # it (and its own pair is what the focus turn is for).
            #
            # Inside a rank, the highest fee goes first and a height-rotated turn
            # decides among equal fees. Flat fees are the norm (every ordinary
            # transaction pays ``min_fee``), so a plain ``sender`` tie-break let one
            # low address win every proofless block and starve everyone else --
            # including the seat transactions a live testnet needs to reach a
            # quorum. Rotating by ``height`` gives every pending sender a turn
            # within ``len(senders)`` blocks while staying a pure function of the
            # pool and the block height, so two nodes still build the same body.
            senders = sorted({item[2] for item in ready})
            rotation = height % len(senders)
            rank = {
                sender: (index - rotation) % len(senders) for index, sender in enumerate(senders)
            }
            ready.sort(
                key=lambda item: (
                    _variant_priority(item[3][0].tx, focus, _variant_of(work, item[2])),
                    item[0],
                    -item[1],
                    rank[item[2]],
                )
            )
            entries = ready[0][3]
            entry = entries[0]
            # The comma between JSON array entries is part of the block's
            # canonical bytes as well, so count one byte per transaction after
            # the first. Selecting only the transactions' own sizes left a full
            # pool at ``max_bytes`` and pushed the finished block over the cap.
            separator = 1 if chosen else 0
            if used + entry.size + separator > cap:
                queues.pop(entry.tx.sender, None)
                continue
            if _current_txid(entry.tx) != entry.txid:
                # A frozen transaction cannot normally change after admission;
                # this guard keeps a mutated payload from reusing that check.
                queues.pop(entry.tx.sender, None)
                self.transactions.pop(entry.txid, None)
                key = (entry.tx.sender, entry.tx.nonce)
                if self._nonces.get(key) == entry.txid:
                    self._nonces.pop(key, None)
                continue
            try:
                validate_transaction(
                    entry.tx,
                    self.params,
                    work,
                    height=height,
                    verify_signature=False,
                    size=entry.size,
                )
            except TxValidationError:
                deferred.add(entry.tx.sender)
                continue
            apply_transaction(work, entry.tx, height=height)
            chosen.append(entry.tx)
            used += entry.size + separator
            entries.pop(0)
            progressed = True
        return chosen

    def select_proofs(self, miner: str, count: int, *, height: int) -> list[WinProof]:
        """Up to ``count`` pending weighed proofs ``miner`` can settle at ``height``.

        A weighed proof is a standard-chess win by ``miner``
        (:func:`sccp.chain.block.weighed_proofs`): the proofs that fill the block's
        quota and mint ZQWX. Eligibility is the block checklist's, not a stricter
        rule of the pool's own: a game from the epoch that ``height`` belongs to is
        settleable once ``height`` is that epoch's last block (:func:`_settleable`),
        and a ``time_forfeit`` proof also waits until a block at ``height`` could
        finalise the claim it names (:func:`_waiting_for_its_claim`).
        """
        live = [
            proof
            for proof in self.proofs.values()
            if proof.variant == STANDARD_VARIANT
            and proof.winner == miner
            and _settleable(proof, height=height, params=self.params)
            and not _waiting_for_its_claim(proof, self.projection, height=height)
        ]
        live.sort(key=lambda proof: proof.proof_id)
        chosen: list[WinProof] = []
        for proof in live:
            if len(chosen) >= count:
                break
            if any(item.loser == proof.loser for item in chosen):
                # A block carries one proof per opponent
                # (:func:`sccp.chain.block.check_proof`), so a second win over
                # the same loser cannot ride in this body: it waits for the next.
                continue
            chosen.append(proof)
        return chosen

    def select_extras(
        self,
        count: int,
        *,
        height: int,
        max_bytes: int | None = None,
        opponents: Collection[str] = (),
    ) -> list[WinProof]:
        """Up to ``count`` pending custom-token proofs any miner can settle at ``height``.

        These are the *extras*: unweighed proofs that ride beside the block's
        quota, won by anybody -- the miner's own custom-token wins included. The
        validator caps them at as many as the block's weighed proofs and at none
        while the quota is zero (:func:`sccp.chain.block._check_proof_count`), so
        the caller passes its own quota count as ``count``.

        ``max_bytes`` bounds their combined canonical size. A custom token's PGN
        is a stranger's 256 KiB at worst, and three of them would not fit a
        1 MiB block beside the quota, so a proof that does not fit is skipped and
        a smaller one behind it may still be taken. ``None`` applies no byte
        bound.

        ``opponents`` are the losers of the proofs the block already carries --
        the quota's, in practice. A block's proofs need distinct opponents
        (:func:`sccp.chain.block.check_proof`), and an extra is a stranger's win,
        so one seat can be the loser of a weighed proof and of an extra: an
        extra against a seat the quota already beat is skipped, as is a second
        extra against the same one.
        """
        taken = set(opponents)
        live = [
            proof
            for proof in self.proofs.values()
            if proof.variant != STANDARD_VARIANT
            and _settleable(proof, height=height, params=self.params)
            and not _waiting_for_its_claim(proof, self.projection, height=height)
        ]
        live.sort(key=lambda proof: proof.proof_id)
        chosen: list[WinProof] = []
        used = 0
        for proof in live:
            if len(chosen) >= count:
                break
            if proof.loser in taken:
                continue
            size = self._proof_sizes.get(proof.proof_id)
            if size is None:
                size = proof_size(proof)
            if max_bytes is not None and used + size > max_bytes:
                continue
            chosen.append(proof)
            taken.add(proof.loser)
            # Each entry is a JSON array element: its own bytes plus a separator.
            used += size + 2
        return chosen

    # -- maintenance --------------------------------------------------------

    def prune(self, height: int) -> tuple[str, ...]:
        """Drop expired transactions and return the txids that were removed."""
        ttl = self.params.mempool_ttl_blocks
        expired = [
            digest
            for digest, entry in self.transactions.items()
            if height - entry.added_height > ttl
        ]
        for digest in expired:
            entry = self.transactions.pop(digest, None)
            if entry is not None:
                key = (entry.tx.sender, entry.tx.nonce)
                if self._nonces.get(key) == digest:
                    self._nonces.pop(key, None)
        if expired:
            self._reproject()
        return tuple(expired)

    def reset(self, tip_state: State) -> None:
        """Re-base the pool on a new tip, dropping whatever no longer applies.

        Entries are immutable and were signature-checked when they entered the
        pool, so re-admission repeats the state, nonce, balance and window checks
        but reuses that verification. That is what makes a full re-base cheap
        enough to run on every block even when the pool is deep.
        """
        survivors = sorted(
            self.transactions.values(),
            key=lambda entry: (entry.tx.sender, entry.tx.nonce),
        )
        self.tip_state = tip_state
        self.transactions.clear()
        self._nonces.clear()
        next_height = tip_state.height + 1
        stale = [
            proof_id
            for proof_id, proof in self.proofs.items()
            if not _settleable(proof, height=next_height, params=self.params)
        ]
        for proof_id in stale:
            self._drop_proof(proof_id)
        self._game_hashes = {proof.game_hash for proof in self.proofs.values()}
        self._projection = tip_state.copy()
        for entry in survivors:
            if _current_txid(entry.tx) != entry.txid:
                continue
            try:
                self.add_transaction(
                    entry.tx,
                    height=next_height,
                    verify_signature=False,
                    size=entry.size,
                )
            except MempoolError:
                continue

    def rebroadcast(
        self,
        transactions: tuple[Transaction, ...] = (),
        proofs: tuple[WinProof, ...] = (),
        *,
        tip_state: State,
    ) -> tuple[int, int]:
        """Re-base on a new tip and re-admit orphaned items; return (txs, proofs)."""
        self.reset(tip_state)
        admitted_tx = 0
        admitted_proof = 0
        for tx in transactions:
            try:
                self.add_transaction(tx)
            except MempoolError:
                continue
            admitted_tx += 1
        for proof in proofs:
            try:
                self.add_proof(proof)
            except MempoolError:
                continue
            admitted_proof += 1
        return admitted_tx, admitted_proof

    def _rebuild(self, *, exclude: frozenset[str] = frozenset()) -> tuple[State, tuple[str, ...]]:
        """Project ``tip_state`` over the pool, skipping ``exclude``; drop what fails.

        Returns the projection and the txids it could not carry: the excluded
        ones plus any that no longer apply once those are gone (a transaction
        that spent an evicted sender's deposit, say). Nothing is removed from the
        pool here -- that is the caller's decision, which is what lets an
        admission be refused without the pool noticing (audit M-03).
        """
        projection = self.tip_state.copy()
        height = self.next_height
        dropped: list[str] = []
        for entry in sorted(
            self.transactions.values(), key=lambda item: (item.tx.sender, item.tx.nonce)
        ):
            if entry.txid in exclude or _current_txid(entry.tx) != entry.txid:
                dropped.append(entry.txid)
                continue
            try:
                validate_transaction(
                    entry.tx,
                    self.params,
                    projection,
                    height=height,
                    verify_signature=False,
                    size=entry.size,
                )
                apply_transaction(projection, entry.tx, height=height)
            except TxValidationError:
                dropped.append(entry.txid)
        return projection, tuple(dropped)

    def _recheck_proofs(self, projection: State) -> None:
        """Drop the pending proofs ``projection`` can no longer settle.

        A pending transaction can be the only reason a proof was admissible (a
        token registration, for instance), so the checklist is re-run whenever
        the projection changes underneath it and the pool never offers a block a
        proof it cannot settle.
        """
        for proof_id, proof in list(self.proofs.items()):
            try:
                self._check_proof(proof, projection)
            except MempoolError:
                self._drop_proof(proof_id)

    def _reproject(self) -> None:
        projection, dropped = self._rebuild()
        for digest in dropped:
            self._drop_entry(digest)
        self._projection = projection
        self._recheck_proofs(projection)


__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_PER_SENDER",
    "DEFAULT_MAX_PROOF_BYTES",
    "Mempool",
    "MempoolEntry",
    "proof_size",
]
