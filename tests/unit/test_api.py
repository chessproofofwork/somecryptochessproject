"""The node's HTTP API, exercised in-process over ASGI.

Pull-sync lives in ``test_sync.py`` and gossip in ``test_gossip.py``; this file
covers the routes themselves, plus the OpenAPI snapshot that makes an
accidental breaking change to the contract visible in review.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import Request
from fastapi.routing import APIRoute
from tests.support import open_test_node

from sccp.chain.block import block_hash
from sccp.chain.dex import NATIVE_ASSET
from sccp.chain.dex import pool_id as derive_pool_id
from sccp.chain.genesis import faucet_keypair
from sccp.chain.mempool import Mempool
from sccp.chain.state import Pool, ProofRecord, TokenRecord, WitnessRecord
from sccp.chain.storage import Storage
from sccp.chain.tx import onboarding_reserve_address, txid
from sccp.config import (
    CHESS960_ASSET_ID,
    DEVNET,
    TESTNET,
    VariantParams,
    derive_token_asset_id,
    derive_variant_asset_id,
    token_variant_name,
)
from sccp.crypto.address import encode_address
from sccp.crypto.pq import hybrid_keypair_from_seed
from sccp.errors import MempoolError, NotFoundError, ProtocolError
from sccp.node import service as node_service
from sccp.node import txindex as node_txindex
from sccp.node import views
from sccp.node.app import OPENAPI_TAGS, create_app, openapi_contract
from sccp.node.models import DrandRound
from sccp.node.service import NodeService
from sccp.transport import client_for
from sccp.version import PROTOCOL_VERSION
from sccp.wallet.service import WalletService

FAUCET = faucet_keypair("devnet")
FAUCET_ADDRESS = encode_address(FAUCET.public_key_bytes, DEVNET)
MINER = hybrid_keypair_from_seed(bytes([9]) * 32)
MINER_ADDRESS = encode_address(MINER.public_key_bytes, DEVNET)
OPENAPI_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "openapi.json"


def _node(network: Any = None) -> NodeService:
    """A node on the fixture's rule set, which is what its blocks come from."""
    return open_test_node() if network is None else NodeService.open(network)


def _client(service: NodeService) -> httpx.Client:
    return client_for(create_app(service))


def test_status_describes_the_chain() -> None:
    service = _node()
    with _client(service) as client:
        payload = client.get("/v1/status").json()
    assert payload["network"] == "devnet"
    assert payload["protocol_version"] == PROTOCOL_VERSION
    assert payload["height"] == 0
    assert payload["genesis_hash"] == service.genesis_hash
    assert payload["tip_hash"] == service.genesis_hash
    assert payload["peers"] == 0
    assert payload["mempool"] == {"transactions": 0, "proofs": 0}
    assert payload["minted"] >= 0
    assert payload["minted_subsidy"] == service.chain.genesis_state.minted
    assert payload["burned"] == 0
    assert payload["onboarding_reserve_balance"] == 0
    assert isinstance(payload["minted_assets"], dict)
    # The relay's pairing gate reads this: a fresh devnet has no witnesses yet.
    assert payload["witnesses"] == 0
    service.close()


def test_status_reports_the_native_burn_counter() -> None:
    service = _node()
    service.chain.state.burned = 123
    with _client(service) as client:
        payload = client.get("/v1/status").json()
    assert payload["burned"] == 123
    service.close()


def test_status_reports_the_onboarding_reserve_balance() -> None:
    service = _node()
    reserve = service.chain.state.ensure(onboarding_reserve_address(service.params))
    reserve.balance = 777
    with _client(service) as client:
        payload = client.get("/v1/status").json()
    assert payload["onboarding_reserve_balance"] == 777
    service.close()


def test_status_separates_subsidy_issuance_from_transaction_fees(live_chain: Any) -> None:
    """`minted_subsidy` is supply creation, so fees folded into coinbases stay out."""
    chain = live_chain.chain
    fees = sum(tx.fee for stored in chain.main_chain()[1:] for tx in stored.block.transactions)
    service = NodeService(
        params=chain.params,
        chain=chain,
        mempool=Mempool(params=chain.params, tip_state=chain.state, book=chain.book),
    )
    payload = service.status()
    service.close()

    assert fees > 0
    assert payload.minted - payload.minted_subsidy == fees
    assert payload.minted_subsidy == chain.genesis_state.minted + sum(
        stored.block.coinbase.payload["amount"] - sum(tx.fee for tx in stored.block.transactions)
        for stored in chain.main_chain()[1:]
        if stored.block.coinbase is not None
    )


def test_params_and_difficulty_routes() -> None:
    service = _node()
    with _client(service) as client:
        params = client.get("/v1/params").json()
        difficulty = client.get("/v1/difficulty").json()
        challenges = client.get("/v1/challenges")
    assert params["network_id"] == "devnet"
    assert difficulty["wins_required"] == DEVNET.wins_required
    assert difficulty["history"][0]["height"] == 0
    assert challenges.status_code == 404


def test_block_lookup_by_height_and_hash() -> None:
    service = _node()
    with _client(service) as client:
        genesis = client.get("/v1/blocks/0").json()
        by_hash = client.get(f"/v1/blocks/{service.genesis_hash}").json()
        missing = client.get("/v1/blocks/999")
    assert genesis["height"] == 0
    assert genesis["main_chain"] is True
    assert by_hash["hash"] == genesis["hash"]
    assert missing.status_code == 404


def test_account_view_for_the_faucet() -> None:
    service = _node()
    with _client(service) as client:
        payload = client.get(f"/v1/accounts/{FAUCET_ADDRESS}").json()
        invalid = client.get("/v1/accounts/sccpt1nope")
    assert payload["balance"] > 0
    assert payload["public_key"] == FAUCET.public_key_hex
    assert payload["clock_witness"] is False
    assert payload["variant"] == "standard"
    assert payload["assets"] == {}
    assert payload["immature_assets"] == {}
    # A registration carries no network location (0.58.0): the field is gone from
    # the ledger and from the view that reads it.
    assert "endpoint" not in payload
    assert invalid.status_code == 400


def test_account_view_reports_the_clock_witness_seat() -> None:
    """A witness seat is a record of its own, so the account has to name one.

    There is no bond and no lease to report (docs/design/NO_BOND.md §3); the one
    fact a tool needs is whether the address holds a standing witness seat, which
    the view reports as ``clock_witness``.
    """
    service = _node()
    with _client(service) as client:
        before = client.get(f"/v1/accounts/{FAUCET_ADDRESS}").json()

    assert before["clock_witness"] is False

    service.chain.state.witnesses[FAUCET_ADDRESS] = WitnessRecord(
        public_key=FAUCET.public_key_hex,
        registered_at_height=0,
    )
    with _client(service) as client:
        after = client.get(f"/v1/accounts/{FAUCET_ADDRESS}").json()

    assert after["clock_witness"] is True


