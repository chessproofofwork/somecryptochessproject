"""Cold start: a chain with no premine must carry itself past its own window.

GA-12-01 (docs/audits/GOAL_ALIGNMENT_12_8_26.md): the proofless bootstrap window
used to end at the last block of the first realizable matchable epoch - height 79
on mainnet - while the first coinbase any chain can *spend* arrives only at
``1 + coinbase_maturity``, which is height 101 there. Blocks 80-100 therefore
owed ``wins_required`` proofs at a height where no account could pay the fee of
the ``register``/``availability``/``reveal`` transactions that build a roster, so
a chain with no premine stopped 21 blocks short of its own first coin and the
onboarding reserve never filled either (it only receives a slice of fees already
paid).

These tests mine from genesis with the real builder and validator and nothing at
height 0: nothing is allocated, so the only balance that can ever appear is a
subsidy the chain mined itself.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sccp.chain.block import block_subsidy, bootstrap_end_height, required_proofs
from sccp.chain.chain import Chain
from sccp.chain.genesis import genesis_document, parse_genesis_document
from sccp.chain.mempool import Mempool
from sccp.config import DEVNET, MAINNET, NETWORKS, TESTNET, NetworkParams
from sccp.crypto.address import encode_address
from sccp.crypto.pq import hybrid_keypair_from_seed
from sccp.miner.block_builder import BlockBuilder
from sccp.protocol.models import TxType
from sccp.wallet.service import WalletService

GENESIS_DIR = Path(__file__).resolve().parents[2] / "genesis"
MINER_SEED = bytes([7]) * 32
"Fixed seed for the launch miner, so a failure reproduces exactly."
NEIGHBOUR_SEED = bytes([8]) * 32

PREMINE_FREE: tuple[tuple[str, NetworkParams], ...] = (
    ("mainnet", MAINNET),
    # The other public network's shape - five-block epochs, a maturity of 40 - as a
    # premine-free chain: the rule is a property of the parameters, not a mainnet
    # constant.
    ("testnet-shape", TESTNET.model_copy(update={"bootstrap_covers_maturity": True})),
)
"""``(id, params)`` for each premine-free rule set a launch can be built from."""

PREMINE_FREE_IDS = [name for name, _ in PREMINE_FREE]


def _premine_free(params: NetworkParams) -> tuple[Chain, Any, str]:
    """A chain whose genesis funds nobody: the launch case."""
    rules = params.model_copy(
        update={
            # No pinned hash and no pinned genesis document: the rules here are
            # the shipped ones plus zero seal work, because these tests are about
            # proof/maturity arithmetic rather than about hashing. The online
            # beacon is off for the same reason: nothing here reads one.
            "genesis_hash": None,
            "drand_chain": None,
            "drand_period_seconds": None,
            "drand_genesis_time": None,
            "seal_bits": 0,
        }
    )
    document = genesis_document(rules, timestamp=1_700_000_000, allocations=())
    block, state = parse_genesis_document(rules, document)
    keypair = hybrid_keypair_from_seed(MINER_SEED)
    address = encode_address(keypair.public_key_bytes, rules)
    return Chain(params=rules, genesis_block=block, genesis_state=state), keypair, address


def _mine(chain: Chain, keypair: Any, *, txs: tuple[Any, ...] = ()) -> Any:
    """Build, connect and return the next block (no proofs, no seal work)."""
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    for tx in txs:
        pool.add_transaction(tx)
    block = BlockBuilder(params=chain.params, chain=chain, mempool=pool, keypair=keypair).build(
        timestamp=chain.state.timestamps[-1] + 1
    )
    assert block is not None, f"the builder refused height {chain.height + 1}"
    chain.add_block(block)
    return block


def _mine_to_window(chain: Chain, keypair: Any) -> None:
    """Mine the whole proofless window, which is what a launch miner does first."""
    window = bootstrap_end_height(chain.params)
    while chain.height < window:
        block = _mine(chain, keypair)
        assert not block.proofs


def test_the_window_outlasts_the_first_spendable_coinbase() -> None:
    """The invariant: no block may owe a proof before a coin can pay for one.

    A proof needs a roster; a roster needs paid ``register``/``availability``/
    ``reveal`` transactions; a fee needs a spendable balance; the first spendable
    balance on a premine-free chain is the height-1 coinbase, unlocked at
    ``1 + coinbase_maturity``. So the window has to reach that height.
    """
    for _name, params in PREMINE_FREE:
        assert params.bootstrap_covers_maturity is True
        first_spendable = 1 + params.coinbase_maturity
        assert bootstrap_end_height(params) >= first_spendable
        assert required_proofs(params, first_spendable, params.wins_required) == 0
        assert (
            required_proofs(params, bootstrap_end_height(params) + 1, params.wins_required)
            == params.wins_required
        )
    # On mainnet the maturity floor is the binding bound: the epoch schedule alone
    # stops at 79 and the first spendable coin is at 101.
    assert bootstrap_end_height(MAINNET) == MAINNET.coinbase_maturity + 1 == 101
    assert required_proofs(MAINNET, 79, 3) == 0
    assert required_proofs(MAINNET, 101, 3) == 0
    assert required_proofs(MAINNET, 102, 3) == 3


def test_every_network_that_funds_nobody_at_genesis_outlasts_maturity() -> None:
    """The guard, stated over the shipped parameters rather than hand-listed.

    A genesis allocation can pay the first fee, which is why testnet and devnet
    keep the epoch-schedule-only window and hand their deploy stacks over at the
    first matchable epoch. A network that allocates nothing has no such bridge,
    and must not be allowed to set the floor aside.
    """
    funded: dict[str, bool] = {}
    for name, params in NETWORKS.items():
        document = json.loads((GENESIS_DIR / f"{name}.json").read_text(encoding="utf-8"))
        allocations = document["allocations"]
        funded[name] = bool(allocations)
        if allocations:
            continue
        assert params.bootstrap_covers_maturity is True, name
        assert bootstrap_end_height(params) > params.coinbase_maturity, name
    assert funded == {"mainnet": False, "testnet": True, "devnet": True}


@pytest.mark.parametrize("params", [p for _, p in PREMINE_FREE], ids=PREMINE_FREE_IDS)
def test_a_premine_free_chain_reaches_its_first_spendable_coinbase(params: NetworkParams) -> None:
    """Mine the window and find a spendable coin at the end of it.

    Before the fix this chain could not pass height 79 on mainnet: every unit it
    had mined was immature until 101, and it owed three proofs at 80.
    """
    chain, keypair, miner = _premine_free(params)
    assert chain.state.account(miner).balance == 0
    assert chain.state.minted == 0

    _mine_to_window(chain, keypair)

    account = chain.state.account(miner)
    expected = block_subsidy(params, 1, 0)
    assert chain.height == bootstrap_end_height(params) == 1 + params.coinbase_maturity
    # The coin credited at height 1 unlocked exactly here; everything later is
    # still immature.
    assert account.balance == expected
    assert account.immature == expected * (chain.height - 1)
    assert chain.state.minted == expected * chain.height


def _miner_fee_share(params: NetworkParams, height: int, fee: int) -> int:
    """What a heartbeat's coinbase keeps of one fee after the reserve/burn slices.

    Mirrors ``connect_block``: a proofless block mints no subsidy, so the coinbase
    is the fee less the slices the network routes to the onboarding reserve and
    burns (``block.py`` GA-11 accounting).
    """
    reserve = (
        fee * params.onboarding_rebate_bps // 10_000
        if params.onboarding_rebate_active(height)
        else 0
    )
    burn = fee * params.fee_burn_bps // 10_000 if params.fee_burn_active(height) else 0
    return fee - reserve - burn


@pytest.mark.parametrize("params", [p for _, p in PREMINE_FREE], ids=PREMINE_FREE_IDS)
def test_the_first_miner_can_register_once_its_coin_matures(params: NetworkParams) -> None:
    """Step 1 of the launch pipeline: ``register``, which is a fee-paying tx.

    Not during the window - the builder refuses a fee it cannot cover - but on
    the first block after it, which is what makes the window's length matter.
    """
    chain, keypair, miner = _premine_free(params)
    _mine_to_window(chain, keypair)

    wallet = WalletService(chain.params, chain.state)
    register = wallet.build_register(keypair, engine="stockfish")
    assert register.type == TxType.REGISTER
    assert register.fee >= chain.params.min_fee

    block = _mine(chain, keypair, txs=(register,))
    # Past the window a block without proofs must be a heartbeat: one fee-paying
    # transaction, and no subsidy - the miner keeps a share of the fee only, which
    # is two million times smaller than the subsidy a bootstrap block mints.
    assert not block.proofs
    assert [tx.type for tx in block.transactions] == [TxType.REGISTER]
    coinbase = block.coinbase
    assert coinbase is not None
    paid = _miner_fee_share(chain.params, block.header.height, register.fee)
    assert coinbase.payload["amount"] == paid
    assert paid < block_subsidy(chain.params, block.header.height, chain.state.minted)
    assert chain.state.account(miner).engine == "stockfish"


@pytest.mark.parametrize("params", [p for _, p in PREMINE_FREE], ids=PREMINE_FREE_IDS)
def test_the_chain_keeps_moving_after_the_window(params: NetworkParams) -> None:
    """One paid transaction per block carries the ledger until a roster can win.

    This is the state a launch spends its first hours in: the maturity floor gets
    the chain to a funded account, and heartbeats get it from there to the first
    epoch a roster can be matched in.
    """
    chain, keypair, miner = _premine_free(params)
    _mine_to_window(chain, keypair)
    other = encode_address(hybrid_keypair_from_seed(NEIGHBOUR_SEED).public_key_bytes, chain.params)

    # The miner registers first: a body transfer may not carry nonce 0 from the
    # block's own miner, which would imitate the coinbase (``_check_body``).
    register = WalletService(chain.params, chain.state).build_register(keypair, engine="stockfish")
    _mine(chain, keypair, txs=(register,))

    for _ in range(params.epoch_length):
        # A wallet reads the ledger it was built over, so it is rebuilt per block.
        wallet = WalletService(chain.params, chain.state)
        tx = wallet.build_transfer(keypair, other, 1, fee=chain.params.min_fee)
        block = _mine(chain, keypair, txs=(tx,))
        assert not block.proofs
        assert len(block.transactions) == 1
        assert (
            required_proofs(chain.params, chain.height, chain.params.wins_required)
            == chain.params.wins_required
        )
        coinbase = block.coinbase
        assert coinbase is not None
        assert coinbase.payload["amount"] == _miner_fee_share(
            chain.params, block.header.height, tx.fee
        )

    assert chain.state.account(miner).balance > 0
    assert chain.state.account(other).balance == params.epoch_length


def test_without_the_maturity_floor_the_chain_stalls_at_its_window() -> None:
    """The rule set this fix replaces, kept as the reproduction.

    Devnet is the one shipped network that sets the floor aside: its genesis
    funds the faucet, so a fee is always payable there. Take the same parameters,
    remove the premine, and the old rule stops the chain exactly one block past
    its window, holding an immature balance it cannot spend.
    """
    assert DEVNET.bootstrap_covers_maturity is False
    chain, keypair, miner = _premine_free(DEVNET)
    _mine_to_window(chain, keypair)

    account = chain.state.account(miner)
    assert account.balance == 0
    assert account.immature > 0
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    assert (
        BlockBuilder(params=chain.params, chain=chain, mempool=pool, keypair=keypair).build(
            timestamp=chain.state.timestamps[-1] + 1
        )
        is None
    )
