"""Keep a miner's transactions ahead of the chain (PROTOCOL.md 6-7, 8.4).

A miner is on epoch ``E``'s roster only if it committed availability while the
chain was in ``E - availability_lead`` and revealed the nonce during ``E - 1``.
Both are ordinary transactions, so a miner that waits for a match to reach it
can never become matchable again: the windows for the epochs it could play are
already closed by the time it reacts. This module submits those two
transactions every epoch, from the miner's own tick loop, so the roster stays
populated without an operator running the wallet by hand.

The same object carries a winner's ``timeout_claim``. A claim needs a
nonce and the same node, and it must not collide with an availability or reveal
that is already pending, so both kinds of transaction share one nonce sequence.
A submitted claim is remembered by match id and re-checked against
``GET /v1/transactions/{txid}`` on later ticks; if the node no longer knows it,
the claim is rebuilt with a fresh nonce instead of silently disappearing. A
remembered claim that fell out of the mempool without being mined no longer
reserves its nonce either: otherwise every new transaction is handed a nonce
above the chain's next one and is rejected as ahead of it forever.

The pipeline is deliberately dumb about ordering: it reads the chain's height
and the account nonce from the node, then hands out consecutive nonces for the
transactions it has not submitted for the current epoch window yet. Each
``(kind, epoch)`` pair is submitted at most once per window; when the window
moves on, the entry is dropped and its nonce (if the transaction never landed)
is handed out again. Re-submitting the same commitment after a restart is
harmless: the chain only rejects a *different* commitment for the same epoch.

One ordering is not arbitrary: the **reveal goes before the availability** of the
next roster, because the nonce sequence decides which of a seat's transactions a
builder sees first (``sccp.chain.mempool.select_transactions`` ranks a sender by
its queue head). A reveal that sits behind its own availability can only be mined
once a slot has paid for that availability, so a seat outside the epoch's focus
costs two of the epoch's five single-transaction blocks instead of one, and the
epoch a variant's turn passes to it loses the pair it was already paying for.
Signed the other way round, the reveal is the head, one slot completes the seat,
and the availability waits for the slot that is left over.

A window the chain has answered for good is skipped rather than asked about
again (see :data:`WINDOW_REFUSALS`). A miner that was re-registered in the
middle of an epoch it had never committed availability for used to re-POST the
same doomed reveal on every chain tick, one 400 every five seconds for the rest
of the epoch.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Protocol

from sccp.chain.state import State, epoch_of
from sccp.chain.tx import txid
from sccp.config import NetworkParams, get_network
from sccp.crypto.address import encode_address
from sccp.crypto.pq import HybridKeypair
from sccp.errors import EpochPipelineError, RelayError, WalletServiceError
from sccp.protocol.models import TimeoutClaim, Transaction, TxType
from sccp.wallet.service import WalletService

WINDOW_REFUSALS = (
    "committed no availability",
    "already committed different availability",
    "reveal nonce does not match the published commitment",
    "already revealed a different nonce",
    "is not matchable",
)
"""Node refusals no later tick in the same window can change.

An availability for epoch ``E`` has to be mined in a block of epoch
``E - availability_lead`` or earlier (``_validate_availability``), and the
network refuses a lead below two; this pipeline asks for a reveal of
``epoch + 1``, so every block that could still carry that commitment is already
mined by the time the question is asked. A reveal for ``E`` is likewise mineable
only before ``E`` begins. So each of these answers is final for the epoch, and
the ``(kind, epoch)`` pair is dropped instead of being re-POSTed on every chain
tick until the window closes -- which is what miner-1 did after the 2026-12-27
reset, one 400 every five seconds for the rest of an epoch it had never
committed availability for.

Anything outside this list is a live condition -- a nonce the node is still
carrying, a fee the operator can fix -- and is retried on the next tick.
"""


def is_window_refusal(message: str) -> bool:
    """Whether the node's refusal of a transaction is final for this window."""
    return any(reason in message for reason in WINDOW_REFUSALS)


