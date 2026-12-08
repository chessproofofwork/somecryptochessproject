"""Regression tests for the 2026-12-08 audit (``DEEPSEEK_AUDIT_12_8_26.md``).

The audit shipped four executable reproductions of its findings. The fixes are
in, so each reproduction is now **inverted**: the test drives the same attack
through the same consensus code and asserts that it is refused, which is what
makes it a regression suite rather than a snapshot of the bug.

* ``test_the_claimant_can_no_longer_witness_its_own_timeout_claim`` -- **H-03**:
  a claimant that registers itself as a clock witness still cannot sign the flag
  receipt accusing its opponent, because a match's two seats are excluded from
  the witness set that verifies its evidence.
* ``test_a_roster_player_is_not_a_witness_for_its_own_match`` -- **H-03**: the
  fold still makes both seats *epoch* witnesses; what changed is that evidence
  about a match is checked against the set minus those two.
* ``test_free_seats_do_not_outweigh_paid_honest_wins`` -- **H-05**: at the
  shipped ``finality_min_weight = 0`` a zero-win seat has weight 0, so 60 free
  seats neither finalise anything nor block the 3 honest seats from doing so.
* ``test_a_zero_balance_newcomer_cannot_drain_the_onboarding_reserve`` --
  **H-04**: a sponsored transaction pays ``min_fee`` and nothing else, so naming
  the reserve's whole balance is simply unaffordable.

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
from sccp.config import DEVNET, MAINNET, NetworkParams
from sccp.crypto.address import encode_address
from sccp.crypto.pq import HybridKeypair, hybrid_keypair_from_seed
from sccp.errors import StateError, TimeoutClaimError, TxValidationError
from sccp.miner.block_builder import BlockBuilder
from sccp.protocol.clocks import (
    FIXED_TIME_CONTROL,
    build_clock_evidence,
    independent_witness_keys,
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


def test_the_claimant_can_no_longer_witness_its_own_timeout_claim(
    signed_match: Any, poc_state: State
) -> None:
    """H-03: a self-registered claimant still cannot forge its own flag receipt.

    The attack was: register a clock witness key (fee only, no bond, no expiry),
    then sign the flag receipt that says the *opponent's* clock ran out. The
    receipt and the hybrid checkpoint now verify against the match's witnesses
    minus its two seats, so the claimant's own signature proves nothing.
    """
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

    # 2. The seat is a standing record in the epoch's witness set...
    assert account.address in poc_state.active_witnesses(signed_match.certificate.epoch)
    witness = poc_state.witnesses[account.address]
    assert set(WitnessRecord.__dataclass_fields__) == {"public_key", "registered_at_height"}
    assert witness.public_key == account.keypair.public_key_hex
    assert before_balance - poc_state.account(account.address).balance == params.min_fee
    # ...and it is out of the set that may witness *this* match, as is the opponent.
    witnesses = independent_witness_keys(
        poc_state.active_witnesses(signed_match.certificate.epoch), signed_match.certificate
    )
    assert account.address not in witnesses
    assert signed_match.certificate.black not in witnesses

    # 3. The claim carries a flag receipt signed by the claimant itself, so it is
    # unverifiable and never opens -- at the transaction layer and in consensus.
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
    with pytest.raises(TimeoutClaimError, match="flag receipt fails witness verification"):
        timeout.validate_claim(poc_state, claim, HEIGHT)
    # The transaction validator surfaces the same refusal, so the claim cannot be
    # admitted to a block either.
    with pytest.raises(TimeoutClaimError, match="fails witness verification"):
        validate_transaction(claim, params, poc_state, height=HEIGHT)
    assert poc_state.timeout_claims == {}


def test_a_roster_player_is_not_a_witness_for_its_own_match(
    signed_match: Any, poc_state: State
) -> None:
    """H-03: the fold keeps both seats in the epoch set -- the match filter removes them.

    ``active_witnesses(epoch)`` unions the registered witnesses with the epoch's
    roster, and a match's two players are on that roster by construction, so this
    pins *both* halves of the rule: the fold deliberately keeps them in the epoch
    set (that is what lets a small network settle a flag at all), and
    ``independent_witness_keys`` is what takes them out of their own evidence.
    """
    certificate = signed_match.certificate
    record = EpochRecord(epoch=certificate.epoch, roster={}, matchable=True)
    for address in (certificate.white, certificate.black):
        record.roster[address] = RosterMember(public_key=poc_state.account(address).public_key)
    poc_state.epochs[certificate.epoch] = record

    active = poc_state.active_witnesses(certificate.epoch)
    assert certificate.white in active
    assert certificate.black in active

    witnesses = independent_witness_keys(active, certificate)
    assert certificate.white not in witnesses
    assert certificate.black not in witnesses
    assert witnesses == {}

    # A third party on the roster is still an independent witness for the match.
    outsider = next(address for address in poc_state.accounts if address not in active)
    record.roster[outsider] = RosterMember(public_key=poc_state.account(outsider).public_key)
    assert outsider in independent_witness_keys(
        poc_state.active_witnesses(certificate.epoch), certificate
    )


def _seat(params: NetworkParams, seed: bytes) -> tuple[str, str]:
    """``(address, public key hex)`` for a fresh, free identity."""
    keypair = hybrid_keypair_from_seed(seed * 32)
    return encode_address(keypair.public_key_bytes, params), keypair.public_key_hex


def test_free_seats_do_not_outweigh_paid_honest_wins() -> None:
    """H-05: at ``finality_min_weight = 0`` a zero-win seat carries no weight.

    The finding was that three honest miners with ten wins each (weight 30) lost a
    2/3 quorum to sixty zero-win seats (weight 60) under the shipped floor of one.
    Mainnet now runs a floor of zero, so the attacker holds weight 0: it cannot
    finalise a checkpoint of its own and cannot stop the honest seats from
    finalising theirs. The same roster under a floor of one reproduces the old
    arithmetic, which is what makes this a regression test for the parameter
    rather than for a code path.
    """
    params = MAINNET
    assert params.finality_min_weight == 0
    epoch = 3
    height = epoch * params.epoch_length

    def _roster(floor: int) -> tuple[State, list[str], list[str]]:
        state = State(
            params=params.model_copy(update={"finality_min_weight": floor}),
            height=height,
            timestamps=[1_700_000_000],
        )
        record = EpochRecord(epoch=epoch, roster={}, matchable=True)
        honest: list[str] = []
        free: list[str] = []
        seats = [(seed, 10) for seed in (b"\x01", b"\x02", b"\x03")]
        seats += [(bytes([0x40 + index]), 0) for index in range(60)]
        for seed, wins in seats:
            address, public_key = _seat(params, seed)
            account = state.ensure(address)
            account.public_key = public_key
            record.roster[address] = RosterMember(public_key=public_key)
            state.stats(address).wins = wins
            (honest if wins else free).append(address)
        state.epochs[epoch] = record
        return state, honest, free

    state, honest, attacker = _roster(0)
    weights = finality.eligible_weights(state, height)
    assert weights[honest[0]] == 10
    assert sorted(weights.values())[0] == 0
    assert sum(weights[address] for address in attacker) == 0
    total = sum(weights.values())
    assert total == 30
    assert not finality.threshold_reached(sum(weights[a] for a in attacker), total)
    assert finality.threshold_reached(sum(weights[a] for a in honest), total)

    # A roster with no wins at all cannot finalise: weight is work, not a seat.
    for address in honest:
        state.stats(address).wins = 0
    weights = finality.eligible_weights(state, height)
    assert sum(weights.values()) == 0
    assert not finality.threshold_reached(0, 0)

    # The same roster under the old floor is the attack the audit described.
    legacy, honest, attacker = _roster(1)
    legacy_weights = finality.eligible_weights(legacy, height)
    legacy_total = sum(legacy_weights.values())
    assert finality.threshold_reached(sum(legacy_weights[a] for a in attacker), legacy_total)
    assert not finality.threshold_reached(sum(legacy_weights[a] for a in honest), legacy_total)


def _sponsored_params() -> NetworkParams:
    """Devnet with the onboarding rebate switched on (its fixtures keep it off)."""
    document = DEVNET.model_dump()
    document.update({"onboarding_rebate_bps": 1_000})
    document["genesis_hash"] = None
    return NetworkParams.model_validate(document)


def _reserve_chain(params: NetworkParams) -> tuple[Chain, HybridKeypair, str, str, str]:
    """A chain with one funded miner and a 500-coin onboarding reserve."""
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
    genesis_state.ensure(reserve_address).balance = 500 * COINS
    chain = Chain(params=params, genesis_block=genesis_block, genesis_state=genesis_state)
    return chain, miner, miner_address, newcomer_address, reserve_address


def test_a_zero_balance_newcomer_cannot_drain_the_onboarding_reserve() -> None:
    """H-04: a sponsored fee is capped at ``min_fee``, so naming the reserve fails.

    The finding was that ``_onboarding_sponsored`` let a zero-balance account name
    *any* fee and the reserve paid it, so one block moved 90% of the reserve into a
    miner's coinbase. The cap makes the sponsored price ``min_fee``: a larger fee
    is simply an unaffordable transaction from an empty account, and the applier
    refuses it even for a caller that skipped validation.
    """
    params = _sponsored_params()
    chain, _, _, newcomer_address, reserve_address = _reserve_chain(params)
    reserve_before = chain.state.account(reserve_address).balance
    newcomer = hybrid_keypair_from_seed(b"\x07" * 32)

    greedy = sign_transaction(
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
    with pytest.raises(TxValidationError, match="cannot cover"):
        validate_transaction(greedy, params, chain.state, height=1)
    # The applier refuses it too, for a caller that skipped validation: the cap
    # lives in the predicate both sides call, so the fee falls through to the
    # ordinary balance check instead of being paid out of the reserve.
    with pytest.raises(StateError, match="cannot cover"):
        apply_transaction(chain.state.copy(), greedy, height=1)
    assert chain.state.account(reserve_address).balance == reserve_before


def test_a_newcomer_can_still_be_sponsored_at_min_fee() -> None:
    """H-04: the cap keeps onboarding working -- the reserve pays exactly ``min_fee``.

    Devnet burns no fees (``fee_burn_bps = 0``), so the fee is recycled: the 10%
    ``onboarding_rebate_bps`` slice returns to the reserve and the rest lands in
    the miner's coinbase with the subsidy. Onboarding still needs no premine.
    """
    params = _sponsored_params()
    chain, miner, miner_address, newcomer_address, reserve_address = _reserve_chain(params)
    reserve_before = chain.state.account(reserve_address).balance
    newcomer = hybrid_keypair_from_seed(b"\x07" * 32)

    tx = sign_transaction(
        newcomer,
        Transaction(
            network=params.network_id,
            type=TxType.REGISTER,
            sender=newcomer_address,
            nonce=0,
            fee=params.min_fee,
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

    rebate = params.min_fee * params.onboarding_rebate_bps // 10_000
    assert chain.state.account(reserve_address).balance == reserve_before - params.min_fee + rebate
    newcomer_account = chain.state.account(newcomer_address)
    assert newcomer_account.balance == 0
    assert newcomer_account.nonce == 1
    assert newcomer_account.public_key == newcomer.public_key_hex
    assert chain.state.account(miner_address).immature > miner_before
