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
* ``test_a_witness_registered_inside_the_epoch_cannot_settle_it`` -- **H-06**: a
  seat bought inside the epoch it signs for is not in that epoch's witness set,
  so the puppet forgery from the 2026-12-08 audit cannot open a claim at all.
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

from sccp.chain import block as block_module
from sccp.chain import finality, timeout
from sccp.chain.chain import Chain
from sccp.chain.genesis import GenesisAllocation, build_genesis
from sccp.chain.mempool import Mempool
from sccp.chain.state import EpochRecord, State, WitnessRecord, epoch_start_height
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
    owners: dict[str, Any] = match.accounts
    for name, account in owners.items():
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
    certificate = signed_match.certificate

    # 1. The claimant becomes a clock witness: fee only, no bond, no expiry. It
    #    registers before the certificate's epoch opened -- a seat bought inside
    #    the epoch is refused outright by H-06's age rule, which
    #    ``test_a_witness_registered_inside_the_epoch_cannot_settle_it`` pins --
    #    so the only thing left standing between the claimant and the forgery is
    #    H-03's seat filter.
    assert certificate.epoch > 0
    registered_at = 0
    before_balance = poc_state.account(account.address).balance
    registration = _signed_tx(
        account,
        Transaction(
            network=certificate.network,
            type=TxType.REGISTER_WITNESS,
            sender=account.address,
            nonce=0,
            fee=params.min_fee,
            payload={"public_key": account.keypair.public_key_hex},
        ),
    )
    validate_transaction(registration, params, poc_state, height=registered_at)
    apply_transaction(poc_state, registration, height=registered_at)

    # 2. The seat is a standing record in the epoch's witness set...
    assert account.address in poc_state.active_witnesses(certificate.epoch)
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
        account = poc_state.account(address)
        assert account.public_key is not None
        record.roster[address] = RosterMember(public_key=account.public_key)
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
    outsider_account = poc_state.account(outsider)
    assert outsider_account.public_key is not None
    record.roster[outsider] = RosterMember(public_key=outsider_account.public_key)
    assert outsider in independent_witness_keys(
        poc_state.active_witnesses(certificate.epoch), certificate
    )


def _puppet_flag(match: Any, keypair: HybridKeypair, address: str) -> ClockEvidence:
    """The same lie as :func:`_self_witnessed_flag`, signed by a bought third party."""
    certificate = match.certificate
    receipt = sign_receipt(
        FlagReceipt(
            match_id=certificate.match_id,
            ply=len(certificate.opening.moves) + 1,
            seat=certificate.black,
            received_at_ms=1_000_000,
            white_ms=1_500_000,
            black_ms=0,
        ),
        keypair,
        network=certificate.network,
        witness=address,
    )
    return build_clock_evidence(
        network=certificate.network,
        time_control=FIXED_TIME_CONTROL,
        receipts=(),
        final=receipt,
        signers=((address, keypair),),
    )


def _claim_transaction(match: Any, params: NetworkParams, evidence: ClockEvidence) -> Transaction:
    """A ``timeout_claim`` from the white seat carrying ``evidence``."""
    certificate = match.certificate
    account = match.accounts[_owner(match, certificate.white)]
    last_move = _last_move(match)
    return _signed_tx(
        account,
        Transaction(
            network=certificate.network,
            type=TxType.TIMEOUT_CLAIM,
            sender=account.address,
            nonce=0,
            fee=params.min_fee,
            payload={
                "match_id": certificate.match_id,
                "certificate": certificate.model_dump(mode="json", by_alias=True),
                "last_move": move_payload(last_move) | {"signature": last_move.signature},
                "clock_evidence": evidence.model_dump(mode="json", by_alias=True),
                "public_key": account.keypair.public_key_hex,
            },
        ),
    )


