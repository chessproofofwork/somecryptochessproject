"""Probe 4: the GA-12-01 fix, measured on a chain whose genesis funds nobody.

Probes 1-3 (``coldstart_check.py``, ``coldstart_seeded.py``,
``coldstart_register.py``) are the record of the bug against commit ``6524f24``.
This one runs the same two scenarios against the fixed rule set and shows the
difference in one transcript:

* with ``bootstrap_covers_maturity`` off (the pre-fix window, 79 blocks on
  mainnet) the chain still stops dead at height 80 with 3,950 immature ZQWX and
  nothing to pay a fee with;
* with it on (the shipped mainnet parameters) the window runs to height 101, the
  coin credited at height 1 is spendable at the tip, the same ``register`` is
  accepted, and a heartbeat carries the ledger past the window on the miner's
  own fee-paying transfers.

Chain mechanics only: drand off (offline), zero seal work, genesis hash
unpinned (the pin names the shipped rule set, which includes this ledger only
because it is the same one). Nothing about the economics is changed -- no
allocation is added anywhere.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src"))

from sccp.chain.block import bootstrap_end_height, required_proofs  # noqa: E402
from sccp.chain.chain import Chain  # noqa: E402
from sccp.chain.genesis import genesis_document, parse_genesis_document  # noqa: E402
from sccp.chain.mempool import Mempool  # noqa: E402
from sccp.chain.tx import onboarding_reserve_address  # noqa: E402
from sccp.config import MAINNET, NetworkParams, format_coins  # noqa: E402
from sccp.crypto.address import encode_address  # noqa: E402
from sccp.crypto.pq import hybrid_keypair_from_seed  # noqa: E402
from sccp.miner.block_builder import BlockBuilder  # noqa: E402
from sccp.wallet.service import WalletService  # noqa: E402


def _chain(params: NetworkParams) -> tuple[Chain, object, str]:
    """A chain with nothing at height 0 and one miner that owns nothing."""
    rules = params.model_copy(
        update={"genesis_hash": None, "drand_chain": None, "seal_bits": 0}
    )
    document = genesis_document(rules, timestamp=1_700_000_000, allocations=())
    block, state = parse_genesis_document(rules, document)
    keypair = hybrid_keypair_from_seed(bytes([7]) * 32)
    return (
        Chain(params=rules, genesis_block=block, genesis_state=state),
        keypair,
        encode_address(keypair.public_key_bytes, rules),
    )


def _mine(chain: Chain, keypair: object, *, txs: tuple[object, ...] = ()) -> object:
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    for tx in txs:
        pool.add_transaction(tx)
    block = BlockBuilder(
        params=chain.params, chain=chain, mempool=pool, keypair=keypair
    ).build(timestamp=chain.state.timestamps[-1] + 1)
    if block is None:
        return None
    chain.add_block(block)
    return block


def _mine_window(chain: Chain, keypair: object) -> None:
    while chain.height < bootstrap_end_height(chain.params):
        assert _mine(chain, keypair) is not None


def _report(label: str, params: NetworkParams) -> None:
    chain, keypair, miner = _chain(params)
    window = bootstrap_end_height(chain.params)
    print(f"\n--- {label}")
    print(
        f"bootstrap_covers_maturity={chain.params.bootstrap_covers_maturity} "
        f"window={window} maturity={chain.params.coinbase_maturity} "
        f"first spendable={1 + chain.params.coinbase_maturity}"
    )
    _mine_window(chain, keypair)
    account = chain.state.account(miner)
    print(
        f"tip={chain.height} required_proofs={required_proofs(chain.params, chain.height + 1, chain.params.wins_required)} "
        f"spendable={account.balance} ({format_coins(account.balance)} ZQWX) "
        f"immature={account.immature} ({format_coins(account.immature)} ZQWX)"
    )
    empty = _mine(chain, keypair)
    print(
        f"proofless block at {chain.height + 1} with an empty pool: "
        f"{'built' if empty is not None else 'refused'}"
    )
    wallet = WalletService(chain.params, chain.state)
    try:
        register = wallet.build_register(keypair, engine="stockfish")
        block = _mine(chain, keypair, txs=(register,))
        assert block is not None
    except Exception as exc:  # noqa: BLE001
        print(f"register at {chain.height + 1}: refused by {type(exc).__name__}: {exc}")
        return
    print(
        f"register mined at {block.header.height} (type={block.transactions[0].type.value}) "
        f"engine={chain.state.account(miner).engine} proofs={len(block.proofs)} "
        f"coinbase={block.coinbase.payload['amount']}"
    )
    other = encode_address(
        hybrid_keypair_from_seed(bytes([8]) * 32).public_key_bytes, chain.params
    )
    for _ in range(3):
        wallet = WalletService(chain.params, chain.state)
        transfer = wallet.build_transfer(keypair, other, 1, fee=chain.params.min_fee)
        block = _mine(chain, keypair, txs=(transfer,))
        assert block is not None
    reserve = chain.state.account(onboarding_reserve_address(chain.params)).balance
    print(
        f"tip={chain.height} after 3 heartbeat blocks; "
        f"reserve={reserve} ({format_coins(reserve)} ZQWX) "
        f"newcomer={chain.state.account(other).balance}"
    )


def main() -> int:
    # The pre-fix rule set: only the window changes, so the contrast is the fix.
    _report("window without the maturity floor (what 6524f24 did)", MAINNET.model_copy(
        update={"bootstrap_covers_maturity": False}
    ))
    _report("window with the maturity floor (shipped mainnet)", MAINNET)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
