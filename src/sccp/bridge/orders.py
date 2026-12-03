"""The off-consensus ETH/ZQWX order book.

An order is a maker's signed promise to sell ZQWX for ETH; a take is a taker's
signed announcement that the ETH leg is locked; a cancel is the maker's signed
withdrawal of an order no one has taken. None is consensus state: the book holds
no funds and can be mirrored, and losing it only costs a re-post. The signature is
the same hybrid scheme and canonical domain hash the ledger uses, so an order
cannot be forged or redirected to another beneficiary, and no one but the maker
can withdraw one.

The node keeps the book in memory. Expiry is evaluated against the injected
clock, which keeps tests deterministic and means an operator never has to trust
a browser clock for admission.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final, Literal

from pydantic import Field

from sccp.bridge.config import ADDRESS_PATTERN
from sccp.config import NetworkParams, get_network
from sccp.crypto.address import encode_address, validate_address
from sccp.crypto.pq import (
    HYBRID_PUBLIC_KEY_SIZE,
    HybridKeypair,
    hybrid_sign,
    hybrid_verify,
    is_hybrid_public_key_hex,
)
from sccp.errors import ProtocolError
from sccp.protocol.models import ProtocolModel
from sccp.serialization import Domain, domain_hex

DIGEST = re.compile(r"^[0-9a-f]{64}$")
WEI = re.compile(r"^[1-9][0-9]*$")
TX_HASH = re.compile(r"^0x[0-9a-fA-F]{64}$")
MAX_ORDERS: Final = 1_000
MAX_ORDERS_PER_MAKER: Final = 10
MAX_TAKES: Final = 100
MAX_TAKES_PER_TAKER: Final = 3
"""How many pending takes one taker may hold across the whole book.

A take is a free signature that blocks its order: while it sits here the maker
cannot withdraw, and no one else may fill. That is the one lever a taker has over
a maker who never asked for anything, so it is capped rather than left to the
global ``MAX_TAKES``. Three is enough to work several orders at once -- a taker
typically has one ETH lock out at a time -- and small enough that the grief costs
the attacker its own three slots before the maker has to do anything.
"""
MAX_ETH_TIMELOCK: Final = 7 * 24 * 60 * 60
"""Longest ETH leg a take may name, in seconds (seven days).

The SCCP leg is derived from the ETH one, so an unbounded ``eth_timelock`` is an
unbounded ZQWX lock for the maker. One week covers the slowest confirmation
policy the bridge offers with room for an operator to notice; a bridge order is
not a ten-year instrument. Both sides of the book use this constant, so a maker
and a taker agree on it without negotiating.
"""


class OrderError(ProtocolError):
    """A malformed, unauthenticated or stale bridge order."""


class OrderBody(ProtocolModel):
    """The signed part of a sell-ZQWX order."""

    network: str
    maker_sccp: str
    maker_eth: str
    give_asset: Literal["ZQWX"] = "ZQWX"
    give_amount: int
    want_asset: Literal["ETH"] = "ETH"
    want_amount: str = Field(min_length=1, max_length=78)
    """Wei as a decimal string: 18 decimals exceed JavaScript's safe integer range."""
    min_sccp_timelock: int
    expiry: int
    nonce: int


class Order(OrderBody):
    """A signed order. ``public_key`` stays outside the body but inside the wire."""

    public_key: str
    signature: str

    def body(self) -> dict[str, object]:
        """The canonical object :func:`order_id` hashes."""
        return self.model_dump(mode="json", exclude={"public_key", "signature"})


class TakeBody(ProtocolModel):
    """The signed part of a taker's announcement that the ETH leg is locked."""

    network: str
    order_id: str
    taker_sccp: str
    taker_eth: str
    hashlock: str
    eth_timelock: int
    sccp_timelock_height: int
    eth_tx_hash: str
    nonce: int


class Take(TakeBody):
    """A signed take. One order is whole-order and therefore takes one taker."""

    public_key: str
    signature: str

    def body(self) -> dict[str, object]:
        """The canonical object :func:`take_id` hashes."""
        return self.model_dump(mode="json", exclude={"public_key", "signature"})


class CancelBody(ProtocolModel):
    """The signed part of a maker's withdrawal of an open order.

    A cancel is a statement about one order and nothing else, so its body is
    fully determined by the order id and the maker: a maker has exactly one
    cancel per order. That determinism is deliberate -- it lets the gossip cache
    deduplicate a relayed cancel by its own id, and it makes the operation
    idempotent, because applying a cancel twice is applying it once.
    """

    network: str
    order_id: str
    maker_sccp: str


