"""``/v1`` routes for the pools, the HTLC bridge and the order book."""

from __future__ import annotations

from fastapi import FastAPI, Query, Request

from sccp.bridge.orders import Cancel, Order, Take
from sccp.node.abuse import client_identity
from sccp.node.models import (
    BridgeView,
    HtlcList,
    HtlcView,
    OrderAccepted,
    OrderCancelled,
    OrderDetail,
    OrderList,
    PoolList,
    PoolView,
    TakeAccepted,
    TokenList,
    TokenOverview,
    TokenView,
)
from sccp.node.service import NodeService


def register(app: FastAPI, service: NodeService) -> None:
    """Attach these routes to ``app``."""

    @app.get("/v1/bridge", response_model=BridgeView, tags=["defi"])
    def bridge() -> BridgeView:
        """Return the bridge's Ethereum environment and confirmation policy.

        The view names the network, the configured RPC endpoint and HTLC contract
        (when an operator supplied them) and the confirmation count a claim
        waits for. A node without a configured bridge still answers, with those
        fields unset, instead of pretending the bridge exists.
        """
        return service.bridge_view()

    @app.get("/v1/orders", response_model=OrderList, tags=["defi"])
    def orders(
        maker_sccp: str | None = Query(default=None),
        give_asset: str | None = Query(default=None),
        want_asset: str | None = Query(default=None),
    ) -> OrderList:
        """List open off-consensus orders, optionally filtered by maker or asset.

        An empty string or omitted asset means native ZQWX. The list is a view
        of the node's current order book snapshot; it is not consensus data.
        """
        return service.order_list(
            maker_sccp=maker_sccp, give_asset=give_asset, want_asset=want_asset
        )

    @app.get("/v1/orders/{order_id}", response_model=OrderDetail, tags=["defi"])
    def order(order_id: str) -> OrderDetail:
        """Return one order by its 32-byte lowercase hex id.

        The detail includes the maker, the two sides, the remaining amount and
        the takes already recorded against it. An unknown or expired order is a
        ``404`` with the shared error envelope.
        """
        return service.order_detail(order_id)

    @app.post("/v1/orders", response_model=OrderAccepted, tags=["defi"])
    def submit_order(order: Order, http_request: Request) -> OrderAccepted:
        """Admit a signed order to the off-consensus book.

        The order carries its maker's signature over the canonical body, and the
        node re-verifies it with the network, both addresses, the amounts and the
        expiry before returning the stored order id. Nothing here touches the
        chain, so nothing here can check a balance: the give side is committed on
        the SCCP leg, where the maker's lock is what actually funds it.
        """
        service.guard.take(client_identity(http_request), now=service.clock())
        return service.submit_order(order)

    @app.post("/v1/orders/{order_id}/takes", response_model=TakeAccepted, tags=["defi"])
    def submit_take(order_id: str, take: Take, http_request: Request) -> TakeAccepted:
        """Admit a signed take against the order named by the route.

        The take must name the same order id as the route and be signed by the
        taker, and it is refused when it is late, when the taker already holds
        ``MAX_TAKES_PER_TAKER`` live takes, or when the SCCP leg it derives would
        not expire before the ETH leg with the bridge's margin -- a take whose ETH
        leg is more than a week away is out of bounds by construction.

        A take's ``eth_tx_hash`` is otherwise only the taker's word, so a node
        with ``SCCP_ETH_RPC_URL`` and ``SCCP_ETH_HTLC_CONTRACT`` set reads the
        lock back and refuses a leg that is not the maker's funded terms, deep
        enough, from the taker's address. A node without an endpoint relays it
        unverified rather than pretending; the maker's wallet repeats the check
        before it locks any ZQWX.
        """
        service.guard.take(client_identity(http_request), now=service.clock())
        return service.submit_take(order_id, take)

    @app.post("/v1/orders/{order_id}/cancels", response_model=OrderCancelled, tags=["defi"])
    def cancel_order(order_id: str, cancel: Cancel, http_request: Request) -> OrderCancelled:
        """Withdraw an open order with the maker's signature.

        Only the maker's hybrid key can produce a cancel for the maker's order,
        and only an untaken order can be withdrawn: once a take names the order
        the taker's ETH is already locked, so the order stays readable until the
        swap is claimed or refunded. A cancel for an order this node does not
        hold is a success with ``removed: false``, which keeps retries and
        gossip relays idempotent.
        """
        service.guard.take(client_identity(http_request), now=service.clock())
        return service.cancel_order(order_id, cancel)

    @app.get("/v1/htlcs", response_model=HtlcList, tags=["defi"])
    def htlcs(
        address: str | None = Query(default=None),
        hashlock: str | None = Query(default=None, pattern=r"^[0-9a-f]{64}$"),
    ) -> HtlcList:
        """List HTLCs, optionally filtered by participant or hashlock.

        ``address`` matches either side of the lock and ``hashlock`` must be the
        full 64-character lowercase hex digest. The filters combine with AND; no
        filter returns every HTLC the chain knows.
        """
        return service.htlcs(address=address, hashlock=hashlock)

    @app.get("/v1/htlcs/{htlc_id}", response_model=HtlcView, tags=["defi"])
    def htlc(htlc_id: str) -> HtlcView:
        """Return one HTLC by its 32-byte lowercase hex id.

        The view carries the lock, both parties, the hashlock, the timelock and
        whether the lock is still open, claimed or refunded. Unknown ids are a
        ``404``.
        """
        return service.htlc(htlc_id)

    @app.get("/v1/pools", response_model=PoolList, tags=["defi"])
    def pools() -> PoolList:
        """List every AMM pool with its reserves, fee and LP shares.

        ``asset_a`` of ``null`` means native ZQWX. The values are the canonical
        pool state the DEX transactions act on, so a client can quote a swap
        from this response alone.
        """
        return service.pools()

    @app.get("/v1/pools/{pool_id}", response_model=PoolView, tags=["defi"])
    def pool(pool_id: str) -> PoolView:
        """Return one AMM pool by its 32-byte lowercase hex id.

        The view carries both reserves, the total LP supply, every holder's
        shares and the fee in basis points. An unknown pool id is a ``404``.
        """
        return service.pool(pool_id)

    @app.get("/v1/tokens", response_model=TokenList, tags=["defi"])
    def tokens() -> TokenList:
        """List every variant token registered on this chain.

        Registration is permissionless and immutable: each row carries the
        asset id, ruleset, issuance schedule and clock the token's
        ``register_token`` transaction fixed, plus the total ever minted. A
        client can open a pool or read a balance from this response alone.
        """
        return service.tokens()

    @app.get("/v1/tokens/{reference}", response_model=TokenView, tags=["defi"])
    def token(reference: str) -> TokenView:
        """Return one registered token by ticket, token id, internal name, name or ticker.

        The registration ticket and the network-assigned token id are unique, so
        either is safe for a wallet's manual lookup. A display name or ticker is
        metadata and may be shared, so it resolves only when exactly one token
        uses it; an unknown or ambiguous reference is a ``404``.
        """
        return service.token(reference)

    @app.get("/v1/tokens/{reference}/overview", response_model=TokenOverview, tags=["defi"])
    def token_overview(
        reference: str,
        transaction_limit: int = Query(default=50, ge=1, le=200),
    ) -> TokenOverview:
        """Return one token's chain overview.

        The response carries the immutable token record, its top ten holders by
        current balance (including immature coinbase value), the newest
        transactions that created, moved, traded or locked the token, and the
        miners whose blocks carried the most proofs for its variant. Bodies are
        read from the adopted branch; a node that no longer holds an old block
        cannot list that block's transactions, so ``transaction_total`` is what
        this node can still prove.
        """
        return service.token_overview(reference, transaction_limit=transaction_limit)
