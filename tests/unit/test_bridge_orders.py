"""The off-consensus signed order book behind the bridge UI."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from sccp.bridge.eth import EthBridgeError
from sccp.bridge.orders import (
    MAX_ETH_TIMELOCK,
    MAX_TAKES_PER_TAKER,
    OrderBook,
    OrderError,
    WithdrawOutcome,
    order_id,
    sccp_timelock_height,
    sign_cancel,
    sign_order,
    sign_take,
    take_id,
    verify_order,
    verify_take,
)
from sccp.chain.mempool import Mempool
from sccp.chain.state import HtlcStatus
from sccp.config import DEVNET
from sccp.crypto.address import encode_address
from sccp.crypto.pq import HybridKeypair, hybrid_keypair_from_seed
from sccp.errors import ProtocolError
from sccp.node.app import create_app
from sccp.node.miner import NodeMiner
from sccp.node.service import NodeService
from sccp.serialization import Domain, domain_hex
from sccp.transport import client_for
from sccp.wallet.service import WalletService

COINS = 100_000_000
NOW = 1_700_000_000
ETH = "0x" + "12" * 20
TAKER_ETH = "0x" + "34" * 20
HASHLOCK = "ab" * 32
TX_HASH = "0x" + "56" * 32


def _key(seed: int) -> HybridKeypair:
    return hybrid_keypair_from_seed(bytes([seed]) * 32)


ALICE = _key(1)
BOB = _key(2)
CAROL = _key(3)


def _order(
    *,
    keypair: HybridKeypair = ALICE,
    give: int = 10 * COINS,
    want: str = str(5 * 10**15),
    min_timelock: int = 50,
    expiry: int = NOW + 1_000,
    nonce: int = 0,
):
    return sign_order(
        keypair,
        DEVNET,
        maker_eth=ETH,
        give_amount=give,
        want_amount=want,
        min_sccp_timelock=min_timelock,
        expiry=expiry,
        nonce=nonce,
    )


def _take(
    order: str,
    *,
    keypair: HybridKeypair = BOB,
    height: int = 60,
    nonce: int = 0,
    hashlock: str = HASHLOCK,
    eth_timelock: int = NOW + 3_600,
):
    return sign_take(
        keypair,
        DEVNET,
        order=order,
        taker_eth=TAKER_ETH,
        hashlock=hashlock,
        eth_timelock=eth_timelock,
        sccp_timelock_height=height,
        eth_tx_hash=TX_HASH,
        nonce=nonce,
    )


def test_an_order_is_signed_over_its_canonical_body() -> None:
    order = _order()
    digest = order_id(order)
    assert digest == domain_hex(Domain.ORDER, order.body())
    assert order.maker_sccp == encode_address(ALICE.public_key_bytes, DEVNET)
    assert verify_order(order, DEVNET, NOW) == digest


def test_the_book_admits_lists_and_returns_an_order() -> None:
    book = OrderBook()
    order = _order()
    digest = book.add(order, DEVNET, NOW)
    assert book.get(digest, NOW) == order
    rows = book.list(NOW)
    assert [row[0] for row in rows] == [digest]
    assert book.list(NOW, maker_sccp="sccpt1nope") == ()
    assert book.list(NOW, give_asset="ETH") == ()


def test_a_tampered_order_is_rejected() -> None:
    order = _order()
    tampered = order.model_copy(update={"give_amount": order.give_amount + 1})
    with pytest.raises(OrderError, match="signature"):
        OrderBook().add(tampered, DEVNET, NOW)


def test_an_expired_order_is_not_admitted() -> None:
    with pytest.raises(OrderError, match="expired"):
        OrderBook().add(_order(expiry=NOW), DEVNET, NOW)


def test_a_take_attaches_once_and_must_respect_the_minimum_timelock() -> None:
    book = OrderBook()
    digest = book.add(_order(), DEVNET, NOW)
    low = _take(digest, height=49)
    with pytest.raises(OrderError, match="below the order's minimum"):
        book.take(low, DEVNET, NOW)

    take = _take(digest)
    admitted = book.take(take, DEVNET, NOW)
    assert admitted == take_id(take)
    assert book.take_for(digest) == take

    with pytest.raises(OrderError, match="already has a taker"):
        book.take(_take(digest, nonce=1), DEVNET, NOW)


def test_an_expired_order_with_a_take_stays_readable() -> None:
    book = OrderBook()
    digest = book.add(_order(expiry=NOW + 10), DEVNET, NOW)
    book.take(_take(digest), DEVNET, NOW)
    assert book.get(digest, NOW + 20) is not None
    assert book.take_for(digest) is not None
    assert book.list(NOW + 20)[0][0] == digest


def test_a_take_lapses_with_its_eth_leg_and_frees_the_order() -> None:
    """A lapsed ETH lock must not pin the maker's order (audit H-02).

    A take is a free signature while its ETH leg is live, so a taker could park
    one on an order and block the maker's withdraw -- and every other taker --
    for as long as the leg lasts. The leg is bounded by ``MAX_ETH_TIMELOCK``, so
    the pin is expired with it: the ZQWX side always closes first, which means
    by the ETH expiry there is nothing left to settle either way.
    """
    book = OrderBook()
    digest = book.add(_order(expiry=NOW + 10_000), DEVNET, NOW)
    book.take(_take(digest, eth_timelock=NOW + 100), DEVNET, NOW)
    cancel = sign_cancel(ALICE, DEVNET, order=digest)

    # While the ETH leg is live the order is spoken for, and the maker knows it.
    assert book.take_for(digest) is not None
    assert book.withdraw(cancel, DEVNET, NOW + 99) is WithdrawOutcome.TAKEN

    # One second past the lapse the take is gone and the maker's cancel lands.
    assert book.withdraw(cancel, DEVNET, NOW + 100) is WithdrawOutcome.REMOVED
    assert book.take_for(digest) is None
    assert book.get(digest, NOW + 100) is None


def test_one_taker_cannot_hold_the_whole_book_hostage() -> None:
    """The take cap is per taker as well as global (audit H-02).

    ``MAX_TAKES`` bounds the book; nothing bounded how much of it a single key
    could occupy, so one taker could still take every order it could find and
    sit on them. The per-taker cap is small enough that the grief costs the
    attacker its own slots first, and it leaves other takers free to fill.
    """
    book = OrderBook()
    digests = [
        book.add(_order(nonce=index), DEVNET, NOW) for index in range(MAX_TAKES_PER_TAKER + 1)
    ]

    for index in range(MAX_TAKES_PER_TAKER):
        book.take(_take(digests[index], nonce=index), DEVNET, NOW)
    with pytest.raises(OrderError, match="already holds"):
        book.take(_take(digests[MAX_TAKES_PER_TAKER], nonce=9), DEVNET, NOW)

    # The cap is about the taker, not the order: a different key still fills.
    spare = _take(digests[MAX_TAKES_PER_TAKER], keypair=CAROL)
    assert book.take(spare, DEVNET, NOW) == take_id(spare)


def test_a_closed_htlc_retires_the_take_and_a_fill_retires_the_order() -> None:
    """The SCCP leg closing is the end of the swap, so the book says so (H-02).

    Waiting for the ETH leg to lapse would keep a settled order listed for up to
    a week. ``retire_swaps`` is keyed on the hash lock the chain closed, which is
    consensus: a fill drops the order (its ZQWX is sold) while a refund keeps it
    (the maker got the ZQWX back and may still honour the terms).
    """
    book = OrderBook()
    digest = book.add(_order(expiry=NOW + 10_000), DEVNET, NOW)
    book.take(_take(digest), DEVNET, NOW)
    # A second order, taken under a different hash lock, is not this block's
    # business: retirement is keyed on the lock the chain closed.
    other = book.add(_order(nonce=1, expiry=NOW + 10_000), DEVNET, NOW)
    other_lock = "cd" * 32
    book.take(_take(other, hashlock=other_lock, nonce=2), DEVNET, NOW)

    # A refund returns the order to the book, without the take that blocked it.
    assert book.retire_swaps(refunded={HASHLOCK}) == 1
    assert book.take_for(digest) is None
    assert book.get(digest, NOW) is not None
    assert book.take_for(other) is not None

    book.take(_take(digest, keypair=CAROL, nonce=1), DEVNET, NOW)
    # A fill sells the ZQWX, so a second taker must not find it listed.
    assert book.retire_swaps(claimed={HASHLOCK}) == 1
    assert book.get(digest, NOW) is None
    assert [held for held, _ in book.list(NOW)] == [other]

    # Nothing left to retire for either of those locks.
    assert book.retire_swaps(claimed={HASHLOCK}, refunded={HASHLOCK}) == 0
    # A hash lock this book never saw is a no-op, and it leaves live takes alone.
    assert book.retire_swaps(claimed={"ef" * 32}) == 0
    assert book.retire_swaps() == 0
    assert book.take_for(other) is not None

    # When the other leg closes, its own lock is what retires it.
    assert book.retire_swaps(claimed={other_lock}) == 1
    assert book.take_for(other) is None
    assert book.get(other, NOW) is None


def test_a_take_for_an_unknown_order_is_rejected() -> None:
    with pytest.raises(OrderError, match="unknown or expired order"):
        OrderBook().take(_take("11" * 32), DEVNET, NOW)


def test_a_tampered_take_is_rejected() -> None:
    book = OrderBook()
    digest = book.add(_order(), DEVNET, NOW)
    take = _take(digest)
    tampered = take.model_copy(update={"sccp_timelock_height": 999})
    with pytest.raises(OrderError, match="signature"):
        book.take(tampered, DEVNET, NOW)


def test_the_node_routes_withdraw_an_untaken_order_with_the_makers_signature() -> None:
    service = NodeService.open(DEVNET, clock=lambda: NOW)
    order = _order()
    digest = order_id(order)
    cancel = sign_cancel(ALICE, DEVNET, order=digest)
    try:
        with client_for(create_app(service)) as client:
            published = client.post("/v1/orders", json=order.model_dump(mode="json"))
            assert published.status_code == 200, published.text

            withdrawn = client.post(
                f"/v1/orders/{digest}/cancels", json=cancel.model_dump(mode="json")
            )
            assert withdrawn.status_code == 200, withdrawn.text
            assert withdrawn.json() == {"network": "devnet", "order_id": digest, "removed": True}
            assert client.get(f"/v1/orders/{digest}").status_code == 404

            # A retry, or a relayed copy arriving twice, is a success that
            # removed nothing rather than an error.
            again = client.post(f"/v1/orders/{digest}/cancels", json=cancel.model_dump(mode="json"))
            assert again.status_code == 200, again.text
            assert again.json()["removed"] is False
    finally:
        service.close()


def test_the_node_refuses_a_cancel_from_another_key_or_after_a_take() -> None:
    service = NodeService.open(DEVNET, clock=lambda: NOW)
    order = _order()
    digest = order_id(order)
    try:
        with client_for(create_app(service)) as client:
            published = client.post("/v1/orders", json=order.model_dump(mode="json"))
            assert published.status_code == 200, published.text

            foreign = sign_cancel(BOB, DEVNET, order=digest)
            refused = client.post(
                f"/v1/orders/{digest}/cancels", json=foreign.model_dump(mode="json")
            )
            assert refused.status_code == 400
            assert "maker" in refused.json()["detail"]

            take = _take(digest)
            taken = client.post(f"/v1/orders/{digest}/takes", json=take.model_dump(mode="json"))
            assert taken.status_code == 200, taken.text
            stranded = client.post(
                f"/v1/orders/{digest}/cancels",
                json=sign_cancel(ALICE, DEVNET, order=digest).model_dump(mode="json"),
            )
            assert stranded.status_code == 400
            assert "already has a taker" in stranded.json()["detail"]

            # A cancel for a different order than the route names is refused,
            # so one valid cancel cannot be replayed at another order's URL.
            mismatched = client.post(
                f"/v1/orders/{digest}/cancels",
                json=sign_cancel(ALICE, DEVNET, order="11" * 32).model_dump(mode="json"),
            )
            assert mismatched.status_code == 400
            assert "not the route's" in mismatched.json()["detail"]
    finally:
        service.close()


def test_the_node_routes_publish_an_order_and_its_take() -> None:
    service = NodeService.open(DEVNET, clock=lambda: NOW)
    order = _order()
    try:
        with client_for(create_app(service)) as client:
            bridge = client.get("/v1/bridge").json()
            assert bridge["network"] == "devnet"
            assert bridge["eth_chain_id"] == 31337
            assert bridge["eth_chain_name"] == "Anvil devnet"

            accepted = client.post("/v1/orders", json=order.model_dump(mode="json"))
            assert accepted.status_code == 200, accepted.text
            accepted_view = accepted.json()
            assert accepted_view["order_id"] == order_id(order)

            listing = client.get("/v1/orders?maker_sccp=" + order.maker_sccp).json()
            assert [row["order_id"] for row in listing["orders"]] == [order_id(order)]

            take = _take(order_id(order))
            submitted = client.post(
                f"/v1/orders/{order_id(order)}/takes",
                json=take.model_dump(mode="json"),
            )
            assert submitted.status_code == 200, submitted.text
            assert submitted.json()["take_id"] == take_id(take)

            detail = client.get(f"/v1/orders/{order_id(order)}").json()
            assert detail["take"]["eth_tx_hash"] == TX_HASH

            assert client.get("/v1/htlcs").json()["htlcs"] == []
            missing = client.get("/v1/htlcs/" + "ab" * 32)
            assert missing.status_code == 404
    finally:
        service.close()


def test_the_node_refuses_an_sccp_timelock_that_outlives_the_eth_leg() -> None:
    service = NodeService.open(DEVNET, clock=lambda: NOW)
    try:
        order = _order()
        accepted = service.submit_order(order)
        unsafe = sign_take(
            BOB,
            DEVNET,
            order=accepted.order_id,
            taker_eth=TAKER_ETH,
            hashlock=HASHLOCK,
            eth_timelock=NOW + 100,
            sccp_timelock_height=200,
            eth_tx_hash=TX_HASH,
            nonce=0,
        )
        with pytest.raises(ProtocolError, match="safe maximum"):
            service.submit_take(accepted.order_id, unsafe)
    finally:
        service.close()


def test_the_node_refuses_a_take_that_would_lock_the_maker_for_years() -> None:
    """A ten-year ETH leg is a griefing device, not a bridge order (F-09)."""
    service = NodeService.open(DEVNET, clock=lambda: NOW)
    try:
        accepted = service.submit_order(_order())
        trap = sign_take(
            BOB,
            DEVNET,
            order=accepted.order_id,
            taker_eth=TAKER_ETH,
            hashlock=HASHLOCK,
            eth_timelock=NOW + 10 * 365 * 24 * 3_600,
            sccp_timelock_height=60,
            eth_tx_hash=TX_HASH,
            nonce=0,
        )
        with pytest.raises(OrderError, match="more than"):
            service.submit_take(accepted.order_id, trap)
        assert service.orders.take_for(accepted.order_id) is None
    finally:
        service.close()


def test_the_node_refuses_a_take_whose_eth_leg_does_not_check_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A take is a claim; a node that can reach Ethereum verifies it (H-02).

    Nothing in a take proves the taker locked ``want_amount`` wei under
    ``hashlock`` -- ``eth_tx_hash`` is an assertion. A maker who locks ZQWX
    against an unfunded hash lock has given the ZQWX away, so a node with an
    endpoint configured reads the lock back and compares it with the maker's
    own terms. Fail-closed: a leg that does not check out is refused at
    admission, and the taker can retry once it is really funded.
    """
    contract = "0x" + "77" * 20
    monkeypatch.setenv("SCCP_ETH_HTLC_CONTRACT", contract)
    seen: list[dict[str, object]] = []

    def refuse(rpc_url: str, checked: str, tx_hash: str, **options: object) -> None:
        seen.append({"rpc": rpc_url, "contract": checked, "tx": tx_hash, **options})
        raise EthBridgeError("the lock names a different beneficiary")

    monkeypatch.setattr("sccp.node.service.verify_lock_receipt", refuse)
    service = NodeService.open(DEVNET, clock=lambda: NOW)
    try:
        accepted = service.submit_order(_order())
        take = _take(accepted.order_id)
        with pytest.raises(OrderError, match="does not check out"):
            service.submit_take(accepted.order_id, take)

        # The maker's terms are what was checked, not the taker's claim about them.
        assert seen == [
            {
                "rpc": "http://127.0.0.1:8545",
                "contract": contract,
                "tx": TX_HASH,
                "confirmations": 1,
                "depositor": TAKER_ETH,
                "beneficiary": ETH,
                "hashlock": HASHLOCK,
                "timelock": NOW + 3_600,
                "amount": 5 * 10**15,
            }
        ]
        assert service.orders.take_for(accepted.order_id) is None

        # An order this node never had is the book's refusal to make: there are no
        # maker's terms to compare an ETH leg against, so the verifier is not asked
        # a second time and the error names the order rather than the lock.
        unknown = "ab" * 32
        with pytest.raises(OrderError, match="unknown or expired order"):
            service.submit_take(unknown, _take(unknown))
        assert len(seen) == 1
    finally:
        service.close()


