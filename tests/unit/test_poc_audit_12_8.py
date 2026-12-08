"""Executable reproductions for the 2026-12-08 audit (``DEEPSEEK_AUDIT_12_8_26.md``).

Four assertions that currently *pass* against the bond-free tree, one per finding:

* ``test_the_claimant_can_witness_its_own_timeout_claim`` and
  ``test_a_roster_player_is_already_a_witness_for_its_own_match`` -- **H-03**: a
  claimant registers itself (free, standing) as a clock witness, or needs no
  registration at all because the epoch roster already makes both players
  witnesses, then signs the *flag receipt* that accuses its opponent.
* ``test_a_zero_balance_newcomer_drains_the_onboarding_reserve`` -- **H-04**: a
  sponsored ``register`` may name any fee, so one block moves 90% of the
  onboarding reserve into a miner's coinbase.
* ``test_free_seats_outweigh_paid_honest_wins`` -- **H-05**: ``max(finality_min_weight,
  wins)`` gives every zero-win seat weight 1, so free seats outvote paid wins.

Each will have to be *inverted* by the fix, which is the point: these are
reproducible behaviour, not broken tests.

Run: ``pytest tests/unit/test_poc_audit_12_8.py -q``
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from sccp.chain import finality, timeout
from sccp.chain.chain import Chain
from sccp.chain.genesis import GenesisAllocation, build_genesis
from sccp.chain.mempool import Mempool
from sccp.chain.state import EpochRecord, State, WitnessRecord
from sccp.chain.tx import (
    apply_transaction,
    onboarding_reserve_address,
    sign_transaction,
    txid,
    validate_transaction,
)
from sccp.config import DEVNET, NetworkParams
from sccp.crypto.address import encode_address
from sccp.crypto.pq import hybrid_keypair_from_seed
from sccp.miner.block_builder import BlockBuilder
from sccp.protocol.clocks import (
    FIXED_TIME_CONTROL,
    build_clock_evidence,
    move_payload,
    sign_move,
    sign_receipt,
)
from sccp.protocol.models import (
    ClockEvidence,
    FlagReceipt,
    RosterMember,
    SignedMove,
    Transaction,
    TxType,
)

COINS = 100_000_000
HEIGHT = 10
START = 1_700_000_000


@pytest.fixture()
def poc_state(protocol_params: NetworkParams, protocol_accounts: Mapping[str, Any]) -> State:
    """A ledger with the two seats and no clock witness registered at all."""
    state = State(params=protocol_params, height=HEIGHT, timestamps=[1_700_000_000])
    for account in protocol_accounts.values():
        entry = state.ensure(account.address)
        entry.public_key = account.keypair.public_key_hex
        entry.balance = 100 * COINS
    return state


def _owner(match: Any, address: str) -> str:
    for name, account in match.accounts.items():
        if account.address == address:
            return name
    raise AssertionError(f"{address} is not one of the fixture's accounts")


def _signed_tx(account: Any, tx: Transaction) -> Transaction:
    return sign_transaction(account.keypair, tx)


def _last_move(match: Any) -> SignedMove:
    certificate = match.certificate
    message = sign_move(
        SignedMove(
            network=certificate.network,
            match_id=certificate.match_id,
            seat=certificate.white,
            ply=len(certificate.opening.moves),
            san="Qh5",
            signature="00" * 64,
        ),
        match.accounts[_owner(match, certificate.white)].keypair,
    )
    return SignedMove.model_validate(move_payload(message) | {"signature": message.signature})


def _self_witnessed_flag(match: Any, signer: str) -> ClockEvidence:
    """The lie: black's clock is reported at 0 ms, signed by the claimant."""
    certificate = match.certificate
    account = match.accounts[signer]
    receipt = sign_receipt(
        FlagReceipt(
            match_id=certificate.match_id,
            ply=len(certificate.opening.moves) + 1,
            seat=certificate.black,
            received_at_ms=1_000_000,
            white_ms=1_500_000,
            black_ms=0,
        ),
        account.keypair,
        network=certificate.network,
    )
    return build_clock_evidence(
        network=certificate.network,
        time_control=FIXED_TIME_CONTROL,
        receipts=(),
        final=receipt,
        signers=((account.address, account.keypair),),
    )