class PipelineNode(Protocol):
    """The node calls the pipeline needs: tip height, account view, submission."""

    def status(self) -> Mapping[str, object]:
        """The node's ``/v1/status`` document."""

    def account(self, address: str) -> Mapping[str, object]:
        """The node's view of one account."""

    def submit_transaction(self, tx: Transaction) -> Mapping[str, object]:
        """Broadcast one signed transaction and return the node's receipt."""

    def transaction(self, digest: str) -> Mapping[str, object]:
        """The node's record for ``digest``: a block height or ``in_mempool``."""


@dataclass(frozen=True, slots=True)
class PipelineAction:
    """One availability or reveal transaction the pipeline submitted."""

    kind: str
    epoch: int
    nonce: int
    txid: str

    def describe(self) -> str:
        """A one-line summary for the miner's log."""
        return f"{self.kind} for epoch {self.epoch} (nonce {self.nonce}, {self.txid[:16]})"


@dataclass(frozen=True, slots=True)
class TimeoutClaimAction:
    """One timeout claim the pipeline submitted for a flagged match."""

    match_id: str
    nonce: int
    txid: str
    included: bool = False
    """True once the node reports the claim in a block, not just the mempool."""

    def describe(self) -> str:
        """A one-line summary for the miner's log."""
        place = "in a block" if self.included else "submitted"
        return f"timeout claim for {self.match_id} {place} (nonce {self.nonce}, {self.txid[:16]})"

    def as_dict(self) -> dict[str, object]:
        """The JSON view ``miner run --json`` reports."""
        return {
            "match_id": self.match_id,
            "nonce": self.nonce,
            "txid": self.txid,
            "included": self.included,
        }