def test_a_node_without_an_eth_endpoint_relays_a_take_it_cannot_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No contract, no check: consensus cannot depend on a third-party RPC.

    Such a node still holds the taker to the signature and the wall-clock rule,
    and the maker's wallet repeats the on-chain check before it locks any ZQWX,
    so a node that cannot see Ethereum is a relay rather than a gate.
    """
    monkeypatch.delenv("SCCP_ETH_HTLC_CONTRACT", raising=False)
    called: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        "sccp.node.service.verify_lock_receipt",
        lambda *args, **kwargs: called.append(args),
    )
    service = NodeService.open(DEVNET, clock=lambda: NOW)
    try:
        accepted = service.submit_order(_order())
        take = _take(accepted.order_id)
        assert service.submit_take(accepted.order_id, take).take_id == take_id(take)
        assert called == []
    finally:
        service.close()


def test_a_block_that_settles_an_htlc_retires_the_take_it_filled(live_chain: Any) -> None:
    """The node retires a take from a block, not from the taker's word (H-02).

    A take would otherwise sit in the book until its ETH leg lapsed, so a maker
    whose ZQWX had already been claimed would be unable to withdraw or re-post
    for up to a week. The hash lock a block closed is consensus, and the record's
    status after the block says whether it was a fill (the order is gone) or a
    refund (the order stays).
    """
    chain = live_chain.chain
    preimage = "cd" * 32
    hashlock = hashlib.sha256(bytes.fromhex(preimage)).hexdigest()
    maker, taker = live_chain.accounts["alice"], live_chain.accounts["bob"]
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    service = NodeService(params=chain.params, chain=chain, mempool=pool)
    try:
        miner = NodeMiner(service, taker.address)
        pool.add_transaction(
            WalletService(chain.params, pool.projection).build_htlc_lock(
                maker.keypair,
                hashlock=hashlock,
                timelock_height=service.height + 40,
                beneficiary=taker.address,
                amount=COINS,
            )
        )
        assert miner.mine_once() is not None
        record = next(
            held for held in service.chain.state.htlcs.values() if held.hashlock == hashlock
        )

        order = sign_order(
            maker.keypair,
            DEVNET,
            maker_eth=ETH,
            give_amount=COINS,
            want_amount=str(5 * 10**15),
            min_sccp_timelock=50,
            expiry=NOW + 1_000,
            nonce=0,
        )
        digest = service.orders.add(order, DEVNET, NOW)
        service.orders.take(_take(digest, hashlock=hashlock), DEVNET, NOW)
        assert service.orders.take_for(digest) is not None

        pool.add_transaction(
            WalletService(chain.params, service.mempool.projection).build_htlc_claim(
                taker.keypair, htlc_id=record.htlc_id, preimage=preimage
            )
        )
        assert miner.mine_once() is not None
        assert service.chain.state.htlcs[record.htlc_id].status is HtlcStatus.CLAIMED

        # The ZQWX has been sold, so neither the take nor the order is still open.
        assert service.orders.take_for(digest) is None
        assert service.orders.get(digest, NOW) is None
        assert service.orders.list(NOW) == ()
    finally:
        service.close()


def test_order_validation_rejects_every_malformed_field() -> None:
    order = _order()
    cases: list[tuple[dict[str, object], str]] = [
        ({"network": "mainnet"}, "this node"),
        ({"maker_sccp": "sccpt1nope"}, "not an address"),
        ({"maker_eth": "0x1234"}, "20-byte address"),
        ({"maker_eth": "0x" + "00" * 20}, "zero address"),
        ({"give_amount": 0}, "amounts must be positive"),
        ({"want_amount": "0"}, "decimal string"),
        ({"min_sccp_timelock": -1}, "non-negative"),
        ({"public_key": "zz"}, "hybrid key"),
        ({"signature": "zz"}, "not hex"),
        ({"public_key": BOB.public_key_hex}, "does not derive"),
    ]
    for updates, message in cases:
        with pytest.raises(OrderError, match=message):
            verify_order(order.model_copy(update=updates), DEVNET, NOW)


def test_take_validation_rejects_every_malformed_field() -> None:
    take = _take("ab" * 32)
    body = take.body()
    assert domain_hex(Domain.TAKE, body) == take_id(take)
    assert "signature" not in body and "public_key" not in body
    assert verify_take(take, DEVNET, NOW) == take_id(take)
    cases: list[tuple[dict[str, object], str]] = [
        ({"network": "mainnet"}, "this node"),
        ({"taker_sccp": "sccpt1nope"}, "not an address"),
        ({"taker_eth": "0x1234"}, "20-byte address"),
        ({"taker_eth": "0x" + "00" * 20}, "zero address"),
        ({"order_id": "AB" * 32}, "lowercase hex"),
        ({"hashlock": "zz" * 32}, "lowercase hex"),
        ({"eth_tx_hash": "0x12"}, "0x-prefixed"),
        ({"eth_timelock": NOW}, "past"),
        ({"eth_timelock": NOW + MAX_ETH_TIMELOCK + 1}, "more than"),
        ({"sccp_timelock_height": -1}, "non-negative"),
        ({"nonce": -1}, "non-negative"),
        ({"public_key": "zz"}, "hybrid key"),
        ({"signature": "zz"}, "not hex"),
        ({"public_key": ALICE.public_key_hex}, "does not derive"),
    ]
    for updates, message in cases:
        with pytest.raises(OrderError, match=message):
            verify_take(take.model_copy(update=updates), DEVNET, NOW)


def test_the_book_prunes_and_enforces_its_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    book = OrderBook()
    digest = book.add(_order(expiry=NOW + 10), DEVNET, NOW)
    assert book.add(_order(expiry=NOW + 10), DEVNET, NOW) == digest
    assert book.take_for("ab" * 32) is None
    assert book.get(digest, NOW + 20) is None

    monkeypatch.setattr("sccp.bridge.orders.MAX_ORDERS", 1)
    full = OrderBook()
    full.add(_order(), DEVNET, NOW)
    with pytest.raises(OrderError, match="book is full"):
        full.add(_order(keypair=BOB, nonce=1), DEVNET, NOW)

    monkeypatch.setattr("sccp.bridge.orders.MAX_ORDERS", 1_000)
    monkeypatch.setattr("sccp.bridge.orders.MAX_ORDERS_PER_MAKER", 1)
    crowded = OrderBook()
    crowded.add(_order(), DEVNET, NOW)
    with pytest.raises(OrderError, match="open orders"):
        crowded.add(_order(nonce=1), DEVNET, NOW)

    monkeypatch.setattr("sccp.bridge.orders.MAX_TAKES", 0)
    pending = OrderBook()
    pending_id = pending.add(_order(), DEVNET, NOW)
    with pytest.raises(OrderError, match="too many takes"):
        pending.take(_take(pending_id), DEVNET, NOW)


def test_timelock_conversion_rejects_bad_constants() -> None:
    with pytest.raises(OrderError, match="target_block_seconds"):
        sccp_timelock_height(1_000, 1_700_007_200, 1_700_000_000, 0, 24, 0)
    with pytest.raises(OrderError, match="sccp_margin"):
        sccp_timelock_height(1_000, 1_700_007_200, 1_700_000_000, 60, -1, 0)