class Cancel(CancelBody):
    """A signed cancel. The maker's hybrid key is the authority to withdraw."""

    public_key: str
    signature: str

    def body(self) -> dict[str, object]:
        """The canonical object :func:`cancel_id` hashes."""
        return self.model_dump(mode="json", exclude={"public_key", "signature"})


class WithdrawOutcome(StrEnum):
    """What one cancel did to one node's book."""

    REMOVED = "removed"
    """The order was here and is gone."""
    UNKNOWN = "unknown"
    """This node never held the order, or had already dropped it."""
    TAKEN = "taken"
    """A take is attached, so the order is past withdrawing."""


def _require_eth_address(value: str, label: str) -> None:
    if not ADDRESS_PATTERN.fullmatch(value):
        raise OrderError(f"{label} must be a 0x-prefixed 20-byte address")
    if int(value, 16) == 0:
        raise OrderError(f"{label} must not be the zero address")


def _order_body_dump(order: OrderBody) -> dict[str, object]:
    data = order.model_dump(mode="json")
    data.pop("public_key", None)
    data.pop("signature", None)
    return data


def _take_body_dump(take: TakeBody) -> dict[str, object]:
    data = take.model_dump(mode="json")
    data.pop("public_key", None)
    data.pop("signature", None)
    return data


def order_id(order: OrderBody) -> str:
    """``H("sccp/v1/order", body)``; the public name of one order."""
    return domain_hex(Domain.ORDER, _order_body_dump(order))


def take_id(take: TakeBody) -> str:
    """``H("sccp/v1/take", body)``; the public name of one take."""
    return domain_hex(Domain.TAKE, _take_body_dump(take))


def cancel_id(cancel: CancelBody) -> str:
    """``H("sccp/v1/order-cancel", {network, order_id, maker_sccp})``."""
    return domain_hex(
        Domain.ORDER_CANCEL,
        {
            "network": cancel.network,
            "order_id": cancel.order_id,
            "maker_sccp": cancel.maker_sccp,
        },
    )


