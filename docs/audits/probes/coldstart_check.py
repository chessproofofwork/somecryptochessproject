"""Probe: can a premine-free mainnet-shaped chain produce block 80 by itself?"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
"""The repository root: this file lives in docs/audits/probes/."""
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "src"))

from sccp.chain.block import bootstrap_end_height, required_proofs  # noqa: E402
from sccp.chain.chain import Chain  # noqa: E402
from sccp.chain.genesis import parse_genesis_document  # noqa: E402
from sccp.chain.mempool import Mempool  # noqa: E402
from sccp.chess.openings import OpeningBook  # noqa: E402
from sccp.config import MAINNET  # noqa: E402
from sccp.crypto.address import encode_address  # noqa: E402
from sccp.crypto.pq import hybrid_keypair_from_seed  # noqa: E402
from sccp.miner.block_builder import BlockBuilder  # noqa: E402

# Same economics, chain-mechanics only: no drand (offline), zero seal work so the
# probe is about the proof/maturity arithmetic, not about hashing.
params = MAINNET.model_copy(update={"genesis_hash": None, "drand_chain": None, "seal_bits": 0})

document = json.loads((ROOT / "genesis/mainnet.json").read_text())
document.pop("hash", None)
block, state = parse_genesis_document(params, document)
chain = Chain(params=params, genesis_block=block, genesis_state=state)

keypair = hybrid_keypair_from_seed(bytes([7]) * 32)
address = encode_address(keypair.public_key_bytes, params)
print("miner", address)
print("genesis accounts:", len(chain.state.accounts))
print("reserve balance:", chain.state.account(
    __import__("sccp.chain.tx", fromlist=["onboarding_reserve_address"]).onboarding_reserve_address(params)
).balance)
print("bootstrap_end_height:", bootstrap_end_height(params), "coinbase_maturity:", params.coinbase_maturity)

stamp = block.header.timestamp + 1
while chain.height < bootstrap_end_height(params):
    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    builder = BlockBuilder(params=params, chain=chain, mempool=pool, keypair=keypair)
    tip = chain.height
    candidate = builder.build(timestamp=stamp)
    if candidate is None:
        print(f"builder refused at height {tip + 1} during bootstrap")
        break
    chain.add_block(candidate)
    stamp += params.target_block_seconds
else:
    h = chain.height
    account = chain.state.account(address)
    print(f"tip={h} required_proofs={required_proofs(params, h + 1, params.wins_required)}")
    print(f"spendable={account.balance} immature={account.immature} queue={len(account.coinbase_queue)}")
    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    builder = BlockBuilder(params=params, chain=chain, mempool=pool, keypair=keypair)
    print("next block built?:", builder.build(timestamp=stamp) is not None)

# Could the only miner fund the heartbeat transaction block 80 needs?
from sccp.chain.tx import sign_transaction  # noqa: E402
from sccp.protocol.models import Transaction, TxType  # noqa: E402

other = encode_address(hybrid_keypair_from_seed(bytes([8]) * 32).public_key_bytes, params)
tx = Transaction(
    network=params.network_id,
    type=TxType.TRANSFER,
    sender=address,
    nonce=0,
    fee=params.min_fee,
    payload={"to": other, "amount": 1, "public_key": keypair.public_key_bytes.hex()},
)
tx = sign_transaction(keypair, tx)
pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
try:
    pool.add_transaction(tx)
    print("heartbeat tx admitted")
except Exception as exc:  # noqa: BLE001
    print(f"heartbeat tx refused: {type(exc).__name__}: {exc}")