def test_a_witness_registered_inside_the_epoch_cannot_settle_it(
    signed_match: Any, poc_state: State
) -> None:
    """H-06: a seat bought inside the epoch is not a witness for that epoch.

    The attack (``docs/audits/BUG_REPORT_12_8_26.md`` Appendix A.2) is a single
    fee: a puppet registers a witness key in the claim's own block, signs a flag
    receipt that zeroes the flagged seat's clock, and settles a game it never
    won -- ``min_fee`` plus a transfer to the puppet against the
    ``witness_time_forfeit_share_bps`` slice of the block subsidy it unlocks
    (500 000 000 base units on devnet, versus ~4 000 for the forgery).
    ``active_witnesses`` now counts only the seats that were already in the
    ledger when the epoch opened, so the identical bundle is refused (a) and
    passes (b) once the same key predates that epoch: the rule is the seat's age,
    not the key's existence.
    """
    params = poc_state.params
    certificate = signed_match.certificate
    assert params.clock_witness_quorum == 1  # devnet/testnet default

    puppet = hybrid_keypair_from_seed(b"\x09" * 32)
    address = encode_address(puppet.public_key_bytes, params)
    poc_state.ensure(address)
    evidence = _puppet_flag(signed_match, puppet, address)
    claim = _claim_transaction(signed_match, params, evidence)

    # (a) Registered in the epoch's own opening block: the receipt's signer is
    # not a witness for a match in that epoch, so the claim never opens.
    inside = epoch_start_height(certificate.epoch, params)
    assert inside <= HEIGHT
    poc_state.witnesses[address] = WitnessRecord(
        public_key=puppet.public_key_hex, registered_at_height=inside
    )
    assert address not in poc_state.active_witnesses(certificate.epoch)
    with pytest.raises(TimeoutClaimError, match="witness verification"):
        timeout.validate_claim(poc_state, claim, HEIGHT)
    assert poc_state.timeout_claims == {}

    # (b) A seat that predates the epoch is a witness for it, and the very same
    # claim -- same receipt, same signatures, same key -- now settles.
    poc_state.witnesses[address] = WitnessRecord(
        public_key=puppet.public_key_hex, registered_at_height=inside - 1
    )
    assert address in poc_state.active_witnesses(certificate.epoch)
    record = timeout.validate_claim(poc_state, claim, HEIGHT)
    assert record.claimant == certificate.white


def test_the_proof_path_reads_evidence_from_the_epoch_witness_set(
    signed_match: Any, poc_state: State
) -> None:
    """H-06, verifier side: the proof path must not accept the wider key map.

    ``ProofContext.public_keys`` is every key the chain trusts -- both players
    included -- and clock evidence verified against it accepted a flag receipt
    signed by an account that never had witness standing. The chain's proof
    context now carries ``active_witnesses(certificate.epoch)`` separately, so a
    seat registered inside the epoch is missing from the map the evidence is
    checked against while it stays in the wider one.
    """
    certificate = signed_match.certificate
    params = poc_state.params
    poc_state.epochs[certificate.epoch] = EpochRecord(
        epoch=certificate.epoch, beacon=signed_match.beacon, matchable=True
    )
    puppet = hybrid_keypair_from_seed(b"\x0a" * 32)
    address = encode_address(puppet.public_key_bytes, params)
    poc_state.ensure(address).public_key = puppet.public_key_hex
    inside = epoch_start_height(certificate.epoch, params)
    poc_state.witnesses[address] = WitnessRecord(
        public_key=puppet.public_key_hex, registered_at_height=inside
    )

    context = block_module._proof_context(poc_state, params, certificate.epoch)
    public_keys = context.public_keys
    witnesses = context.witnesses
    assert public_keys is not None
    assert witnesses is not None

    assert address in public_keys
    assert address not in witnesses
    assert witnesses == poc_state.active_witnesses(certificate.epoch)
    # Both seats stay in the wider map: their own seat and result signatures are
    # checked against it, while the evidence map is the witness set.
    assert {certificate.white, certificate.black} <= set(public_keys)

    poc_state.witnesses[address] = WitnessRecord(
        public_key=puppet.public_key_hex, registered_at_height=inside - 1
    )
    aged = block_module._proof_context(poc_state, params, certificate.epoch)
    aged_witnesses = aged.witnesses
    assert aged_witnesses is not None
    assert aged_witnesses[address] == puppet.public_key_hex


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