def test_pool_routes_report_reserves_and_positions() -> None:
    service = _node()
    pool_id = derive_pool_id(NATIVE_ASSET, CHESS960_ASSET_ID)
    service.chain.state.pools[pool_id] = Pool(
        pool_id=pool_id,
        asset_a=NATIVE_ASSET,
        asset_b=CHESS960_ASSET_ID,
        reserve_a=10_000,
        reserve_b=20_000,
        total_shares=1_000,
        shares={FAUCET_ADDRESS: 1_000},
    )
    with _client(service) as client:
        pools = client.get("/v1/pools").json()
        one = client.get(f"/v1/pools/{pool_id}").json()
        missing = client.get(f"/v1/pools/{'ab' * 32}")
    assert pools["network"] == "devnet"
    assert len(pools["pools"]) == 1
    assert pools["pools"][0]["pool_id"] == pool_id
    assert one["asset_a"] is None
    assert one["asset_b"] == CHESS960_ASSET_ID
    assert one["reserve_a"] == 10_000
    assert one["reserve_b"] == 20_000
    assert one["total_shares"] == 1_000
    assert one["fee_bps"] == DEVNET.dex_fee_bps
    assert one["shares"] == {FAUCET_ADDRESS: 1_000}
    assert missing.status_code == 404
    service.close()


def _token_record(name: str, symbol: str, *, start_fen: str | None = None) -> TokenRecord:
    asset = derive_variant_asset_id(name, symbol, 8, "standard")
    return TokenRecord(
        name=name,
        variant=VariantParams(
            name=name,
            rules="chess",
            ruleset="standard",
            asset=asset,
            symbol=symbol,
            display_name=f"{name.title()} Chess",
            subsidy=50,
            min_plies=1,
            start_fen=start_fen,
            opening_book="none" if start_fen is not None else "v1",
        ),
        owner=FAUCET_ADDRESS,
        registered_at_height=4,
        initial_supply=10,
    )


def test_token_routes_name_tokens_by_name_asset_and_unique_symbol() -> None:
    service = _node()
    start_fen = "rnbqk1nr/pppp1ppp/8/2b1p3/2B1P3/8/PPPP1PPP/RNBQK1NR w KQkq - 0 1"
    alpha = _token_record("alpha", "AAA", start_fen=start_fen)
    beta = _token_record("beta", "BBB")
    gamma = _token_record("gamma", "AAA")
    for record in (alpha, beta, gamma):
        service.chain.state.tokens[record.name] = record
    assert alpha.variant.asset is not None
    service.chain.state.minted_assets[alpha.variant.asset] = 99
    with _client(service) as client:
        listing = client.get("/v1/tokens").json()
        by_name = client.get("/v1/tokens/alpha").json()
        by_asset = client.get(f"/v1/tokens/{alpha.variant.asset}").json()
        by_symbol = client.get("/v1/tokens/BBB")
        ambiguous = client.get("/v1/tokens/AAA")
        missing = client.get("/v1/tokens/nope")
    assert listing["network"] == "devnet"
    # The devnet genesis registers C960 as an ordinary custom token.
    assert [token["name"] for token in listing["tokens"] if token["ticket"] != "0960"] == [
        "alpha",
        "beta",
        "gamma",
    ]
    assert by_name == by_asset
    assert by_name["asset"] == alpha.variant.asset
    assert by_name["symbol"] == "AAA"
    assert by_name["ruleset"] == "standard"
    assert by_name["start_fen"] == start_fen
    assert by_name["opening_book"] == "none"
    assert by_name["time_control_initial_ms"] == 600_000
    assert by_name["time_control_increment_ms"] == 0
    assert by_name["time_control_delay_ms"] == 0
    assert by_name["owner"] == FAUCET_ADDRESS
    assert by_name["registered_at_height"] == 4
    assert by_name["minted"] == 99
    assert by_symbol.status_code == 200
    assert by_symbol.json()["name"] == "beta"
    assert ambiguous.status_code == 404
    assert "ambiguous" in ambiguous.json()["detail"]
    assert missing.status_code == 404


def _ticketed_token_record(ticket: str) -> TokenRecord:
    name = token_variant_name(ticket)
    return TokenRecord(
        name=name,
        variant=VariantParams(
            name=name,
            ticket=ticket,
            rules="chess",
            ruleset="standard",
            asset=derive_token_asset_id(ticket, 8, "standard"),
            symbol="GOLD",
            display_name="Gold Coin",
            subsidy=50,
            min_plies=1,
            opening_book=f"token-{ticket}",
        ),
        owner=FAUCET_ADDRESS,
        registered_at_height=4,
        initial_supply=10,
    )


def test_token_lookup_uses_the_ticket_or_token_id_not_the_display_name() -> None:
    """Duplicate display names are fine; the ticket and token id stay unique."""
    service = NodeService.open(DEVNET, approved_tokens=["0042"])
    approved = _ticketed_token_record("0042")
    hidden = _ticketed_token_record("0043")
    for record in (approved, hidden):
        service.chain.state.tokens[record.name] = record
    with _client(service) as client:
        listing = client.get("/v1/tokens").json()
        by_ticket = client.get("/v1/tokens/0042")
        by_token_id = client.get(f"/v1/tokens/{approved.token_id}")
        hidden_lookup = client.get("/v1/tokens/0043")
        hidden_overview = client.get("/v1/tokens/0043/overview")
        by_name = client.get("/v1/tokens/Gold Coin")
        by_ticker = client.get("/v1/tokens/GOLD")
    service.close()

    flags = {
        token["ticket"]: token["approved"]
        for token in listing["tokens"]
        if token["ticket"] in {"0042", "0043"}
    }
    assert flags == {"0042": True, "0043": False}
    assert by_ticket.status_code == 200
    assert by_ticket.json() == by_token_id.json()
    assert by_ticket.json()["name"] == "token-0042"
    assert by_ticket.json()["ticket"] == "0042"
    assert by_ticket.json()["token_id"] == approved.token_id
    assert by_ticket.json()["display_name"] == "Gold Coin"
    assert by_ticket.json()["symbol"] == "GOLD"
    assert by_ticket.json()["opening_book"] == "token-0042"
    # A display name and a ticker may be shared, so neither identifies a token.
    assert by_name.status_code == 404
    assert "ambiguous" in by_name.json()["detail"]
    assert by_ticker.status_code == 404
    # A lookup still finds a token the operator did not approve; the wallet
    # decides whether to keep it in its own registry.
    assert hidden_lookup.status_code == 200
    assert hidden_lookup.json()["approved"] is False
    # The explorer page is available even when the node has not approved the
    # token; the page itself supplies a generic preapproval warning.
    assert hidden_overview.status_code == 200
    assert hidden_overview.json()["token"]["approved"] is False
    assert hidden_overview.json()["token"]["ticket"] == "0043"