def test_the_claimant_can_witness_its_own_timeout_claim(
    signed_match: Any, poc_state: State
) -> None:
    """A claimant self-registers as a witness, then forges its own flag receipt."""
    params = poc_state.params
    assert params.clock_witness_quorum == 1  # devnet/testnet default

    claimant = _owner(signed_match, signed_match.certificate.white)
    account = signed_match.accounts[claimant]

    # 1. The claimant becomes a clock witness: fee only, no bond, no expiry.
    before_balance = poc_state.account(account.address).balance
    registration = _signed_tx(
        account,
        Transaction(
            network=signed_match.certificate.network,
            type=TxType.REGISTER_WITNESS,
            sender=account.address,
            nonce=0,
            fee=params.min_fee,
            payload={"public_key": account.keypair.public_key_hex},
        ),
    )
    validate_transaction(registration, params, poc_state, height=HEIGHT)
    apply_transaction(poc_state, registration, height=HEIGHT)

    # 2. The claimant is now part of the witness quorum for every epoch.
    assert account.address in poc_state.active_witnesses(signed_match.certificate.epoch)
    # Registration locked nothing: the seat is a standing ``WitnessRecord`` with no
    # bond and no expiry, and the only cost was ``min_fee`` (which the onboarding
    # reserve pays outright for a zero-balance newcomer -- see H-04).
    witness = poc_state.witnesses[account.address]
    assert set(WitnessRecord.__dataclass_fields__) == {"public_key", "registered_at_height"}
    assert witness.public_key == account.keypair.public_key_hex
    assert before_balance - poc_state.account(account.address).balance == params.min_fee

    # 3. The claim, with the flag receipt signed by the claimant itself.
    evidence = _self_witnessed_flag(signed_match, claimant)
    last_move = _last_move(signed_match)
    claim = _signed_tx(
        account,
        Transaction(
            network=signed_match.certificate.network,
            type=TxType.TIMEOUT_CLAIM,
            sender=account.address,
            nonce=1,
            fee=params.min_fee,
            payload={
                "match_id": signed_match.certificate.match_id,
                "certificate": signed_match.certificate.model_dump(mode="json", by_alias=True),
                "last_move": move_payload(last_move) | {"signature": last_move.signature},
                "clock_evidence": evidence.model_dump(mode="json", by_alias=True),
                "public_key": account.keypair.public_key_hex,
            },
        ),
    )

    # 4. Consensus accepts the forged claim and opens it against the opponent.
    validate_transaction(claim, params, poc_state, height=HEIGHT)
    record = timeout.validate_claim(poc_state, claim, HEIGHT)
    apply_transaction(poc_state, claim, height=HEIGHT)

    stored = poc_state.timeout_claims[txid(claim)]
    assert record.open is True
    assert stored.claimant == signed_match.certificate.white
    assert stored.accused == signed_match.certificate.black
    # The opponent's clock never ran out; the chain has no way to know.


def test_a_roster_player_is_already_a_witness_for_its_own_match(
    signed_match: Any, poc_state: State
) -> None:
    """No registration is needed at all: both seats are witnesses of their epoch.

    ``active_witnesses(epoch)`` unions the registered witnesses with the epoch's
    roster, and a match's two players are, by construction, on that roster --
    so each player can sign the receipt that accuses the other.
    """
    certificate = signed_match.certificate
    record = EpochRecord(epoch=certificate.epoch, roster={}, matchable=True)
    for address in (certificate.white, certificate.black):
        record.roster[address] = RosterMember(public_key=poc_state.account(address).public_key)
    poc_state.epochs[certificate.epoch] = record

    active = poc_state.active_witnesses(certificate.epoch)
    assert certificate.white in active
    assert certificate.black in active


def _seat(params: NetworkParams, seed: bytes) -> tuple[str, str]:
    """``(address, public key hex)`` for a fresh, free identity."""
    keypair = hybrid_keypair_from_seed(seed * 32)
    return encode_address(keypair.public_key_bytes, params), keypair.public_key_hex