@dataclass
class EpochPipeline:
    """Submit the availability, reveal and timeout-claim transactions a miner owns."""

    params: NetworkParams
    keypair: HybridKeypair
    node: PipelineNode
    nonce_secret: str | None = None
    max_games: int = 1
    _pending: dict[tuple[str, int], int] = field(default_factory=dict, init=False)
    _claims: dict[str, TimeoutClaimAction] = field(default_factory=dict, init=False)
    _refused: set[tuple[str, int]] = field(default_factory=set, init=False)
    """``(kind, epoch)`` pairs the chain has refused for good in this window."""

    def __post_init__(self) -> None:
        self.params = get_network(self.params)
        if self.max_games < 1:
            raise EpochPipelineError(f"max_games must be at least 1, not {self.max_games}")
        if self.nonce_secret is None:
            return
        try:
            secret = bytes.fromhex(self.nonce_secret)
        except ValueError:
            raise EpochPipelineError("the availability nonce secret is not hex") from None
        if len(secret) != 32:
            raise EpochPipelineError(
                f"the availability nonce secret must be 32 bytes, not {len(secret)}"
            )

    @property
    def address(self) -> str:
        """The miner address these transactions are signed with."""
        return encode_address(self.keypair.public_key_bytes, self.params)

    @property
    def pending(self) -> dict[tuple[str, int], int]:
        """``(kind, epoch) -> nonce`` for transactions not yet in a block."""
        return dict(self._pending)

    @property
    def claims(self) -> dict[str, TimeoutClaimAction]:
        """``match_id -> action`` for timeout claims this process submitted."""
        return dict(self._claims)

    def step(self) -> tuple[PipelineAction, ...]:
        """Submit whatever the chain's current epoch still lets the miner commit.

        Returns the transactions submitted by this call, which is empty when the
        miner has no availability secret or both windows are covered. Raises
        :class:`EpochPipelineError` when the miner cannot be matchable at all
        (unregistered, or the node rejected a transaction). A rejection the
        chain cannot revisit this epoch (:data:`WINDOW_REFUSALS`) is raised once
        and the window is skipped until the chain moves on; the pair's other
        transaction is still submitted first, so a refused reveal never costs the
        seat the availability it came to commit.
        """
        if self.nonce_secret is None:
            return ()
        status = self.node.status()
        height = _int_field(status, "height", where="/v1/status")
        account = self.node.account(self.address)
        chain_nonce = _int_field(account, "nonce", where=f"/v1/accounts/{self.address}")
        public_key = account.get("public_key")

        epoch = epoch_of(height + 1, self.params)
        availability_epoch = epoch + self.params.availability_lead
        reveal_epoch = epoch + 1
        if not isinstance(public_key, str) or not public_key:
            raise EpochPipelineError(
                f"{self.address} is not registered on {self.params.network_id}; "
                "register it before mining"
            )

        self._forget_stale_claims(chain_nonce)
        desired = (
            (TxType.REVEAL.value, reveal_epoch),
            (TxType.AVAILABILITY.value, availability_epoch),
        )
        self._forget(keep=desired)
        submitted: list[PipelineAction] = []
        refused: str | None = None
        for kind, target in desired:
            if (kind, target) in self._pending or (kind, target) in self._refused:
                continue
            nonce = self._next_nonce(chain_nonce)
            tx = self._build(kind, height, nonce)
            landed = tx.payload.get("epoch")
            if landed != target:
                raise EpochPipelineError(
                    f"the {kind} transaction targets epoch {landed}, not {target}"
                )
            try:
                document = self.node.submit_transaction(tx)
            except RelayError as exc:
                if not is_window_refusal(str(exc)):
                    raise EpochPipelineError(f"the node rejected the {kind}: {exc}") from exc
                # Final for this epoch: the window cannot gain what the chain
                # says is missing. Report it once, remember it, and keep going
                # -- the pair's other transaction is not at fault and must not
                # lose a chain tick to this one.
                self._refused.add((kind, target))
                refused = refused or f"the node rejected the {kind}: {exc}"
                continue
            digest = document.get("txid")
            self._pending[(kind, target)] = nonce
            submitted.append(
                PipelineAction(
                    kind=kind,
                    epoch=target,
                    nonce=nonce,
                    txid=digest if isinstance(digest, str) else txid(tx),
                )
            )
        if refused is not None:
            raise EpochPipelineError(refused)
        return tuple(submitted)

    def submit_timeout_claim(self, claim: TimeoutClaim) -> TimeoutClaimAction:
        """Submit (or re-check) a winner's ``timeout_claim``.

        A claim already submitted for this match is returned unchanged while the
        node reports it in the mempool, and marked ``included`` once it is in a
        block. If the node no longer knows the transaction, the claim is rebuilt
        against the current nonce sequence, so a dropped claim is retried instead
        of being lost.
        """
        if claim.network != self.params.network_id:
            raise EpochPipelineError(
                f"the timeout claim is for {claim.network!r}, "
                f"this miner is on {self.params.network_id!r}"
            )
        existing = self._claims.get(claim.match_id)
        if existing is not None:
            state = self._claim_status(existing.txid)
            if state == "included":
                action = replace(existing, included=True)
                self._claims[claim.match_id] = action
                return action
            if state == "pending":
                return existing
            # The node forgot the transaction (or never accepted it): rebuild it
            # with a nonce that is still free.
            self._claims.pop(claim.match_id, None)

        status = self.node.status()
        height = _int_field(status, "height", where="/v1/status")
        account = self.node.account(self.address)
        chain_nonce = _int_field(account, "nonce", where=f"/v1/accounts/{self.address}")
        self._forget_stale_claims(chain_nonce)
        nonce_floor = chain_nonce
        for _attempt in range(3):
            nonce = self._next_nonce(nonce_floor)
            try:
                service = WalletService.from_account_view(
                    self.params,
                    account,
                    height=height,
                    source="the node's account view",
                )
                service.state.ensure(self.address).nonce = nonce
                tx = service.build_timeout_claim(self.keypair, claim)
            except WalletServiceError as exc:
                raise EpochPipelineError(f"cannot build the timeout claim: {exc}") from exc
            try:
                document = self.node.submit_transaction(tx)
            except RelayError as exc:
                message = str(exc)
                if "already in the mempool" in message:
                    # A retry after a lost HTTP response: the same signed claim
                    # is already pending, which is exactly the desired outcome.
                    document = {"txid": txid(tx)}
                elif "pending transaction with nonce" in message:
                    # A transaction this process did not build (for example one
                    # left by an earlier run) owns that nonce. Try the next one.
                    nonce_floor = nonce + 1
                    continue
                else:
                    raise EpochPipelineError(f"the node rejected the timeout claim: {exc}") from exc
            digest = document.get("txid")
            action = TimeoutClaimAction(
                match_id=claim.match_id,
                nonce=nonce,
                txid=digest if isinstance(digest, str) else txid(tx),
            )
            self._claims[claim.match_id] = action
            return action
        raise EpochPipelineError(
            f"could not find a free nonce for the timeout claim on {claim.match_id}; "
            "another process may be using this key"
        )

    # -- internals -----------------------------------------------------------

    def _claim_status(self, digest: str) -> str:
        """Whether the node reports ``digest`` as ``included``, pending or unknown."""
        lookup = getattr(self.node, "transaction", None)
        if lookup is None:
            return "pending"
        try:
            record = lookup(digest)
        except RelayError as exc:
            message = str(exc)
            if "404" in message or "unknown transaction" in message.lower():
                return "unknown"
            raise EpochPipelineError(f"cannot check timeout claim {digest}: {exc}") from exc
        height = record.get("height")
        if isinstance(height, int) and not isinstance(height, bool):
            return "included"
        if record.get("in_mempool") is True:
            return "pending"
        return "pending"

    def _forget_stale_claims(self, chain_nonce: int) -> None:
        """Drop remembered claims the node no longer has pending or in a block.

        A claim admitted to the mempool can disappear without being mined: a
        block reset drops it when the transaction carrying its nonce before it
        expired. Remembering that claim's nonce as reserved then hands out only
        nonces above the gap, and the node refuses each one as ahead of the
        chain forever -- the account can never submit availability again. A
        claim behind the chain nonce already consumes nothing and one the node
        reports in a block is marked included so it stops reserving too.
        """
        for match_id, action in list(self._claims.items()):
            if action.included or action.nonce < chain_nonce:
                continue
            try:
                status = self._claim_status(action.txid)
            except EpochPipelineError:
                # A lookup the node could not answer must not block availability
                # submission; the next tick retries the reconciliation.
                continue
            if status == "unknown":
                self._claims.pop(match_id, None)
            elif status == "included":
                self._claims[match_id] = replace(action, included=True)

    def _forget(self, keep: tuple[tuple[str, int], ...]) -> None:
        """Drop transactions whose epoch window has closed.

        An entry outlives its confirmation on purpose: its nonce falls behind the
        chain's, so :meth:`_next_nonce` ignores it, but forgetting it while the
        window is still open would resubmit the same availability every tick.
        A refused pair is forgotten the same way: it only exists to keep the
        rest of *this* window quiet, and the next epoch's pair is a new attempt.
        """
        for key in list(self._pending):
            if key not in keep:
                self._pending.pop(key, None)
        for refused in list(self._refused):
            if refused not in keep:
                self._refused.discard(refused)

    def _next_nonce(self, chain_nonce: int) -> int:
        """The lowest nonce neither the chain nor a pending transaction has taken."""
        return max(
            [
                chain_nonce,
                *(nonce + 1 for nonce in self._pending.values()),
                *(action.nonce + 1 for action in self._claims.values() if not action.included),
            ]
        )

    def _build(self, kind: str, height: int, nonce: int) -> Transaction:
        """Build ``kind`` against a one-account view of the tip at ``height``."""
        secret = self.nonce_secret
        if secret is None:  # pragma: no cover - step() returns before this
            raise EpochPipelineError("availability transactions need a nonce secret")
        state = State(params=self.params, height=height)
        state.ensure(self.address).nonce = nonce
        service = WalletService(self.params, state)
        if kind == TxType.AVAILABILITY.value:
            return service.build_availability(
                self.keypair,
                nonce_secret=secret,
                max_games=self.max_games,
            )
        return service.build_reveal(self.keypair, secret)


def _int_field(document: Mapping[str, object], key: str, *, where: str) -> int:
    """Read a non-negative integer field, or raise."""
    value = document.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise EpochPipelineError(f"{where} did not return a usable {key!r}: {value!r}")
    return value


__all__ = [
    "WINDOW_REFUSALS",
    "EpochPipeline",
    "PipelineAction",
    "PipelineNode",
    "TimeoutClaimAction",
    "is_window_refusal",
]