def test_token_views_accept_a_16_hex_registration_ticket() -> None:
    """The API must not narrow the ticket namespace back to four digits."""
    service = NodeService.open(DEVNET)
    ticket = "7f3a9c2e5b1d4068"
    record = _ticketed_token_record(ticket)
    service.chain.state.tokens[record.name] = record
    with _client(service) as client:
        listing = client.get("/v1/tokens")
        by_ticket = client.get(f"/v1/tokens/{ticket}")
    service.close()

    assert listing.status_code == 200
    assert ticket in {token["ticket"] for token in listing.json()["tokens"]}
    assert by_ticket.status_code == 200
    assert by_ticket.json()["ticket"] == ticket
    assert by_ticket.json()["token_id"] == record.token_id


def test_token_overview_reports_holders_transactions_and_miners(
    devnet_chain: Any,
    mine_block: Any,
    protocol_accounts: dict[str, Any],
    miner_keys: dict[str, Any],
) -> None:
    """The token page's one request is derived from state and adopted blocks."""
    chain = devnet_chain
    params = chain.params
    faucet = faucet_keypair("devnet")
    alice = protocol_accounts["alice"]
    carol = protocol_accounts["carol"]

    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    registration = WalletService(params, pool.projection).build_register_token(
        faucet,
        ticket="0042",
        ruleset="standard",
        symbol="GOLD",
        display_name="Gold Coin",
        subsidy=50 * 100_000_000,
        initial_supply=1_000,
        min_plies=1,
    )
    pool.add_transaction(registration)
    mine_block(chain, miner_keys[carol.address], mempool=pool)
    token = chain.state.tokens["token-0042"]
    asset = token.token_id

    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    transfer = WalletService(params, pool.projection).build_transfer(
        faucet, alice.address, 400, asset=asset
    )
    pool.add_transaction(transfer)
    mine_block(chain, miner_keys[carol.address], mempool=pool)

    # Proofs are consensus state; the node projects the miner ranking from them.
    chain.state.proofs["11" * 32] = ProofRecord(
        proof_id="proof-1",
        game_hash="11" * 32,
        height=chain.height,
        winner=alice.address,
        miner=carol.address,
        variant=token.name,
    )
    chain.state.proofs["22" * 32] = ProofRecord(
        proof_id="proof-2",
        game_hash="22" * 32,
        height=chain.height,
        winner=carol.address,
        miner=carol.address,
        variant=token.name,
    )

    service = NodeService(
        params=params,
        chain=chain,
        mempool=Mempool(params=params, tip_state=chain.state, book=chain.book),
    )
    with _client(service) as client:
        overview = client.get("/v1/tokens/0042/overview").json()
        newest = client.get("/v1/tokens/0042/overview?transaction_limit=1").json()
        missing = client.get("/v1/tokens/nope/overview")
    service.close()

    assert overview["network"] == "devnet"
    assert overview["token"]["display_name"] == "Gold Coin"
    assert overview["token"]["symbol"] == "GOLD"
    assert overview["token"]["initial_supply"] == 1_000
    assert overview["token"]["minted"] == 1_000
    assert overview["holder_count"] == 2
    faucet_address = encode_address(faucet.public_key_bytes, params)
    assert [
        (holder["address"], holder["balance"], holder["immature"], holder["total"])
        for holder in overview["holders"]
    ] == [
        (faucet_address, 600, 0, 600),
        (alice.address, 400, 0, 400),
    ]
    assert overview["transaction_total"] == 2
    assert [row["type"] for row in overview["transactions"]] == ["transfer", "register_token"]
    assert overview["transactions"][0]["from"] == faucet_address
    assert overview["transactions"][0]["payload"]["asset"] == asset
    assert overview["transactions"][0]["txid"] == txid(transfer)
    assert len(newest["transactions"]) == 1
    assert newest["transactions"][0]["txid"] == txid(transfer)
    assert overview["miners"] == [
        {"address": carol.address, "proofs": 2, "wins": 1},
        {"address": alice.address, "proofs": 0, "wins": 1},
    ]
    assert missing.status_code == 404


def test_transaction_lifecycle_through_the_api() -> None:
    service = _node()
    tx = WalletService(DEVNET, service.chain.state).build_transfer(FAUCET, MINER_ADDRESS, 5_000)
    with _client(service) as client:
        accepted = client.post("/v1/tx", json=tx.model_dump(mode="json", by_alias=True))
        pool = client.get("/v1/mempool").json()
        record = client.get(f"/v1/transactions/{txid(tx)}").json()
        unknown = client.get(f"/v1/transactions/{'00' * 32}")
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["txid"] == txid(tx)
    assert pool["transactions"] == [txid(tx)]
    assert record["in_mempool"] is True
    assert record["type"] == "transfer"
    # The body travels with the record, so a wallet can show the movement.
    assert record["body"]["amount"] == 5_000
    assert record["body"]["to"] == MINER_ADDRESS
    assert unknown.status_code == 404


def test_a_confirmed_transaction_records_its_block_and_body(
    devnet_chain: Any, mine_block: Any
) -> None:
    """A mined transaction is answered with its height, block hash and body."""
    pool = Mempool(params=DEVNET, tip_state=devnet_chain.state, book=devnet_chain.book)
    wallet = WalletService(DEVNET, pool.projection)
    transfer = wallet.build_transfer(FAUCET, MINER_ADDRESS, 4_000)
    pool.add_transaction(transfer)
    block = mine_block(devnet_chain, MINER, mempool=pool)
    service = NodeService(
        params=devnet_chain.params,
        chain=devnet_chain,
        mempool=Mempool(
            params=devnet_chain.params, tip_state=devnet_chain.state, book=devnet_chain.book
        ),
    )
    record = service.transaction(txid(transfer))
    service.close()

    assert record.in_mempool is False
    assert record.height == block.header.height
    assert record.block_hash == block_hash(block.header)
    assert record.body is not None
    assert record.body["amount"] == 4_000
    assert record.body["to"] == MINER_ADDRESS


