"""Recovery and premine-free onboarding controls.

Covers the coordinated recovery change in ``docs/design/ONBOARDING.md``:

* **B** -- the availability/reveal windows tolerate an irregular clock so a stall
  does not void a commitment or strand a newcomer.
* **C2** -- the protocol-owned onboarding reserve pays a zero-balance newcomer's
  first fees out of recycled block fees, never out of a premine.
* **A** lives with the difficulty schedule in ``test_chain_difficulty.py``.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from sccp.chain.block import minted_subsidy
from sccp.chain.chain import Chain
from sccp.chain.genesis import GenesisAllocation, build_genesis
from sccp.chain.mempool import Mempool
from sccp.chain.state import State
from sccp.chain.tx import (
    TxFailure,
    apply_transaction,
    onboarding_reserve_address,
    sign_transaction,
    validate_transaction,
)
from sccp.config import DEVNET, NetworkParams
from sccp.crypto.address import encode_address
from sccp.crypto.pq import HybridKeypair, hybrid_keypair_from_seed
from sccp.errors import TxValidationError
from sccp.miner.block_builder import BlockBuilder
from sccp.protocol.models import Transaction, TxType
from sccp.wallet.service import WalletService

START = 1_700_000_000
COINS = 100_000_000
HEIGHT = 5


def _recovery_params(**overrides: object) -> NetworkParams:
    """A devnet copy with the recovery controls enabled, rebuilt through validation."""
    document = DEVNET.model_dump()
    document.update({"availability_grace_epochs": 2, "onboarding_rebate_bps": 1_000})
    document["genesis_hash"] = None
    document.update(overrides)
    return NetworkParams.model_validate(document)


def _state(
    params: NetworkParams,
    keypair: HybridKeypair,
    *,
    balance: int = 1_000 * COINS,
    reserve: int = 0,
) -> State:
    state = State(params=params, height=HEIGHT - 1, timestamps=[START])
    account = state.ensure(encode_address(keypair.public_key_bytes, params))
    account.public_key = keypair.public_key_hex
    account.balance = balance
    if reserve:
        state.ensure(onboarding_reserve_address(params)).balance = reserve
    return state


def _register_tx(params: NetworkParams, keypair: HybridKeypair) -> Transaction:
    """A signed ``register`` from ``keypair`` for whatever balance that account has."""
    sender = encode_address(keypair.public_key_bytes, params)
    tx = Transaction(
        network=params.network_id,
        type=TxType.REGISTER,
        sender=sender,
        nonce=0,
        fee=params.min_fee,
        payload={"public_key": keypair.public_key_hex, "engine": "recovery-test"},
    )
    return sign_transaction(keypair, tx)


# --- B: window relaxation ----------------------------------------------------


def test_availability_may_target_a_later_epoch_within_grace() -> None:
    """A commitment can be a little late instead of missing its one exact epoch."""
    params = _recovery_params()
    alice = hybrid_keypair_from_seed(b"\x01" * 32)
    state = _state(params, alice)
    wallet = WalletService(params, state)
    base = wallet.build_availability(alice, nonce_secret="11" * 32)

    def at_epoch(epoch: int) -> Transaction:
        resigned = base.model_copy(
            update={"payload": {**base.payload, "epoch": epoch}, "signature": None}
        )
        return sign_transaction(alice, resigned)

    # current epoch 5, lead 2 -> nominal 7, grace 2 -> latest 9.
    validate_transaction(at_epoch(HEIGHT + 4), params, state, height=HEIGHT)
    with pytest.raises(TxValidationError) as too_far:
        validate_transaction(at_epoch(HEIGHT + 5), params, state, height=HEIGHT)
    assert too_far.value.reason is TxFailure.WINDOW
    with pytest.raises(TxValidationError) as too_soon:
        validate_transaction(at_epoch(HEIGHT + 1), params, state, height=HEIGHT)
    assert too_soon.value.reason is TxFailure.WINDOW


def test_reveal_is_valid_in_any_epoch_before_its_target() -> None:
    """A reveal no longer has to land in exactly epoch ``E-1``."""
    params = _recovery_params(availability_grace_epochs=0)
    alice = hybrid_keypair_from_seed(b"\x01" * 32)
    state = _state(params, alice)
    wallet = WalletService(params, state)

    commit = wallet.build_availability(alice, nonce_secret="11" * 32)
    apply_transaction(state, commit, height=HEIGHT)
    state.height = HEIGHT

    reveal = wallet.build_reveal(alice, "11" * 32)
    target = reveal.payload["epoch"]
    assert isinstance(target, int)
    # Two epochs early (E-2) is now acceptable: it is still before the epoch starts.
    validate_transaction(reveal, params, state, height=target - 2)
    # But once the epoch has begun its beacon is fixed and the reveal is too late.
    with pytest.raises(TxValidationError) as late:
        validate_transaction(reveal, params, state, height=target)
    assert late.value.reason is TxFailure.WINDOW


# --- C2: onboarding reserve --------------------------------------------------


def test_onboarding_reserve_pays_a_zero_balance_register_fee() -> None:
    params = _recovery_params()
    newcomer = hybrid_keypair_from_seed(b"\x07" * 32)
    state = _state(params, newcomer, balance=0, reserve=5 * params.min_fee)
    reserve_address = onboarding_reserve_address(params)
    reserve_before = state.account(reserve_address).balance

    tx = _register_tx(params, newcomer)
    validate_transaction(tx, params, state, height=HEIGHT)
    apply_transaction(state, tx, height=HEIGHT)

    # The newcomer pays nothing and the reserve, not the newcomer, is debited.
    assert state.account(tx.sender).balance == 0
    assert state.account(tx.sender).public_key == newcomer.public_key_hex
    assert state.account(reserve_address).balance == reserve_before - params.min_fee


def test_zero_balance_onboarding_is_refused_without_a_funded_reserve() -> None:
    params = _recovery_params()
    newcomer = hybrid_keypair_from_seed(b"\x07" * 32)
    state = _state(params, newcomer, balance=0, reserve=0)

    with pytest.raises(TxValidationError) as refused:
        validate_transaction(_register_tx(params, newcomer), params, state, height=HEIGHT)
    assert refused.value.reason is TxFailure.BALANCE


def test_a_funded_account_pays_its_own_onboarding_fee() -> None:
    """The reserve never sponsors someone who could pay, so it cannot be drained."""
    params = _recovery_params()
    miner = hybrid_keypair_from_seed(b"\x08" * 32)
    state = _state(params, miner, balance=10 * params.min_fee, reserve=5 * params.min_fee)
    reserve_address = onboarding_reserve_address(params)
    reserve_before = state.account(reserve_address).balance

    tx = _register_tx(params, miner)
    validate_transaction(tx, params, state, height=HEIGHT)
    apply_transaction(state, tx, height=HEIGHT)

    assert state.account(tx.sender).balance == 10 * params.min_fee - params.min_fee
    assert state.account(reserve_address).balance == reserve_before


def test_a_block_routes_a_slice_of_its_fees_to_the_reserve() -> None:
    """``connect_block`` and the builder agree on the coinbase/reserve split."""
    params = _recovery_params()
    miner = hybrid_keypair_from_seed(b"\x02" * 32)
    sender = hybrid_keypair_from_seed(b"\x03" * 32)
    miner_address = encode_address(miner.public_key_bytes, params)
    sender_address = encode_address(sender.public_key_bytes, params)
    allocations = [
        GenesisAllocation(miner_address, miner.public_key_hex, 1_000 * COINS),
        GenesisAllocation(sender_address, sender.public_key_hex, 1_000 * COINS),
    ]
    genesis_block, genesis_state = build_genesis(params, timestamp=START, allocations=allocations)
    chain = Chain(params=params, genesis_block=genesis_block, genesis_state=genesis_state)

    recipient = hybrid_keypair_from_seed(b"\x09" * 32)
    recipient_address = encode_address(recipient.public_key_bytes, params)
    # A non-miner pays the fee: a miner-sent nonce-0 transfer would imitate the coinbase.
    transfer = WalletService(params, chain.state).build_transfer(sender, recipient_address, 100)
    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    pool.add_transaction(transfer)

    block = BlockBuilder(params=params, chain=chain, mempool=pool, keypair=miner).build(
        timestamp=START + params.target_block_seconds
    )
    assert block is not None
    chain.add_block(block)

    reserve_share = transfer.fee * params.onboarding_rebate_bps // 10_000
    reserve_address = onboarding_reserve_address(params)
    assert reserve_share > 0
    assert chain.state.account(reserve_address).balance == reserve_share

    subsidy = minted_subsidy(
        params, block.header.height, proofs=block.proofs, minted=genesis_state.minted
    )
    assert block.coinbase is not None
    assert block.coinbase.payload["amount"] == subsidy + transfer.fee - reserve_share


# --- C3: fee burn ------------------------------------------------------------


def test_a_block_burns_a_slice_of_its_fees() -> None:
    """A second fee slice is destroyed: off the miner, out of supply, into ``burned``.

    The burn runs alongside the onboarding reserve, so at 10% + 10% the miner keeps
    the remaining 80% of the fees plus the subsidy, the reserve is credited its
    slice, and the burned slice is credited to no account -- it only raises the
    ``burned`` counter (the reduced balances already commit it through ``state_root``).
    """
    params = _recovery_params(onboarding_rebate_bps=1_000, fee_burn_bps=1_000)
    miner = hybrid_keypair_from_seed(b"\x02" * 32)
    sender = hybrid_keypair_from_seed(b"\x03" * 32)
    miner_address = encode_address(miner.public_key_bytes, params)
    sender_address = encode_address(sender.public_key_bytes, params)
    allocations = [
        GenesisAllocation(miner_address, miner.public_key_hex, 1_000 * COINS),
        GenesisAllocation(sender_address, sender.public_key_hex, 1_000 * COINS),
    ]
    genesis_block, genesis_state = build_genesis(params, timestamp=START, allocations=allocations)
    chain = Chain(params=params, genesis_block=genesis_block, genesis_state=genesis_state)

    recipient = hybrid_keypair_from_seed(b"\x09" * 32)
    recipient_address = encode_address(recipient.public_key_bytes, params)
    transfer = WalletService(params, chain.state).build_transfer(sender, recipient_address, 100)
    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    pool.add_transaction(transfer)

    burned_before = chain.state.burned
    block = BlockBuilder(params=params, chain=chain, mempool=pool, keypair=miner).build(
        timestamp=START + params.target_block_seconds
    )
    assert block is not None
    chain.add_block(block)

    reserve_share = transfer.fee * params.onboarding_rebate_bps // 10_000
    burn_share = transfer.fee * params.fee_burn_bps // 10_000
    assert reserve_share > 0
    assert burn_share > 0

    # The reserve still receives its slice; the burned slice is credited to nobody
    # and is visible only through the burned counter.
    assert chain.state.account(onboarding_reserve_address(params)).balance == reserve_share
    assert chain.state.burned == burned_before + burn_share

    subsidy = minted_subsidy(
        params, block.header.height, proofs=block.proofs, minted=genesis_state.minted
    )
    assert block.coinbase is not None
    assert block.coinbase.payload["amount"] == subsidy + transfer.fee - reserve_share - burn_share


def test_fee_burn_respects_its_activation_height() -> None:
    """A burn height in the future leaves the pre-activation coinbase untouched."""
    params = _recovery_params(
        onboarding_rebate_bps=0, fee_burn_bps=1_000, fee_burn_height=HEIGHT + 100
    )
    miner = hybrid_keypair_from_seed(b"\x02" * 32)
    sender = hybrid_keypair_from_seed(b"\x03" * 32)
    miner_address = encode_address(miner.public_key_bytes, params)
    sender_address = encode_address(sender.public_key_bytes, params)
    allocations = [
        GenesisAllocation(miner_address, miner.public_key_hex, 1_000 * COINS),
        GenesisAllocation(sender_address, sender.public_key_hex, 1_000 * COINS),
    ]
    genesis_block, genesis_state = build_genesis(params, timestamp=START, allocations=allocations)
    chain = Chain(params=params, genesis_block=genesis_block, genesis_state=genesis_state)

    recipient = hybrid_keypair_from_seed(b"\x09" * 32)
    recipient_address = encode_address(recipient.public_key_bytes, params)
    transfer = WalletService(params, chain.state).build_transfer(sender, recipient_address, 100)
    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    pool.add_transaction(transfer)

    burned_before = chain.state.burned
    block = BlockBuilder(params=params, chain=chain, mempool=pool, keypair=miner).build(
        timestamp=START + params.target_block_seconds
    )
    assert block is not None
    chain.add_block(block)

    # Below its activation height the burn is inert: full coinbase, no burn recorded.
    assert chain.state.burned == burned_before
    subsidy = minted_subsidy(
        params, block.header.height, proofs=block.proofs, minted=genesis_state.minted
    )
    assert block.coinbase is not None
    assert block.coinbase.payload["amount"] == subsidy + transfer.fee


def test_config_rejects_a_fee_split_above_one_hundred_percent() -> None:
    """The reserve and burn cannot together take more than the whole fee."""
    document = DEVNET.model_dump()
    document.update({"onboarding_rebate_bps": 6_000, "fee_burn_bps": 6_000})
    document["genesis_hash"] = None
    with pytest.raises(ValidationError, match="exceed 10000"):
        NetworkParams.model_validate(document)