def sccp_timelock_height(
    current_height: int,
    eth_timelock: int,
    now: int,
    target_block_seconds: int,
    margin: int,
    minimum: int,
) -> int:
    """The SCCP height a taker may name for an ETH lock that expires at ``eth_timelock``.

    The SCCP leg must expire before the ETH leg by ``margin`` blocks, so the
    maker still has time to claim ETH after a last-moment ZQWX claim. The same
    rule is implemented in the browser and enforced again by the node.
    """
    if target_block_seconds <= 0:
        raise OrderError("target_block_seconds must be positive")
    if margin < 0:
        raise OrderError("sccp_margin must be non-negative")
    blocks_until_eth = max(0, (eth_timelock - now) // target_block_seconds)
    safe_blocks = blocks_until_eth - margin
    if safe_blocks < 1:
        raise OrderError(
            f"the ETH timelock is too short for {margin} SCCP blocks of margin; "
            "choose a longer lock"
        )
    height = current_height + safe_blocks
    if height < minimum:
        raise OrderError(
            f"the order asks for SCCP height {minimum}, "
            f"but this ETH timelock is only safe up to {height}"
        )
    return height


def sign_order(
    keypair: HybridKeypair,
    params: NetworkParams,
    *,
    maker_eth: str,
    give_amount: int,
    want_amount: str,
    min_sccp_timelock: int,
    expiry: int,
    nonce: int,
) -> Order:
    """Build and sign a sell-ZQWX order with ``keypair``."""
    maker = encode_address(keypair.public_key_bytes, params)
    body = OrderBody(
        network=params.network_id,
        maker_sccp=maker,
        maker_eth=maker_eth,
        give_amount=give_amount,
        want_amount=want_amount,
        min_sccp_timelock=min_sccp_timelock,
        expiry=expiry,
        nonce=nonce,
    )
    digest = order_id(body)
    return Order(
        **body.model_dump(mode="json"),
        public_key=keypair.public_key_hex,
        signature=hybrid_sign(keypair, bytes.fromhex(digest)).hex(),
    )


def sign_take(
    keypair: HybridKeypair,
    params: NetworkParams,
    *,
    order: str,
    taker_eth: str,
    hashlock: str,
    eth_timelock: int,
    sccp_timelock_height: int,
    eth_tx_hash: str,
    nonce: int,
) -> Take:
    """Build and sign a take for ``order`` after the ETH leg is locked."""
    taker = encode_address(keypair.public_key_bytes, params)
    body = TakeBody(
        network=params.network_id,
        order_id=order,
        taker_sccp=taker,
        taker_eth=taker_eth,
        hashlock=hashlock,
        eth_timelock=eth_timelock,
        sccp_timelock_height=sccp_timelock_height,
        eth_tx_hash=eth_tx_hash,
        nonce=nonce,
    )
    digest = take_id(body)
    return Take(
        **body.model_dump(mode="json"),
        public_key=keypair.public_key_hex,
        signature=hybrid_sign(keypair, bytes.fromhex(digest)).hex(),
    )


def sign_cancel(keypair: HybridKeypair, params: NetworkParams, *, order: str) -> Cancel:
    """Build and sign a withdraw of ``order`` with the maker's key."""
    maker = encode_address(keypair.public_key_bytes, params)
    body = CancelBody(network=params.network_id, order_id=order, maker_sccp=maker)
    digest = cancel_id(body)
    return Cancel(
        **body.model_dump(mode="json"),
        public_key=keypair.public_key_hex,
        signature=hybrid_sign(keypair, bytes.fromhex(digest)).hex(),
    )


def _require_key_and_signature(
    public_key: str,
    signature: str,
    address: str,
    digest: str,
    params: NetworkParams,
    label: str,
) -> None:
    """Check that ``signature`` is the hybrid key behind ``address`` over ``digest``."""
    if not is_hybrid_public_key_hex(public_key):
        raise OrderError(f"{label} public_key must be a {HYBRID_PUBLIC_KEY_SIZE}-byte hybrid key")
    try:
        raw_key = bytes.fromhex(public_key)
        raw_signature = bytes.fromhex(signature)
    except ValueError:
        raise OrderError(f"{label} key or signature is not hex") from None
    if encode_address(raw_key, params) != address:
        raise OrderError(f"{label} public_key does not derive maker_sccp")
    if not hybrid_verify(raw_key, bytes.fromhex(digest), raw_signature):
        raise OrderError(f"{label} signature does not cover its canonical body")


def verify_order(order: Order, params: NetworkParams, now: int) -> str:
    """Validate and return the order id, or raise :class:`OrderError`."""
    params = get_network(params)
    if order.network != params.network_id:
        raise OrderError(f"order is for {order.network!r}, this node is {params.network_id!r}")
    if not validate_address(order.maker_sccp, params):
        raise OrderError("maker_sccp is not an address on this network")
    _require_eth_address(order.maker_eth, "maker_eth")
    if order.give_amount <= 0:
        raise OrderError("order amounts must be positive")
    if not WEI.fullmatch(order.want_amount):
        raise OrderError("want_amount must be a positive decimal string of wei")
    if order.expiry <= now:
        raise OrderError("order has expired")
    if order.min_sccp_timelock < 0 or order.nonce < 0:
        raise OrderError("order timelock and nonce must be non-negative")
    digest = order_id(order)
    _require_key_and_signature(
        order.public_key, order.signature, order.maker_sccp, digest, params, "order"
    )
    return digest


def verify_take(take: Take, params: NetworkParams, now: int) -> str:
    """Validate and return the take id, or raise :class:`OrderError`."""
    params = get_network(params)
    if take.network != params.network_id:
        raise OrderError(f"take is for {take.network!r}, this node is {params.network_id!r}")
    if not validate_address(take.taker_sccp, params):
        raise OrderError("taker_sccp is not an address on this network")
    _require_eth_address(take.taker_eth, "taker_eth")
    if not DIGEST.fullmatch(take.order_id) or not DIGEST.fullmatch(take.hashlock):
        raise OrderError("take order_id and hashlock must be 32-byte lowercase hex")
    if not TX_HASH.fullmatch(take.eth_tx_hash):
        raise OrderError("take eth_tx_hash must be a 0x-prefixed 32-byte hash")
    if take.eth_timelock <= now:
        raise OrderError("take eth_timelock is already in the past")
    if take.eth_timelock > now + MAX_ETH_TIMELOCK:
        raise OrderError(
            f"take eth_timelock {take.eth_timelock} is more than {MAX_ETH_TIMELOCK} seconds "
            f"away; the latest this book accepts is {now + MAX_ETH_TIMELOCK}"
        )
    if take.sccp_timelock_height < 0 or take.nonce < 0:
        raise OrderError("take height and nonce must be non-negative")
    digest = take_id(take)
    _require_key_and_signature(
        take.public_key, take.signature, take.taker_sccp, digest, params, "take"
    )
    return digest


def verify_cancel(cancel: Cancel, params: NetworkParams) -> str:
    """Validate a cancel's own fields and signature; return its id.

    This checks nothing about the *order*: a cancel is verified on its own so a
    node can relay one for an order it does not hold. Whether the named order is
    here, and whether its maker is the signer, is :meth:`OrderBook.withdraw`'s
    business.
    """
    params = get_network(params)
    if cancel.network != params.network_id:
        raise OrderError(f"cancel is for {cancel.network!r}, this node is {params.network_id!r}")
    if not DIGEST.fullmatch(cancel.order_id):
        raise OrderError("cancel order_id must be 32-byte lowercase hex")
    if not validate_address(cancel.maker_sccp, params):
        raise OrderError("maker_sccp is not an address on this network")
    digest = cancel_id(cancel)
    _require_key_and_signature(
        cancel.public_key, cancel.signature, cancel.maker_sccp, digest, params, "cancel"
    )
    return digest


@dataclass(slots=True)
class OrderBook:
    """One node's in-memory order book and take announcements.

    The book is shared mutable state: FastAPI runs sync routes on worker threads,
    and :meth:`sccp.node.service.NodeService.submit_take` awaits an Ethereum RPC
    round trip between reading the order and recording the take. Every public
    method therefore takes ``_lock``, so a check-then-insert is never interleaved
    -- two takes on one order would otherwise both see it untaken and both be
    admitted, which spends the maker's ZQWX twice. The lock is re-entrant because
    these methods call each other.

    It guards this node's copy only. The book is off-consensus and every node has
    its own, so it is a convenience, never an authority: a maker's ZQWX is
    protected by the HTLC on chain, not by admission here.
    """

    orders: dict[str, Order] = field(default_factory=dict)
    takes: dict[str, Take] = field(default_factory=dict)
    """``take_id -> Take``; each take names its order, and an order takes one."""
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)

    def _prune(self, now: int) -> None:
        """Drop lapsed takes and expired orders. The caller holds the lock.

        A take lapses with its ETH leg: ``eth_timelock`` is a wall-clock second
        on the other chain, so once it passes the taker can refund that ETH and
        there is nothing left to settle. Keeping the record would pin the order
        -- :meth:`withdraw` reports ``TAKEN`` and :meth:`take` reports "already
        has a taker" -- so one signature would grief a maker for up to the
        week-long ``MAX_ETH_TIMELOCK``. Expiring it here lets the maker's next
        cancel, and the next taker's attempt, succeed as soon as the lock lapses.

        That is safe because the SCCP leg always expires ``sccp_margin`` blocks
        before the ETH leg, so by the ETH expiry the ZQWX side can no longer be
        claimed either: the swap is over, not merely stuck.

        An order past its advertising window is kept while it still has a live
        take. Deleting it then would make the maker's own order disappear
        mid-swap, and a fresh taker is rejected anyway because :meth:`take`
        checks for a take before admission.
        """
        for digest, take in list(self.takes.items()):
            if take.eth_timelock <= now:
                del self.takes[digest]
        for digest, order in list(self.orders.items()):
            if order.expiry > now:
                continue
            if any(take.order_id == digest for take in self.takes.values()):
                continue
            del self.orders[digest]

    def retire_swaps(self, *, claimed: Iterable[str] = (), refunded: Iterable[str] = ()) -> int:
        """Forget takes whose hash lock closed on chain; return how many.

        A take is the record that blocks its order, and by default it lives until
        the ETH leg lapses. That is the wrong lifetime once the SCCP side has
        settled: the swap is over, so the maker should be able to re-post or
        withdraw immediately instead of waiting out a week. The node calls this
        with the hash locks a block closed, ``claimed`` for a fill and
        ``refunded`` for a window that passed unused.

        A claimed order is dropped with its take, because its ZQWX has been sold
        and a second taker must not find it listed. A refunded one keeps the
        order: the maker got the ZQWX back and the terms are still theirs to
        honour, so only the take that blocked it goes.
        """
        filled = set(claimed)
        closed = filled | set(refunded)
        if not closed:
            return 0
        retired = 0
        with self._lock:
            for digest, take in list(self.takes.items()):
                if take.hashlock not in closed:
                    continue
                del self.takes[digest]
                retired += 1
                if take.hashlock in filled:
                    self.orders.pop(take.order_id, None)
        return retired

    def add(self, order: Order, params: NetworkParams, now: int) -> str:
        """Admit a signed order, returning its id."""
        digest = verify_order(order, params, now)
        with self._lock:
            self._prune(now)
            if digest in self.orders:
                return digest
            if len(self.orders) >= MAX_ORDERS:
                raise OrderError("the order book is full")
            mine = sum(
                1
                for candidate in self.orders.values()
                if candidate.maker_sccp == order.maker_sccp and candidate.expiry > now
            )
            if mine >= MAX_ORDERS_PER_MAKER:
                raise OrderError(
                    f"{order.maker_sccp} already has {MAX_ORDERS_PER_MAKER} open orders"
                )
            self.orders[digest] = order
            return digest

    def get(self, digest: str, now: int) -> Order | None:
        """One order by id, or ``None`` after expiry."""
        with self._lock:
            self._prune(now)
            return self.orders.get(digest)

    def list(
        self,
        now: int,
        *,
        maker_sccp: str | None = None,
        give_asset: str | None = None,
        want_asset: str | None = None,
    ) -> tuple[tuple[str, Order], ...]:
        """Open orders, best-priced ZQWX first and then oldest first."""
        with self._lock:
            self._prune(now)
            rows = [
                (digest, order)
                for digest, order in self.orders.items()
                if (maker_sccp is None or order.maker_sccp == maker_sccp)
                and (give_asset is None or order.give_asset == give_asset)
                and (want_asset is None or order.want_asset == want_asset)
            ]
        rows.sort(
            key=lambda row: (
                int(row[1].want_amount) / row[1].give_amount,
                row[1].expiry,
                row[0],
            )
        )
        return tuple(rows)

    def take_for(self, digest: str) -> Take | None:
        """The single take attached to an order, if any."""
        with self._lock:
            for take in self.takes.values():
                if take.order_id == digest:
                    return take
            return None

    def withdraw(self, cancel: Cancel, params: NetworkParams, now: int) -> WithdrawOutcome:
        """Apply a maker's signed cancel and report what it did to this book.

        Only the maker can withdraw an order, and only while it is untaken. A
        take is a public promise that the taker has already locked ETH against
        the order, so dropping the order then would strand that capital with
        nothing pointing at it -- the maker would be paid in ETH and could walk
        away from the ZQWX leg. A taken order therefore leaves the book when its
        take does: the SCCP leg closing retires the take
        (:meth:`retire_swaps`), and the ETH leg lapsing expires it
        (:meth:`_prune`). Either way the maker's next cancel succeeds.

        A cancel for an order this node does not hold is not an error: a node may
        never have seen the order, or may have pruned it, and relaying must stay
        safe.
        """
        verify_cancel(cancel, params)
        with self._lock:
            self._prune(now)
            order = self.orders.get(cancel.order_id)
            if order is None:
                return WithdrawOutcome.UNKNOWN
            if order.maker_sccp != cancel.maker_sccp:
                raise OrderError("a cancel must be signed by the order's maker")
            if self.take_for(cancel.order_id) is not None:
                return WithdrawOutcome.TAKEN
            del self.orders[cancel.order_id]
            return WithdrawOutcome.REMOVED

    def take(self, take: Take, params: NetworkParams, now: int) -> str:
        """Admit a signed take after checking it against the live order."""
        digest = verify_take(take, params, now)
        with self._lock:
            self._prune(now)
            order = self.orders.get(take.order_id)
            if order is None:
                raise OrderError(f"unknown or expired order {take.order_id}")
            if self.take_for(take.order_id) is not None:
                raise OrderError("that order already has a taker")
            if take.sccp_timelock_height < order.min_sccp_timelock:
                raise OrderError(
                    f"the SCCP timelock {take.sccp_timelock_height} is below the order's "
                    f"minimum {order.min_sccp_timelock}"
                )
            if len(self.takes) >= MAX_TAKES:
                raise OrderError("too many takes are pending")
            mine = sum(1 for held in self.takes.values() if held.taker_sccp == take.taker_sccp)
            if mine >= MAX_TAKES_PER_TAKER:
                raise OrderError(
                    f"{take.taker_sccp} already holds {MAX_TAKES_PER_TAKER} pending takes"
                )
            self.takes[digest] = take
            return digest