def test_a_confirmed_transaction_lookup_is_an_index_read_not_a_chain_scan(
    devnet_chain: Any, mine_block: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeated lookups are dictionary reads, not a hash of every body item.

    The node's worker pool wedged on the testnet because every
    ``GET /v1/transactions/{txid}`` walked the whole chain and hashed every
    transaction until it found the id. One cold lookup may fill the index; no
    later hit or miss may hash the chain again.
    """
    pool = Mempool(params=DEVNET, tip_state=devnet_chain.state, book=devnet_chain.book)
    wallet = WalletService(DEVNET, pool.projection)
    transfer = wallet.build_transfer(FAUCET, MINER_ADDRESS, 4_000)
    pool.add_transaction(transfer)
    block = mine_block(devnet_chain, MINER, mempool=pool)
    service = NodeService(
        params=devnet_chain.params,
        chain=devnet_chain,
        mempool=Mempool(
            params=devnet_chain.params, tip_state=devnet_chain.state, book=devnet_chain.book
        ),
    )
    hashed: list[str] = []
    original = node_txindex.txid

    def counting(transaction: Any) -> str:
        digest = original(transaction)
        hashed.append(digest)
        return digest

    try:
        service.transaction(txid(transfer))
        monkeypatch.setattr(node_txindex, "txid", counting)
        record = service.transaction(txid(transfer))
        with pytest.raises(NotFoundError):
            service.transaction("00" * 32)
    finally:
        service.close()

    assert hashed == []
    assert record.height == block.header.height


def test_the_transaction_index_follows_a_block_adopted_later(
    devnet_chain: Any, mine_block: Any
) -> None:
    """A transaction mined after the node opened is found without a restart."""
    service = NodeService(
        params=devnet_chain.params,
        chain=devnet_chain,
        mempool=Mempool(
            params=devnet_chain.params, tip_state=devnet_chain.state, book=devnet_chain.book
        ),
    )
    try:
        transfer = WalletService(DEVNET, service.chain.state).build_transfer(
            FAUCET, MINER_ADDRESS, 4_000
        )
        block = mine_block(devnet_chain, MINER, txs=(transfer,))
        record = service.transaction(txid(transfer))
    finally:
        service.close()

    assert record.height == block.header.height


def test_a_body_proof_hashes_one_body_per_request(
    devnet_chain: Any, mine_block: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A miss is a scan, not one hashed body per block (audit M-03)."""
    blocks = [mine_block(devnet_chain, MINER) for _ in range(2)]
    service = NodeService(
        params=devnet_chain.params,
        chain=devnet_chain,
        mempool=Mempool(
            params=devnet_chain.params, tip_state=devnet_chain.state, book=devnet_chain.book
        ),
    )
    hashed: list[int] = []
    original = views._body_items

    def counting(block: Any) -> list[str]:
        hashed.append(1)
        return original(block)

    monkeypatch.setattr(node_service, "_body_items", counting)
    coinbase = blocks[-1].coinbase
    assert coinbase is not None
    proof = service.body_proof(txid(coinbase))
    assert (proof.index, proof.height) == (0, blocks[-1].header.height)
    assert len(hashed) == 1, "only the block that carries the id needs its body hashed"
    with pytest.raises(NotFoundError):
        service.body_proof("00" * 32)
    assert len(hashed) == 1, "a miss must not hash a body at all"
    service.close()


def test_invalid_and_foreign_transactions_are_refused() -> None:
    service = _node()
    signed = WalletService(DEVNET, service.chain.state).build_transfer(FAUCET, MINER_ADDRESS, 5_000)
    stale = signed.model_copy(update={"nonce": signed.nonce + 1})
    with _client(service) as client:
        rejected = client.post("/v1/tx", json=stale.model_dump(mode="json", by_alias=True))
    assert rejected.status_code == 400
    with pytest.raises(MempoolError, match="signature"):
        service.submit_transaction(stale)
    foreign = signed.model_copy(update={"network": TESTNET.network_id})
    with pytest.raises(ProtocolError, match="testnet"):
        service.submit_transaction(foreign)


def test_a_payload_canonical_json_cannot_encode_is_a_bad_request() -> None:
    """Admission hashes the payload before validating it, so both cases are a 400."""
    service = _node()
    tx = WalletService(DEVNET, service.chain.state).build_transfer(FAUCET, MINER_ADDRESS, 5_000)
    as_float = tx.model_copy(update={"payload": {**tx.payload, "memo": 1.5}})
    as_surrogate = tx.model_copy(update={"payload": {**tx.payload, "memo": "\ud800"}})
    # json.dumps escapes the lone surrogate, so the request body is valid UTF-8
    # even though the decoded payload is not, and the terminal would not show it.
    escaped = json.dumps(as_surrogate.model_dump(mode="json", by_alias=True))
    with _client(service) as client:
        float_response = client.post("/v1/tx", json=as_float.model_dump(mode="json", by_alias=True))
        surrogate_response = client.post(
            "/v1/tx", content=escaped, headers={"content-type": "application/json"}
        )
        pool = client.get("/v1/mempool").json()
    assert float_response.status_code == 400, float_response.text
    assert surrogate_response.status_code == 400, surrogate_response.text
    assert "surrogate" in surrogate_response.json()["detail"]
    assert pool["transactions"] == []


def test_duplicate_pending_transactions_are_refused() -> None:
    service = _node()
    tx = WalletService(DEVNET, service.chain.state).build_transfer(FAUCET, MINER_ADDRESS, 5_000)
    service.submit_transaction(tx)
    with pytest.raises(MempoolError, match="already in the mempool"):
        service.submit_transaction(tx)


def test_ingesting_a_block_twice_is_idempotent(devnet_chain: Any, mine_block: Any) -> None:
    service = _node()
    block = mine_block(devnet_chain, MINER)
    first = service.ingest_block(block)
    second = service.ingest_block(block)
    assert first.accepted and not first.duplicate
    assert second.accepted and second.duplicate
    assert service.height == 1


def test_a_duplicate_block_is_answered_without_writing_or_re_basing_again(
    tmp_path: Path,
    devnet_chain: Any,
    mine_block: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A block this node already wrote is not ingested a second time.

    Every peer that has a block gossips it, so one height on the four-miner stack
    is several copies of the same block, each asking for a full ingest. What a
    fresh block needs -- the write, the pool re-base and its projection copy, the
    index sync -- is seconds of ``write_lock`` on the live testnet chain, and a
    duplicate needs none of it: ``add_block`` returns immediately for a hash it
    knows. Time was the only thing that work bought.
    """
    service = _node()
    service.storage = Storage(tmp_path / "chain.sqlite")
    try:
        block = mine_block(devnet_chain, MINER)
        first = service.ingest_block(block)
        assert first.accepted and not first.duplicate
        assert service.storage.has_block(block_hash(block.header))

        rebased: list[int] = []
        written: list[int] = []
        monkeypatch.setattr(Mempool, "reset", lambda self, *a, **k: rebased.append(1))
        monkeypatch.setattr(service.storage, "save_block", lambda *a, **k: written.append(1))
        again = service.ingest_block(block)

        assert again.accepted and again.duplicate
        assert again.height == first.height == 1
        assert rebased == [], "the duplicate re-based the pool"
        assert written == [], "the duplicate rewrote a block that was already on disk"
        assert service.height == 1
    finally:
        service.close()


def test_a_block_that_was_connected_but_never_written_is_still_written(
    tmp_path: Path, devnet_chain: Any, mine_block: Any
) -> None:
    """The duplicate guard asks the store, not just the chain.

    A block that arrives before its parent is replayed into the chain by
    ``add_block`` while its parent is being ingested, and ingest writes the block
    it was handed, not the children it replayed. That block is in the chain and
    not on disk, so its next arrival still has a write owing and must not be
    answered as the no-op a written duplicate is.
    """
    storage = Storage(tmp_path / "chain.sqlite")
    storage.bind_network(devnet_chain.params)
    service = NodeService(
        params=devnet_chain.params,
        chain=devnet_chain,
        mempool=Mempool(
            params=devnet_chain.params, tip_state=devnet_chain.state, book=devnet_chain.book
        ),
        storage=storage,
    )
    try:
        block = mine_block(devnet_chain, MINER)  # connected on the chain, never ingested
        digest = block_hash(block.header)
        assert service.chain.has(digest)
        assert not storage.has_block(digest)

        ingested = service.ingest_block(block)

        assert ingested.accepted and ingested.duplicate
        assert storage.has_block(digest), "the write this block still owed was skipped"
    finally:
        service.close()


def test_unknown_parents_wait_in_the_orphan_pool(devnet_chain: Any, mine_block: Any) -> None:
    service = _node()
    mine_block(devnet_chain, MINER)
    orphan = mine_block(devnet_chain, MINER)
    result = service.ingest_block(orphan)
    assert not result.accepted
    assert service.height == 0


def test_submit_block_route_accepts_and_202s_orphans(devnet_chain: Any, mine_block: Any) -> None:
    service = _node()
    parent = mine_block(devnet_chain, MINER)
    mine_block(devnet_chain, MINER)
    child = mine_block(devnet_chain, MINER)
    with _client(service) as client:
        accepted = client.post("/v1/blocks", json=parent.model_dump(mode="json"))
        orphaned = client.post("/v1/blocks", json=child.model_dump(mode="json"))
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["height"] == 1
    assert orphaned.status_code == 202
    assert service.height == 1


def test_epoch_game_and_match_routes_report_absence(devnet_chain: Any, mine_block: Any) -> None:
    service = _node()
    for _ in range(2):
        service.ingest_block(mine_block(devnet_chain, MINER))
    with _client(service) as client:
        epoch = client.get("/v1/epochs/1")
        early = client.get("/v1/epochs/0/beacon")
        unknown = client.get("/v1/epochs/99")
        game = client.get("/v1/games/unknown")
        match = client.get("/v1/matches/unknown")
        transcript = client.get("/v1/matches/unknown/transcript")
        peers = client.get("/v1/peers")
    assert epoch.status_code == 200
    assert epoch.json()["matchable"] is False
    assert early.status_code == 404
    assert unknown.status_code == 404
    assert game.status_code == 404
    assert match.status_code == 404
    assert transcript.status_code == 404
    assert peers.json() == []


def test_compat_shim_serves_a_genesis_only_node() -> None:
    from sccp.node.routes import create_app as create_compat_app

    with client_for(create_compat_app(DEVNET)) as client:
        payload = client.get("/v1/status").json()
    assert payload["network"] == "devnet"
    assert payload["height"] == 0


# --- the explorer's list endpoints -----------------------------------------


def test_block_list_walks_back_from_the_tip(devnet_chain: Any, mine_block: Any) -> None:
    """``GET /v1/blocks`` is newest first and pages with ``before_height``."""
    service = _node()
    for _ in range(3):
        service.ingest_block(mine_block(devnet_chain, MINER))
    with _client(service) as client:
        page = client.get("/v1/blocks?limit=2").json()
        older = client.get("/v1/blocks?limit=2&before_height=2").json()
        too_many = client.get("/v1/blocks?limit=500")
    assert page["network"] == "devnet"
    assert page["tip_height"] == 3
    assert [row["height"] for row in page["blocks"]] == [3, 2]
    assert [row["height"] for row in older["blocks"]] == [1, 0]
    assert page["blocks"][0]["miner"] == MINER_ADDRESS
    assert page["blocks"][0]["parent_hash"] == page["blocks"][1]["hash"]
    assert isinstance(page["blocks"][0]["variants"], dict)
    assert too_many.status_code == 422
    service.close()


def test_game_list_shows_pending_then_settled_results(
    live_chain: Any, chain_match: Any, mine_block: Any, miner_keys: dict[str, Any]
) -> None:
    """A proof in the pool lists as pending; once mined the row carries the result."""
    chain = live_chain.chain
    match = chain_match(chain, epoch=3)
    service = NodeService(
        params=chain.params,
        chain=chain,
        mempool=Mempool(params=chain.params, tip_state=chain.state, book=chain.book),
    )
    service.mempool.add_proof(match.proof)
    with _client(service) as client:
        pending_page = client.get("/v1/games").json()
        pending_view = client.get(f"/v1/games/{match.proof.game_hash}").json()
    pending = pending_page["games"]
    assert pending_page["total"] == 1
    assert pending_page["pending"] == 1
    assert [row["game_hash"] for row in pending] == [match.proof.game_hash]
    assert pending_view["variant"] == match.proof.variant
    assert pending[0]["in_mempool"] is True
    assert pending[0]["height"] is None
    assert pending[0]["result"] == match.proof.result
    assert pending[0]["variant"] == match.proof.variant

    mine_block(chain, miner_keys[match.proof.winner], proofs=(match.proof,))
    service.mempool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    with _client(service) as client:
        settled_page = client.get("/v1/games").json()
        older_page = client.get(f"/v1/games?before_height={chain.height}").json()
    settled = settled_page["games"]
    older = older_page["games"]
    assert settled_page["total"] == 1
    assert settled_page["pending"] == 0
    assert older_page["total"] == 1
    assert older_page["pending"] == 0
    assert [row["game_hash"] for row in settled] == [match.proof.game_hash]
    row = settled[0]
    assert row["height"] == chain.height
    assert row["in_mempool"] is False
    assert row["winner"] == match.proof.winner
    assert row["loser"] == match.proof.loser
    assert row["winner_seat"] == match.proof.winner_seat
    assert row["termination"] == match.proof.termination
    assert row["plies"] == match.proof.plies
    assert row["epoch"] == match.proof.epoch
    assert row["match_id"] == match.proof.match_id
    assert row["variant"] == match.proof.variant
    assert older == []
    service.close()


def test_game_list_totals_cover_the_whole_chain_not_one_page(
    live_chain: Any, chain_match: Any
) -> None:
    """``total``/``pending`` do not shrink to a page or follow its cursor."""
    chain = live_chain.chain
    match = chain_match(chain, epoch=3)
    service = NodeService(
        params=chain.params,
        chain=chain,
        mempool=Mempool(params=chain.params, tip_state=chain.state, book=chain.book),
    )
    for suffix, height in (("11", 1), ("22", 2), ("33", 3)):
        game_hash = suffix * 32
        service.chain.state.proofs[game_hash] = ProofRecord(
            proof_id=f"proof-{suffix}",
            game_hash=game_hash,
            height=height,
            winner=MINER_ADDRESS,
        )
    service.mempool.add_proof(match.proof)
    with _client(service) as client:
        first = client.get("/v1/games?limit=1").json()
        older = client.get("/v1/games?limit=1&before_height=3").json()
    assert first["total"] == 4
    assert first["pending"] == 1
    assert [row["in_mempool"] for row in first["games"]] == [True, False]
    assert [row["height"] for row in older["games"]] == [2]
    assert older["total"] == 4
    assert older["pending"] == 1
    service.close()


def test_game_list_cursor_breaks_a_height_tie() -> None:
    """The game cursor breaks a height tie, so a block's proofs page exactly.

    A block can settle several proofs. Paging by height alone would drop every
    game after the first one in that block; ``before_game_hash`` is the
    tie-break that makes the next page start where the last one stopped. The
    records are seeded directly: the point here is the list cursor, not mining.
    """
    service = _node()
    for suffix in ("11", "22", "33"):
        game_hash = suffix * 32
        service.chain.state.proofs[game_hash] = ProofRecord(
            proof_id=f"proof-{suffix}",
            game_hash=game_hash,
            height=1,
            winner=MINER_ADDRESS,
        )
    with _client(service) as client:
        everything = client.get("/v1/games?limit=200").json()["games"]
        first = client.get("/v1/games?limit=1").json()["games"]
        cursor = first[0]
        rest = client.get(
            f"/v1/games?limit=200&before_height={cursor['height']}"
            f"&before_game_hash={cursor['game_hash']}"
        ).json()["games"]
        height_only = client.get(f"/v1/games?before_height={cursor['height']}").json()["games"]
    assert [row["game_hash"] for row in everything] == ["11" * 32, "22" * 32, "33" * 32]
    assert [row["game_hash"] for row in first] == [everything[0]["game_hash"]]
    assert [row["game_hash"] for row in rest] == [row["game_hash"] for row in everything[1:]]
    assert height_only == []
    service.close()


def test_game_list_rejects_an_empty_cursor_hash() -> None:
    """An empty hash is a caller bug, not a cursor that happens to match."""
    with _client(_node()) as client:
        response = client.get("/v1/games?before_height=1&before_game_hash=")
    assert response.status_code == 422


def test_game_pgn_route_serves_the_proof_body(
    live_chain: Any, chain_match: Any, mine_block: Any, miner_keys: dict[str, Any]
) -> None:
    """``GET /v1/games/{hash}/pgn`` quotes the proof, transcript or not.

    The moves live in the proof body, so the game page can show the PGN for a
    match this node never cached; once mined the same body still answers.
    """
    chain = live_chain.chain
    match = chain_match(chain, epoch=3)
    service = NodeService(
        params=chain.params,
        chain=chain,
        mempool=Mempool(params=chain.params, tip_state=chain.state, book=chain.book),
    )
    service.mempool.add_proof(match.proof)
    with _client(service) as client:
        pending = client.get(f"/v1/games/{match.proof.game_hash}/pgn")
        unknown = client.get("/v1/games/unknown/pgn")
    assert pending.status_code == 200, pending.text
    assert pending.json() == {
        "game_hash": match.proof.game_hash,
        "network": "devnet",
        "pgn": match.proof.pgn,
    }
    assert unknown.status_code == 404

    mine_block(chain, miner_keys[match.proof.winner], proofs=(match.proof,))
    service.mempool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    with _client(service) as client:
        settled = client.get(f"/v1/games/{match.proof.game_hash}/pgn").json()
    assert settled["pgn"] == match.proof.pgn
    service.close()


def test_ratings_routes_are_derived_from_settled_proofs(
    live_chain: Any, chain_match: Any, mine_block: Any, miner_keys: dict[str, Any]
) -> None:
    """A rating is replayed from settled proofs, never submitted by a miner."""
    chain = live_chain.chain
    match = chain_match(chain, epoch=3)
    mine_block(chain, miner_keys[match.proof.winner], proofs=(match.proof,))
    service = NodeService(
        params=chain.params,
        chain=chain,
        mempool=Mempool(params=chain.params, tip_state=chain.state, book=chain.book),
    )
    unrated = encode_address(hybrid_keypair_from_seed(bytes([9]) * 32).public_key_bytes, DEVNET)
    with _client(service) as client:
        board = client.get("/v1/ratings").json()
        capped = client.get("/v1/ratings?limit=1").json()
        detail = client.get(f"/v1/ratings/{match.proof.winner}").json()
        prior = client.get(f"/v1/ratings/{unrated}")
        invalid = client.get("/v1/ratings/not-an-address")
    assert board["network"] == "devnet"
    assert board["algorithm"] == "glicko-2"
    assert board["rating_period"] == "epoch"
    assert board["games"] == 1
    assert [row["rank"] for row in board["miners"]] == [1, 2]
    assert board["miners"][0]["address"] == match.proof.winner
    assert board["distribution"]["rated"] == 2
    assert sum(bucket["count"] for bucket in board["distribution"]["buckets"]) == 2
    assert capped["miners"] == board["miners"][:1]
    assert detail["rank"] == 1
    assert detail["games"] == 1
    assert detail["wins"] == 1 and detail["losses"] == 0
    assert detail["history"][-1]["games"] == 1
    assert detail["history"][-1]["rating"] == detail["rating"]
    assert detail["variant"] == "standard"
    assert all(row["variant"] == "standard" for row in board["miners"])
    assert prior.status_code == 200
    assert prior.json()["rating"] == 1500.0
    assert prior.json()["rank"] is None
    assert prior.json()["history"] == []
    assert invalid.status_code == 400
    service.close()


def test_ratings_on_a_genesis_only_node_are_empty() -> None:
    service = _node()
    with _client(service) as client:
        board = client.get("/v1/ratings").json()
    assert board["miners"] == []
    assert board["rated_epochs"] == 0
    assert board["distribution"]["rated"] == 0
    assert board["distribution"]["mean"] == 0.0
    assert sum(bucket["count"] for bucket in board["distribution"]["buckets"]) == 0
    service.close()


def test_a_built_explorer_is_served_next_to_the_api(tmp_path: Path) -> None:
    """``web_root`` mounts a static client without shadowing the JSON API."""
    (tmp_path / "index.html").write_text("<!doctype html><title>explorer</title>", encoding="utf-8")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    service = _node()
    with client_for(create_app(service, web_root=tmp_path)) as client:
        page = client.get("/")
        asset = client.get("/assets/app.js")
        api = client.get("/v1/status")
    assert page.status_code == 200
    assert "explorer" in page.text
    assert asset.status_code == 200
    assert api.json()["network"] == "devnet"
    service.close()


def test_web_dist_root_honours_the_environment_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A container points ``SCCP_WEB_DIST`` at whatever it built."""
    from sccp.node.app import WEB_DIST_ENV, web_dist_root

    monkeypatch.setenv(WEB_DIST_ENV, str(tmp_path))
    assert web_dist_root() is None
    (tmp_path / "index.html").write_text("<!doctype html>", encoding="utf-8")
    assert web_dist_root() == tmp_path


# --- the OpenAPI contract ---------------------------------------------------


def _contract() -> dict[str, Any]:
    """The current schema, without prose or the package-version-dependent info."""
    return openapi_contract(create_app(NodeService.open(DEVNET)))


def test_policy_route_reports_node_limits_separately_from_consensus() -> None:
    service = _node()
    with _client(service) as client:
        payload = client.get("/v1/policy").json()
        params = client.get("/v1/params").json()
    assert payload["network"] == "devnet"
    assert payload["min_fee"] == params["min_fee"]
    assert payload["max_mempool_bytes"] == service.mempool.max_bytes
    assert payload["max_proof_bytes"] == service.mempool.max_proof_bytes
    assert payload["max_pending_per_sender"] == service.mempool.max_per_sender
    assert payload["fee_per_byte"] == service.mempool.fee_per_byte
    assert payload["max_request_bytes"] >= params["max_block_bytes"]
    assert payload["write_rate_per_second"] > 0 and payload["write_burst"] > 0
    assert payload["read_rate_per_second"] > 0 and payload["read_burst"] > 0
    # These knobs are policy, so they must not have leaked into /v1/params.
    for key in (
        "max_mempool_bytes",
        "max_proof_bytes",
        "max_pending_per_sender",
        "fee_per_byte",
        "write_rate_per_second",
        "read_rate_per_second",
    ):
        assert key not in params
    service.close()


def test_an_oversized_request_body_is_refused_before_it_is_parsed() -> None:
    service = _node()
    cap = service.params.max_tx_bytes
    with _client(service) as client:
        declared = client.post(
            "/v1/tx",
            content=b"x" * (cap + 1),
            headers={"content-type": "application/json"},
        )
        assert declared.status_code == 413
        assert str(cap) in declared.json()["detail"]

        # A body with no declared length is counted as it streams.
        def body() -> Any:
            yield b"{" + b" " * 4096
            yield b" " * (2 * 1024 * 1024)

        streamed = client.post(
            "/v1/gossip",
            content=body(),
            headers={"content-type": "application/json"},
        )
        assert streamed.status_code == 413
        # Cheap reads stay uncapped by either guard, even after that flood.
        assert client.get("/v1/status").status_code == 200
        assert client.get("/v1/headers").status_code == 200
    service.close()


def test_a_transaction_within_the_networks_own_size_cap_reaches_the_parser() -> None:
    """The transport cap follows ``max_tx_bytes``, not the 32 KiB floor.

    A hybrid-signed claim runs to tens of KiB. With ``/v1/tx`` pinned at 32 KiB
    every claim on testnet was refused with ``413`` before the mempool saw it,
    so no game could settle and the chain sat at one height. A body the chain
    itself accepts must reach the route that parses it.
    """
    service = _node()
    assert service.params.max_tx_bytes > 32 * 1024
    body = b'{"padding":"' + b"x" * (64 * 1024) + b'"}'
    with _client(service) as client:
        response = client.post(
            "/v1/tx",
            content=body,
            headers={"content-type": "application/json"},
        )
    # Not a transaction, so the parser refuses it -- but the transport must not.
    assert response.status_code != 413
    assert response.status_code < 500
    service.close()


def test_a_request_never_enters_fastapis_opentelemetry_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A FastAPI/OpenTelemetry skew must not be able to break every route.

    FastAPI 0.162's native telemetry called ``opentelemetry._logs.get_logger``
    with positional arguments; ``opentelemetry-api`` 1.46.0 made them keyword-only,
    so every request that entered the hook raised ``TypeError`` -- 144 tests in CI
    while the same commit passed locally on 1.45.2. sccp emits no OpenTelemetry,
    so every app opts out (``sccp.telemetry``). This fakes an *installed* provider
    -- the only way the hook turns itself on -- and then refuses the hook's entry
    point: the request still has to be served.

    The probe is the middleware, not the OpenTelemetry names inside it: FastAPI
    0.165 moved those (the module-level ``_logs`` a previous version of this test
    named is gone), so a test bound to them fails on upgrade instead of on the
    behaviour it guards.
    """
    from fastapi import FastAPI
    from fastapi.telemetry import _asgi

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the request entered FastAPI's OpenTelemetry path")

    monkeypatch.setattr(_asgi, "_unconfigured", lambda provider: False)
    monkeypatch.setattr(_asgi.NativeTelemetry, "__call__", refuse)

    # Positive control: an app that does not opt out does enter the hook, so a
    # served request below means the opt-out did the work, not a dead probe.
    with pytest.raises(AssertionError, match="OpenTelemetry"), client_for(FastAPI()) as armed:
        armed.get("/")

    service = _node()
    with _client(service) as client:
        assert client.get("/v1/status").status_code == 200
    service.close()


def test_the_proof_routes_are_rate_limited_per_client() -> None:
    """Proof reads cost CPU, so they spend their own tokens (audit M-03).

    A proof walks the trie or hashes a body, which is work a caller can ask for
    faster than the node can answer. The budget is separate from the write
    guard's, so a wallet syncing and proving does not spend both on the same
    requests, and the headers route keeps paging freely.
    """
    service = _node()
    service.read_guard.burst = 2
    service.read_guard.rate = 0.001
    with _client(service) as client:
        for _ in range(2):
            assert client.get(f"/v1/state/proof/{FAUCET_ADDRESS}").status_code == 200
        refused = client.get(f"/v1/body/proof/{'00' * 32}")
        headers = client.get("/v1/headers")
    assert refused.status_code == 429
    assert "too many requests" in refused.json()["detail"]
    assert int(refused.headers["retry-after"]) >= 1
    assert headers.status_code == 200, "paging must not be charged to the proof budget"
    service.close()


def test_the_write_routes_are_rate_limited_per_client() -> None:
    service = _node()
    service.guard.burst = 2
    service.guard.rate = 0.001
    addresses = [
        encode_address(hybrid_keypair_from_seed(bytes([index]) * 32).public_key_bytes, DEVNET)
        for index in range(1, 4)
    ]
    with _client(service) as client:
        for address in addresses[:2]:
            granted = client.post("/v1/faucet", json={"address": address})
            assert granted.status_code == 200, granted.text
        refused = client.post("/v1/faucet", json={"address": addresses[2]})
    assert refused.status_code == 429
    assert "too many requests" in refused.json()["detail"]
    assert int(refused.headers["retry-after"]) >= 1
    service.close()


def test_a_trusted_proxy_header_is_ignored_unless_it_is_opted_into(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sccp.node.abuse import TRUST_PROXY_ENV, RequestGuard, client_identity

    monkeypatch.delenv(TRUST_PROXY_ENV, raising=False)

    def proxied(peer: str) -> Request:
        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/v1/tx",
                "headers": [(b"x-forwarded-for", b"1.2.3.4, 5.6.7.8")],
                "client": (peer, 4242),
            }
        )

    # Header-controlled input is not an identity, so the socket address wins.
    assert client_identity(proxied("10.0.0.9")) == "10.0.0.9"
    monkeypatch.setenv(TRUST_PROXY_ENV, "1")
    # Behind the loopback terminator only the rightmost entry counts: the left
    # one is whatever the client wrote.
    assert client_identity(proxied("127.0.0.1")) == "5.6.7.8"
    # A caller that reaches the port directly still cannot choose its bucket.
    assert client_identity(proxied("10.0.0.9")) == "10.0.0.9"
    guard = RequestGuard(rate=1.0, burst=1)
    guard.take("1.2.3.4", now=0)
    assert guard.buckets["1.2.3.4"][0] == 0.0
    with pytest.raises(Exception, match="too many requests"):
        guard.take("1.2.3.4", now=0)
    guard.take("1.2.3.4", now=2)


def test_the_request_guard_forgets_clients_and_can_be_disabled() -> None:
    from sccp.node.abuse import RequestGuard

    guard = RequestGuard(rate=1.0, burst=2, max_clients=2)
    for client in ("a", "b", "c"):
        guard.take(client, now=0)
    # The table of buckets is bounded too: the least recently seen client goes.
    assert set(guard.buckets) == {"b", "c"}
    # A bucket that has refilled and sat still for a minute is dropped first.
    stale = RequestGuard(rate=1.0, burst=1, max_clients=1)
    stale.take("old", now=0)
    stale.buckets["old"] = (1.0, 0.0)
    stale.take("new", now=120)
    assert set(stale.buckets) == {"new"}
    # rate 0 disables the guard entirely, which is what a private node may want.
    off = RequestGuard(rate=0.0, burst=0)
    for _ in range(5):
        off.take("anyone", now=0)
    assert off.buckets == {}


def test_openapi_contract_has_not_changed() -> None:
    """A route, field or status code change must update the fixture on purpose."""
    expected = json.loads(OPENAPI_FIXTURE.read_text(encoding="utf-8"))
    assert _contract() == expected, (
        "the node API changed; regenerate tests/fixtures/openapi.json "
        "with scripts/make_openapi_fixture.py if the change is intended"
    )


def test_openapi_contract_requires_the_network_id() -> None:
    """Every top-level JSON response names its network (PROTOCOL.md section 14)."""
    schema = _contract()
    components = schema["components"]["schemas"]
    checked = 0
    for path, operations in schema["paths"].items():
        assert path.startswith("/v1/"), path
        for operation in operations.values():
            for code, response in operation["responses"].items():
                if not code.startswith("2"):
                    continue  # 422/404/400 carry the shared error envelope
                body = response.get("content", {}).get("application/json", {}).get("schema")
                if not body or "$ref" not in body:
                    continue
                model = components[body["$ref"].rsplit("/", 1)[-1]]
                while model.get("type") == "array":
                    model = components[model["items"]["$ref"].rsplit("/", 1)[-1]]
                if "certificate" in model.get("properties", {}):
                    # A transcript's certificate names the network; the wire
                    # format is signed as a certificate, not as a transcript.
                    assert "network" in components["MatchCertificate"]["properties"]
                    checked += 1
                    continue
                assert "network" in model.get("properties", {}), path
                checked += 1
    assert checked >= 12


# --- the generated documentation -------------------------------------------


def test_the_swagger_ui_the_spec_and_redoc_are_served() -> None:
    """FastAPI generates all three; nothing else has to be deployed for them."""
    service = _node()
    app = create_app(service)
    with client_for(app) as client:
        spec = client.get("/openapi.json")
        docs = client.get("/docs")
        redoc = client.get("/redoc")
    service.close()
    assert spec.status_code == 200
    assert spec.json()["info"]["title"] == "sccp node (devnet)"
    assert "PROTOCOL.md" in spec.json()["info"]["description"]
    assert docs.status_code == 200
    assert docs.headers["content-type"].startswith("text/html")
    assert "/openapi.json" in docs.text
    assert redoc.status_code == 200
    assert "/openapi.json" in redoc.text


def test_the_explorer_mount_does_not_shadow_the_documentation(tmp_path: Path) -> None:
    """The explorer is mounted at ``/``, so ``/docs`` could have been swallowed."""
    (tmp_path / "index.html").write_text("<!doctype html><title>explorer</title>", encoding="utf-8")
    service = _node()
    with client_for(create_app(service, web_root=tmp_path)) as client:
        docs = client.get("/docs")
        spec = client.get("/openapi.json")
    service.close()
    assert docs.status_code == 200
    assert "swagger-ui" in docs.text
    assert spec.status_code == 200


def test_drand_rounds_are_served_only_when_the_node_has_a_feed() -> None:
    """A node with no feed says so (404) instead of inventing a round.

    Serving a verified round is what lets a miner behind an egress firewall
    attest correctly, so the route must exist; a node that was never given a
    feed answering ``404`` is what keeps "no egress" from becoming "wrong
    beacon".
    """
    service = _node()
    with _client(service) as client:
        missing = client.get("/v1/drand/1")
        assert missing.status_code == 404

    class _Feed:
        def round(self, round_number: int) -> DrandRound:
            return DrandRound(
                network=DEVNET.network_id,
                round=round_number,
                signature=(
                    "b55e7cb2d5c613ee0b2e28d6750aabbb78c39dcc96bd9d38c2c2e12198df9557"
                    "1de8e8e402a0cc48871c7089a2b3af4b"
                ),
                randomness="1466a6cd24e327188770752f6134001c64d6efcc590ccc26b721611ad96f165a",
            )

        def close(self) -> None:
            return None

    service.drand = _Feed()  # type: ignore[assignment]
    with _client(service) as client:
        served = client.get("/v1/drand/1")
        assert served.status_code == 200
        assert served.json()["round"] == 1
        assert client.get("/v1/drand/0").status_code == 404
    service.close()


def test_every_route_is_documented_and_grouped() -> None:
    """An untagged route would fall outside every Swagger section."""
    service = _node()
    app = create_app(service)
    schema = app.openapi()
    registered = {
        route.path
        for route in app.routes
        if isinstance(route, APIRoute) and route.path.startswith("/v1/")
    }
    service.close()
    documented = {path for path in schema["paths"] if path.startswith("/v1/")}
    assert documented == registered
    assert [tag["name"] for tag in schema["tags"]] == [tag["name"] for tag in OPENAPI_TAGS]
    sections = {tag["name"] for tag in OPENAPI_TAGS}
    for path, operations in schema["paths"].items():
        for operation in operations.values():
            assert operation.get("tags"), path
            assert set(operation["tags"]) <= sections, path


def test_the_pinned_contract_carries_no_documentation_prose() -> None:
    """Grouping and prose may change freely; the wire format may not."""
    schema = _contract()
    assert "tags" not in schema
    for path, operations in schema["paths"].items():
        for operation in operations.values():
            assert "tags" not in operation, path
            assert "summary" not in operation, path
            assert "description" not in operation, path