def test_free_seats_outweigh_paid_honest_wins(protocol_params: NetworkParams) -> None:
    """H-05: ``max(finality_min_weight, wins)`` gives every zero-win seat weight 1.

    Three honest miners with ten wins each hold weight 30. Sixty zero-win seats --
    which cost nothing but a key and one availability/reveal pair per epoch -- hold
    weight 60, so the attacker alone clears the 2/3 threshold (60/90) and the
    honest seats alone (30/90) cannot.
    """
    epoch = 3
    height = epoch * protocol_params.epoch_length
    state = State(params=protocol_params, height=height, timestamps=[1_700_000_000])
    roster = EpochRecord(epoch=epoch, roster={}, matchable=True)
    honest_seeds = [b"\x01", b"\x02", b"\x03"]
    free_seeds = [bytes([0x40 + index]) for index in range(60)]
    honest: list[str] = []
    attacker: list[str] = []
    for seed, wins in [(seed, 10) for seed in honest_seeds] + [(seed, 0) for seed in free_seeds]:
        address, public_key = _seat(protocol_params, seed)
        account = state.ensure(address)
        account.public_key = public_key
        roster.roster[address] = RosterMember(public_key=public_key)
        state.stats(address).wins = wins
        (honest if wins else attacker).append(address)
    state.epochs[epoch] = roster

    weights = finality.eligible_weights(state, height)
    assert weights[honest[0]] == 10
    assert sorted(weights.values())[0] == protocol_params.finality_min_weight
    total = sum(weights.values())
    threshold = finality.FINALITY_NUMERATOR / finality.FINALITY_DENOMINATOR
    assert sum(weights[address] for address in attacker) / total >= threshold
    assert sum(weights[address] for address in honest) / total < threshold


def test_a_zero_balance_newcomer_drains_the_onboarding_reserve() -> None:
    """H-04: a sponsored ``register`` may name any fee, so it names the whole reserve.

    The newcomer holds nothing, so ``_onboarding_sponsored`` lets the reserve pay
    its fee -- and nothing caps that fee at ``min_fee``. The fee is not burned: it
    lands in the miner's coinbase, so one block moves the reserve to a miner. Devnet
    burns no fees (``fee_burn_bps = 0``), so with a 500-coin reserve the miner's
    coinbase is 500 coins -- 450 of the fee plus the 50-coin block subsidy -- and 50
    coins come back to the reserve as the 10% ``onboarding_rebate_bps`` slice.
    """
    document = DEVNET.model_dump()
    document.update({"onboarding_rebate_bps": 1_000})
    document["genesis_hash"] = None
    params = NetworkParams.model_validate(document)

    miner = hybrid_keypair_from_seed(b"\x02" * 32)
    newcomer = hybrid_keypair_from_seed(b"\x07" * 32)
    miner_address = encode_address(miner.public_key_bytes, params)
    newcomer_address = encode_address(newcomer.public_key_bytes, params)

    genesis_block, genesis_state = build_genesis(
        params,
        timestamp=START,
        allocations=[GenesisAllocation(miner_address, miner.public_key_hex, 1_000 * COINS)],
    )
    reserve_address = onboarding_reserve_address(params)
    reserve_before = 500 * COINS
    genesis_state.ensure(reserve_address).balance = reserve_before
    chain = Chain(params=params, genesis_block=genesis_block, genesis_state=genesis_state)

    tx = sign_transaction(
        newcomer,
        Transaction(
            network=params.network_id,
            type=TxType.REGISTER,
            sender=newcomer_address,
            nonce=0,
            fee=reserve_before,
            payload={"public_key": newcomer.public_key_hex, "engine": "poc"},
        ),
    )
    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    pool.add_transaction(tx)

    miner_before = chain.state.account(miner_address).immature
    block = BlockBuilder(params=params, chain=chain, mempool=pool, keypair=miner).build(
        timestamp=START + params.target_block_seconds
    )
    assert block is not None
    assert block.transactions and txid(block.transactions[0]) == txid(tx)
    chain.add_block(block)

    # The reserve pays the newcomer's fee. 10% of that fee is routed back to the
    # reserve by ``onboarding_rebate_bps``, so a single block moves 90% of it --
    # and the miner's coinbase carries it (here in the immature queue).
    reserve_after = chain.state.account(reserve_address).balance
    assert reserve_after == reserve_before // 10
    gained = chain.state.account(miner_address).immature - miner_before
    assert gained >= reserve_before * 8 // 10
    newcomer_account = chain.state.account(newcomer_address)
    assert newcomer_account.balance == 0
    assert newcomer_account.nonce == 1
