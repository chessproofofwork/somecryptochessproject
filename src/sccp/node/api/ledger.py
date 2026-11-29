"""``/v1`` write routes: transactions, proofs, the faucet and account views."""

from __future__ import annotations

import anyio
from fastapi import FastAPI, Request

from sccp.errors import (
    FaucetDisabledError,
)
from sccp.node.abuse import client_identity
from sccp.node.models import (
    AccountView,
    FaucetRequest,
    FaucetView,
    ProofAccepted,
    TxAccepted,
)
from sccp.node.service import NodeService
from sccp.protocol.models import Transaction, WinProof


def register(app: FastAPI, service: NodeService, proof_limiter: anyio.CapacityLimiter) -> None:
    """Attach these routes to ``app``."""

    @app.get("/v1/accounts/{address}", response_model=AccountView, tags=["ledger"])
    def account(address: str) -> AccountView:
        """Return one account's spendable, immature and bonded balances.

        The response includes the next ledger nonce, assets, the registered
        public key and the miner's registration and bond status. A malformed or
        foreign-network address is a ``400``; an address the chain has never seen
        is a zero-valued account rather than a ``404``.
        """
        return service.account(address)

    @app.get("/v1/faucet", tags=["ledger"])
    def faucet_status() -> dict[str, object]:
        """Return the faucet's grant amount, cooldown and remaining budget.

        A node started without a faucet answers ``404`` rather than inventing an
        empty status, so a client can tell "disabled" from "out of coins".
        """
        if service.faucet is None:
            raise FaucetDisabledError("the faucet is disabled")
        return service.faucet.status()

    @app.post("/v1/faucet", response_model=FaucetView, tags=["ledger"])
    def faucet(request: FaucetRequest, http_request: Request) -> FaucetView:
        """Grant testnet coins to an address, subject to the faucet policy.

        One grant per address per cooldown window; a repeat is a ``429`` with a
        ``Retry-After`` header. A disabled faucet is a ``404`` and an unfunded or
        malformed request a ``400``.
        """
        service.guard.take(client_identity(http_request), now=service.clock())
        return service.faucet_request(
            request.address, client=client_identity(http_request), amount=request.amount
        )

    @app.post("/v1/tx", response_model=TxAccepted, tags=["ledger"])
    def submit_tx(tx: Transaction, http_request: Request) -> TxAccepted:
        """Validate a signed transaction and admit it to the mempool.

        The node checks the signature, nonce, balance and ledger rules before
        returning the txid. A consensus-invalid transaction is a ``400``; one
        that is valid but not yet mined stays in the mempool. The pool is
        bounded and the routes are rate limited, so a ``400`` may also mean
        "this node will not hold that" (its fee floor, its byte cap or a full
        bag of proofs) -- ``GET /v1/policy`` reports the numbers.
        """
        service.guard.take(client_identity(http_request), now=service.clock())
        return service.submit_transaction(tx)

    @app.post("/v1/proofs", response_model=ProofAccepted, tags=["ledger"])
    async def submit_proof(proof: WinProof, http_request: Request) -> ProofAccepted:
        """Validate a game proof and admit it to the mempool.

        A proof is accepted only when the certified transcript replays to the
        claimed result and both seats signed it; otherwise the failure is a
        ``400`` with the reason. Replaying a game is the most expensive work a
        write route can ask for, so this route runs on the worker threadpool
        behind a small limiter: two replays at a time, whatever the request
        rate, and the rest of the API keeps answering.
        """
        service.guard.take(client_identity(http_request), now=service.clock())
        return await anyio.to_thread.run_sync(service.announce_proof, proof, limiter=proof_limiter)
