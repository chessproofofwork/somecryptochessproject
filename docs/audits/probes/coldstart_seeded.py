"""Probe 2: the reserve works only after a funded account pays a fee."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
"""The repository root: this file lives in docs/audits/probes/."""
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "src"))

from sccp.chain.block import bootstrap_end_height  # noqa: E402
from sccp.chain.chain import Chain  # noqa: E402
from sccp.chain.genesis import parse_genesis_document  # noqa: E402
from sccp.chain.mempool import Mempool  # noqa: E402
from sccp.chain.tx import (  # noqa: E402
    _onboarding_sponsored,
    onboarding_reserve_address,
)
from sccp.config import MAINNET  # noqa: E402
from sccp.crypto.address import encode_address  # noqa: E402
from sccp.crypto.pq import hybrid_keypair_from_seed  # noqa: E402
from sccp.miner.block_builder import BlockBuilder  # noqa: E402
from sccp.protocol.models import TxType  # noqa: E402
from sccp.wallet.service import WalletService  # noqa: E402

params = MAINNET.model_copy(update={"genesis_hash": None, "drand_chain": None, "seal_bits": 0})

miner_key = hybrid_keypair_from_seed(bytes([7]) * 32)
miner = encode_address(miner_key.public_key_bytes, params)
payer_key = hybrid_keypair_from_seed(bytes([9]) * 32)
payer = encode_address(payer_key.public_key_bytes, params)
newcomer_key = hybrid_keypair_from_seed(bytes([11]) * 32)
newcomer = encode_address(newcomer_key.public_key_bytes, params)

document = json.loads((ROOT / "genesis/mainnet.json").read_text())
document.pop("hash", None)
document["allocations"] = [
    {
        "address": miner,
        "public_key": miner_key.public_key_bytes.hex(),
        "amount": 1_000 * 100_000_000,
    },
    {
        "address": payer,
        "public_key": payer_key.public_key_bytes.hex(),
        "amount": 100 * 100_000_000,
    },
]
block, state = parse_genesis_document(params, document)
chain = Chain(params=params, genesis_block=block, genesis_state=state)

print("bootstrap_end_height:", bootstrap_end_height(params))


def mine(txs=(), timestamp=None):
    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    for tx in txs:
        pool.add_transaction(tx)
    builder = BlockBuilder(params=params, chain=chain, mempool=pool, keypair=miner_key)
    built = builder.build(timestamp=timestamp)
    if built is None:
        raise SystemExit(f"builder refused at height {chain.height + 1}")
    chain.add_block(built)
    return built


stamp = block.header.timestamp + 1
mine(timestamp=stamp)
stamp += params.target_block_seconds
for _ in range(10):
    wallet = WalletService(params, chain.state)
    dust = wallet.build_transfer(payer_key, miner, 1, fee=params.min_fee)
    mine([dust], timestamp=stamp)
    stamp += params.target_block_seconds
reserve = onboarding_reserve_address(params)
print("reserve balance:", chain.state.account(reserve).balance, "min_fee:", params.min_fee)

# A zero-balance newcomer's onboarding fee, decided by the validator helper.
from sccp.protocol.models import Transaction  # noqa: E402

probe = Transaction(
    network=params.network_id,
    type=TxType.REGISTER,
    sender=newcomer,
    nonce=0,
    fee=params.min_fee,
    payload={"public_key": newcomer_key.public_key_bytes.hex()},
)
print("newcomer spendable:", chain.state.account(newcomer).balance)
print(
    "reserve sponsors the newcomer:",
    _onboarding_sponsored(chain.state, params, probe, chain.height),
)
