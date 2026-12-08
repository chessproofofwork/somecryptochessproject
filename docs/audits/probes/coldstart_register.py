"""Probe: during the bootstrap window, can the first miner register (step 1 of the
'intended' pipeline)? Registration is itself a fee-paying transaction."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
"""The repository root: this file lives in docs/audits/probes/."""
sys.path.insert(0, str(ROOT / "src"))

from sccp.chain.block import bootstrap_end_height
from sccp.chain.chain import Chain
from sccp.chain.genesis import parse_genesis_document
from sccp.chain.mempool import Mempool
from sccp.chain.tx import _onboarding_sponsored, onboarding_reserve_address, sign_transaction
from sccp.config import MAINNET, format_coins
from sccp.crypto.address import encode_address
from sccp.crypto.pq import hybrid_keypair_from_seed
from sccp.miner.block_builder import BlockBuilder
from sccp.protocol.models import Transaction, TxType

params = MAINNET.model_copy(update={"genesis_hash": None, "drand_chain": None, "seal_bits": 0})
document = json.loads((ROOT / "genesis/mainnet.json").read_text())
document.pop("hash", None)
block, state = parse_genesis_document(params, document)
chain = Chain(params=params, genesis_block=block, genesis_state=state)

keypair = hybrid_keypair_from_seed(bytes([7]) * 32)
me = encode_address(keypair.public_key_bytes, params)
reserve = onboarding_reserve_address(params)


def make_register(nonce: int = 0) -> Transaction:
    return sign_transaction(
        keypair,
        Transaction(
            network=params.network_id,
            type=TxType.REGISTER,
            sender=me,
            nonce=nonce,
            fee=params.min_fee,
            payload={"public_key": keypair.public_key_hex, "engine": "stockfish"},
        ),
    )


def attempt(label: str) -> None:
    tx = make_register()
    sponsored = _onboarding_sponsored(chain.state, params, tx, chain.height + 1)
    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    try:
        pool.add_transaction(tx)
        outcome = "ADMITTED into the mempool"
    except Exception as exc:  # noqa: BLE001
        outcome = f"refused: {type(exc).__name__}: {exc}"
    account = chain.state.account(me)
    print(f"{label}: height={chain.height} sponsored={sponsored} -> {outcome}")
    print(f"   balance={account.balance} immature={account.immature} fee={params.min_fee}")


attempt("register at genesis")
print("reserve at genesis:", chain.state.account(reserve).balance)

# Mine the whole bootstrap window with the real builder (proofless blocks).
stamp = block.header.timestamp + 1
while chain.height < bootstrap_end_height(params):
    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    candidate = BlockBuilder(params=params, chain=chain, mempool=pool, keypair=keypair).build(
        timestamp=stamp
    )
    assert candidate is not None
    chain.add_block(candidate)
    stamp += params.target_block_seconds

attempt("register at end of window")
print("reserve at end of window:", chain.state.account(reserve).balance)
first_credit = chain.state.account(me).coinbase_queue[0]
print(
    "first coinbase credited at height",
    first_credit[0],
    "-> spendable at height",
    first_credit[0] + params.coinbase_maturity,
    f"({format_coins(first_credit[1])} ZQWX)",
)
print("bootstrap window ends at height", bootstrap_end_height(params))
print("gap in blocks:", first_credit[0] + params.coinbase_maturity - bootstrap_end_height(params) - 1)
