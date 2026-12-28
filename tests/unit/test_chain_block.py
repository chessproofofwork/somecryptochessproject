"""Blocks: header commitments, subsidy, bootstrap and the connect checklist."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from tests.support import load_test_genesis

from sccp.chain.block import (
    HEADER_VERSION,
    BlockFailure,
    BlockRewards,
    apply_block_rewards,
    block_hash,
    block_size,
    block_subsidy,
    body_root,
    bootstrap_end_height,
    check_proof,
    connect_block,
    header_payload,
    merkle_root_of,
    required_proofs,
    token_reward_payouts,
    witness_forfeit_payouts,
)
from sccp.chain.genesis import load_genesis
from sccp.chain.mempool import Mempool
from sccp.chain.state import ZERO_HASH, State, WitnessRecord, epoch_end_height
from sccp.config import CHESS960_ASSET_ID, DEVNET, MAINNET, NetworkParams, VariantParams
from sccp.errors import BlockValidationError
from sccp.miner.block_builder import BlockBuilder
from sccp.protocol.beacon import compute_beacon
from sccp.protocol.models import BlockHeader
from sccp.protocol.pairing import RosterEntry
from sccp.variants import STANDARD_VARIANT

GENESIS_DIR = Path(__file__).resolve().parents[2] / "genesis"

# quicknet round 1, as published: the vector test_drand.py verifies with the
# pinned pairing code, reused here so the beacon a proof points at is real.
ROUND_ONE_SIGNATURE = (
    "b55e7cb2d5c613ee0b2e28d6750aabbb78c39dcc96bd9d38c2c2e12198df9557"
    "1de8e8e402a0cc48871c7089a2b3af4b"
)

HEADER_KEYS = {
    "version",
    "network",
    "height",
    "prev_hash",
    "merkle_root",
    "state_root",
    "roster_root",
    "timestamp",
    "epoch",
    "beacon_hash",
    "wins_required",
    "seal_bits",
    "seal_nonce",
    "proofs_settled",
    "miner",
    "rules_hash",
}


def _propose(
    chain: Any,
    keypair: Any,
    *,
    txs: tuple[Any, ...] = (),
    proofs: tuple[Any, ...] = (),
    timestamp: int | None = None,
) -> Any:
    """Build the next block without connecting it."""
    stamp = chain.state.timestamps[-1] + 1 if timestamp is None else timestamp
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    for tx in txs:
        pool.add_transaction(tx)
    for proof in proofs:
        pool.add_proof(proof)
    block = BlockBuilder(params=chain.params, chain=chain, mempool=pool, keypair=keypair).build(
        timestamp=stamp
    )
    assert block is not None
    return block


def _reason(chain: Any, block: Any, **kwargs: Any) -> BlockFailure:
    with pytest.raises(BlockValidationError) as excinfo:
        connect_block(
            block,
            params=kwargs.pop("params", chain.params),
            parent_state=kwargs.pop("parent_state", chain.state),
            parent_hash=kwargs.pop("parent_hash", chain.tip_hash),
            book=kwargs.pop("book", chain.book),
            **kwargs,
        )
    return excinfo.value.reason


def _header(block: Any, **updates: Any) -> Any:
    return block.model_copy(update={"header": block.header.model_copy(update=updates)})


def test_genesis_header_commits_to_the_documented_fields(
    protocol_params: NetworkParams,
) -> None:
    block, state = load_test_genesis(GENESIS_DIR / "devnet.json", protocol_params)
    payload = header_payload(block.header)
    assert set(payload) == HEADER_KEYS
    assert block.header.version == HEADER_VERSION
    assert block.header.height == 0
    assert block.header.prev_hash == ZERO_HASH
    assert block.header.wins_required == protocol_params.wins_required
    assert block.header.seal_bits == protocol_params.seal_bits
    assert block.header.rules_hash == protocol_params.rules_hash
    assert state.tip_hash == block_hash(block.header)
    assert block.coinbase is None
    assert block.transactions == ()
    assert block.proofs == ()


def test_genesis_hash_is_pinned_per_network() -> None:
    for name, params in (("devnet", DEVNET), ("mainnet", MAINNET)):
        block, _ = load_genesis(GENESIS_DIR / f"{name}.json", params)
        assert block_hash(block.header) == params.genesis_hash


def test_body_root_is_order_sensitive_and_empty_by_default() -> None:
    assert body_root(()) == ZERO_HASH
    assert body_root(["aa", "bb"]) == body_root(["aa", "bb"])
    assert body_root(["aa", "bb"]) != body_root(["bb", "aa"])
    assert body_root(["aa"]) != ZERO_HASH


def test_merkle_root_follows_coinbase_transactions_proofs(
    devnet_chain: Any, protocol_accounts: Any
) -> None:
    from sccp.chain.tx import txid

    block = _propose(devnet_chain, protocol_accounts["carol"].keypair)
    assert block.coinbase is not None
    assert merkle_root_of(block) == body_root((txid(block.coinbase),))
    moved = block.model_copy(update={"coinbase": None})
    assert merkle_root_of(moved) == ZERO_HASH


def test_block_size_grows_with_the_body(devnet_chain: Any, protocol_accounts: Any) -> None:
    block = _propose(devnet_chain, protocol_accounts["carol"].keypair)
    assert block_size(block) > 0
    assert block_size(block.model_copy(update={"coinbase": None})) < block_size(block)


def test_block_subsidy_halves_and_respects_the_supply_cap() -> None:
    interval = MAINNET.halving_interval
    assert interval is not None
    assert block_subsidy(DEVNET, 10_000, 0) == DEVNET.subsidy
    assert block_subsidy(MAINNET, 0, 0) == MAINNET.subsidy
    assert block_subsidy(MAINNET, interval, 0) == MAINNET.subsidy // 2
    assert block_subsidy(MAINNET, 2 * interval, 0) == MAINNET.subsidy // 4
    cap = MAINNET.max_money
    assert cap is not None
    assert block_subsidy(MAINNET, 0, cap - 1) == 1
    assert block_subsidy(MAINNET, 0, cap) == 0


def test_bootstrap_window_matches_the_epoch_schedule() -> None:
    # The epoch-schedule bound, unchanged: the first realizable matchable epoch
    # ends at height 3 on devnet, which is the one network that sets the maturity
    # floor aside (its genesis funds the faucet, so a fee is always payable).
    assert bootstrap_end_height(DEVNET) == 3
    for height in range(bootstrap_end_height(DEVNET) + 1):
        assert required_proofs(DEVNET, height, 1) == 0
    assert required_proofs(DEVNET, bootstrap_end_height(DEVNET) + 1, 1) == 1
    # The public networks take the larger of that bound and coinbase maturity, so
    # a chain with no premine still cannot owe a proof before it can pay a fee
    # (GA-12-01; the cold start itself is tests/unit/test_coldstart.py).
    assert required_proofs(MAINNET, 101, 3) == 0
    assert required_proofs(MAINNET, 102, 3) == 3
    assert bootstrap_end_height(MAINNET) == MAINNET.coinbase_maturity + 1 == 101


def test_connect_accepts_a_valid_bootstrap_block(devnet_chain: Any, protocol_accounts: Any) -> None:
    miner = protocol_accounts["carol"].keypair
    block = _propose(devnet_chain, miner)
    connected = connect_block(
        block,
        params=devnet_chain.params,
        parent_state=devnet_chain.state,
        parent_hash=devnet_chain.tip_hash,
        book=devnet_chain.book,
    )
    coinbase = block.coinbase
    assert coinbase is not None
    assert connected.block_hash == block_hash(block.header)
    assert connected.state.height == 1
    assert connected.state.tip_hash == connected.block_hash
    # A bootstrap block carries no proofs, so it earns its seal work alone.
    assert connected.work == 1 << block.header.seal_bits
    difficulty = connected.state.difficulty
    assert difficulty is not None
    assert connected.work < difficulty.work
    value = coinbase.payload["amount"]
    assert isinstance(value, int)
    assert value == block_subsidy(devnet_chain.params, 1, 0)
    assert connected.state.account(block.header.miner).immature == value
    assert connected.state.minted == devnet_chain.state.minted + value
    assert connected.state.timestamps[-1] == block.header.timestamp


def test_connect_rejects_a_broken_header(devnet_chain: Any, protocol_accounts: Any) -> None:
    miner = protocol_accounts["carol"].keypair
    block = _propose(devnet_chain, miner)
    assert _reason(devnet_chain, _header(block, prev_hash="ab" * 32)) is BlockFailure.PREV_HASH
    assert _reason(devnet_chain, _header(block, height=7)) is BlockFailure.HEIGHT
    assert _reason(devnet_chain, _header(block, network="testnet")) is BlockFailure.NETWORK
    assert _reason(devnet_chain, _header(block, version=2)) is BlockFailure.SCHEMA
    assert _reason(devnet_chain, _header(block, epoch=5)) is BlockFailure.EPOCH
    assert _reason(devnet_chain, _header(block, wins_required=2)) is BlockFailure.DIFFICULTY


def test_connect_rejects_tampered_commitments(devnet_chain: Any, protocol_accounts: Any) -> None:
    miner = protocol_accounts["carol"].keypair
    block = _propose(devnet_chain, miner)
    assert _reason(devnet_chain, _header(block, merkle_root="ab" * 32)) is BlockFailure.MERKLE
    assert _reason(devnet_chain, _header(block, state_root="ab" * 32)) is BlockFailure.STATE_ROOT

    coinbase = block.coinbase
    assert coinbase is not None
    rich = coinbase.model_copy(update={"payload": {**coinbase.payload, "amount": 1}})
    overpaid = block.model_copy(update={"coinbase": rich})
    overpaid = _header(overpaid, merkle_root=merkle_root_of(overpaid))
    assert _reason(devnet_chain, overpaid) is BlockFailure.COINBASE
    assert (
        _reason(devnet_chain, block.model_copy(update={"coinbase": None})) is BlockFailure.COINBASE
    )


def test_a_coinbase_cannot_claim_variant_rewards_without_a_variant_proof(
    devnet_chain: Any, protocol_accounts: Any
) -> None:
    block = _propose(devnet_chain, protocol_accounts["carol"].keypair)
    coinbase = block.coinbase
    assert coinbase is not None
    rewarded = coinbase.model_copy(
        update={"payload": {**coinbase.payload, "variant_rewards": {CHESS960_ASSET_ID: 1}}}
    )
    tampered = block.model_copy(update={"coinbase": rewarded})
    tampered = _header(tampered, merkle_root=merkle_root_of(tampered))
    assert _reason(devnet_chain, tampered) is BlockFailure.COINBASE


@pytest.mark.parametrize(
    "rewards",
    [
        [],
        {CHESS960_ASSET_ID: 0},
        {CHESS960_ASSET_ID: True},
        {"ZQWX": 1},
        {"aa" * 32: 1},
    ],
)
def test_a_coinbase_rejects_malformed_variant_rewards(
    devnet_chain: Any, protocol_accounts: Any, rewards: Any
) -> None:
    block = _propose(devnet_chain, protocol_accounts["carol"].keypair)
    coinbase = block.coinbase
    assert coinbase is not None
    rewarded = coinbase.model_copy(
        update={"payload": {**coinbase.payload, "variant_rewards": rewards}}
    )
    tampered = block.model_copy(update={"coinbase": rewarded})
    tampered = _header(tampered, merkle_root=merkle_root_of(tampered))
    assert _reason(devnet_chain, tampered) is BlockFailure.COINBASE


def test_connect_enforces_the_timestamp_window(devnet_chain: Any, protocol_accounts: Any) -> None:
    miner = protocol_accounts["carol"].keypair
    parent_time = devnet_chain.state.timestamps[-1]
    stale = _propose(devnet_chain, miner, timestamp=parent_time)
    assert _reason(devnet_chain, stale) is BlockFailure.TIMESTAMP
    future = _propose(devnet_chain, miner, timestamp=parent_time + 60 * 60 * 3)
    assert _reason(devnet_chain, future, now=parent_time) is BlockFailure.TIMESTAMP
    relaxed = connect_block(
        future,
        params=devnet_chain.params,
        parent_state=devnet_chain.state,
        parent_hash=devnet_chain.tip_hash,
        book=devnet_chain.book,
    )
    assert relaxed.state.height == 1


def test_connect_requires_the_scheduled_proofs(
    live_chain: Any, chain_match: Any, miner_keys: dict[str, Any]
) -> None:
    chain = live_chain.chain
    match = chain_match(chain, epoch=3)
    miner = miner_keys[match.proof.winner]
    good = _propose(chain, miner, proofs=(match.proof,))
    assert len(good.proofs) == 1
    stripped = good.model_copy(update={"proofs": ()})
    assert _reason(chain, stripped) is BlockFailure.PROOFS


def _drand_mixed_match(
    chain: Any,
    accounts: Any,
    build_match: Any,
    *,
    drand_signature: str = ROUND_ONE_SIGNATURE,
    drand_round: int = 1,
) -> Any:
    """Re-mix the chain's epoch-3 beacon with drand and build a proof on it.

    The epoch record is consensus state, so the proof is checked against the
    beacon the chain actually holds: patching the record is what makes the
    setup the deployed shape (a drand network) rather than the devnet one.
    """
    record = chain.state.epochs[3]
    assert record.beacon is not None and not record.beacon.drand_used
    mixed = compute_beacon(
        network=chain.params.network_id,
        epoch=record.epoch,
        block_hash=record.beacon.block_hash,
        reveals=list(record.beacon.reveals),
        drand_round=drand_round,
        drand_signature=drand_signature,
    )
    chain.state.epochs[record.epoch] = replace(record, beacon=mixed)
    return build_match(
        params=chain.params,
        certificate_accounts=accounts,
        book=chain.book,
        beacon=mixed,
        roster={
            address: RosterEntry(
                address=address,
                max_games=member.max_games,
            )
            for address, member in record.roster.items()
        },
        public_keys=chain.state.public_keys(),
        availability=dict(record.availability),
    )


def test_a_proof_settles_against_a_drand_mixed_beacon(
    live_chain: Any,
    signed_match_builder: Any,
    miner_keys: dict[str, Any],
    protocol_accounts: Any,
) -> None:
    """A beacon mixed with drand must still let its games settle.

    drand is a consensus input on mainnet and testnet, so every beacon there
    carries a quicknet round and signature. The proof checklist rebuilds that
    beacon from the reveals, which needs the pinned verifier: without it the node
    refuses every proof with "cannot be verified without a pinned verifier" and
    no game ever settles on either network.
    """
    chain = live_chain.chain
    match = _drand_mixed_match(chain, protocol_accounts, signed_match_builder)
    block = _propose(chain, miner_keys[match.proof.winner], proofs=(match.proof,))
    assert [proof.proof_id for proof in block.proofs] == [match.proof.proof_id]


def test_a_proof_reuses_the_drand_verification_its_epoch_already_paid_for(
    live_chain: Any,
    signed_match_builder: Any,
    miner_keys: dict[str, Any],
    protocol_accounts: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An epoch's beacon is paired once, not once per proof and per block.

    One BLS12-381 pairing is ~240 ms of pure Python, and the live testnet chain
    showed it inside the node's write lock on every block: each proof re-derives
    its epoch's beacon, which is the same round and signature the boundary block
    attested to. The verifier handed to the proof checklist is the memoised one,
    so the second and every later check of a round is a dict lookup. Without the
    memo this test sees two pairings, one for the announcement and one for the
    block that carries the proof.
    """
    from sccp.chain import block as block_module
    from sccp.protocol import drand

    pairings: list[int] = []
    real_verify = drand._verify

    def counting(message: bytes, signature: bytes) -> bool:
        pairings.append(1)
        return real_verify(message, signature)

    monkeypatch.setattr(drand, "_verify", counting)
    block_module._quicknet_signature.cache_clear()
    try:
        chain = live_chain.chain
        match = _drand_mixed_match(chain, protocol_accounts, signed_match_builder)
        block = _propose(chain, miner_keys[match.proof.winner], proofs=(match.proof,))
        assert len(pairings) == 1, "proposing the proof pairs its epoch's beacon once"
        chain.add_block(block)
        assert len(pairings) == 1, "the block that settles it must reuse that verdict"
    finally:
        block_module._quicknet_signature.cache_clear()


def test_a_foreign_drand_signature_on_the_beacon_is_refused(
    live_chain: Any,
    signed_match_builder: Any,
    miner_keys: dict[str, Any],
    protocol_accounts: Any,
) -> None:
    """Passing the verifier must not turn the beacon check into a formality.

    A signature quicknet published for another round is well-formed BLS, so only
    the pinned key check separates it from a real attestation.
    """
    from sccp.errors import MempoolError

    chain = live_chain.chain
    match = _drand_mixed_match(
        chain,
        protocol_accounts,
        signed_match_builder,
        # round 2's published signature, offered as round 1's attestation
        drand_signature=(
            "b6b6a585449b66eb12e875b64fcbab3799861a00e4dbf092d99e969a5eac57dd"
            "3f798acf61e705fe4f093db926626807"
        ),
    )
    with pytest.raises(MempoolError, match="does not verify"):
        _propose(chain, miner_keys[match.proof.winner], proofs=(match.proof,))


def test_connect_accepts_a_proofless_heartbeat_block(
    live_chain: Any, protocol_accounts: Any
) -> None:
    from sccp.chain.tx import make_coinbase
    from sccp.wallet.service import WalletService

    chain = live_chain.chain
    tx = WalletService(chain.params, chain.state).build_transfer(
        live_chain.faucet, protocol_accounts["alice"].address, 1
    )
    block = _propose(chain, protocol_accounts["carol"].keypair, txs=(tx,))
    assert block.proofs == ()
    coinbase = block.coinbase
    assert coinbase is not None
    assert coinbase.payload["amount"] == tx.fee  # fees only: a heartbeat mints nothing
    connected = connect_block(
        block,
        params=chain.params,
        parent_state=chain.state,
        parent_hash=chain.tip_hash,
        book=chain.book,
    )
    assert connected.state.height == chain.height + 1
    # ``minted`` counts every coinbase credit, so it grows by the fees only: the
    # heartbeat block adds no subsidy to the supply.
    assert connected.state.minted == chain.state.minted + tx.fee
    assert connected.work == 1 << block.header.seal_bits
    difficulty = connected.state.difficulty
    assert difficulty is not None
    assert connected.work < difficulty.work
    account = connected.state.account(block.header.miner)
    assert account.coinbase_queue[-1] == (block.header.height, tx.fee)

    stripped = block.model_copy(
        update={
            "transactions": (),
            "coinbase": make_coinbase(block.header.miner, 0, chain.params.network_id),
        }
    )
    stripped = _header(stripped, merkle_root=merkle_root_of(stripped))
    assert _reason(chain, stripped) is BlockFailure.PROOFS


def test_a_proofless_block_carries_exactly_one_transaction(
    live_chain: Any, protocol_accounts: Any
) -> None:
    """The one-transaction rule is consensus, not builder policy.

    A proofless block is the chain's clock, so a miner that folded the pool into
    one heartbeat could spend an epoch's ledger work without producing the
    blocks that work was meant to buy, and re-freeze the chain at the boundary.
    """
    from sccp.chain.mempool import Mempool
    from sccp.wallet.service import WalletService

    chain = live_chain.chain
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    first = WalletService(chain.params, pool.projection).build_transfer(
        live_chain.faucet, protocol_accounts["alice"].address, 1
    )
    pool.add_transaction(first)
    second = WalletService(chain.params, pool.projection).build_transfer(
        live_chain.faucet, protocol_accounts["bob"].address, 1
    )

    one = _propose(chain, protocol_accounts["carol"].keypair, txs=(first,))
    assert one.proofs == ()
    assert len(one.transactions) == 1
    connected = connect_block(
        one,
        params=chain.params,
        parent_state=chain.state,
        parent_hash=chain.tip_hash,
        book=chain.book,
    )
    assert connected.state.height == chain.height + 1

    two = one.model_copy(update={"transactions": (first, second)})
    two = _header(two, merkle_root=merkle_root_of(two))
    assert _reason(chain, two) is BlockFailure.PROOFS


def test_a_proofless_block_earns_only_its_seal_work(
    live_chain: Any, chain_match: Any, miner_keys: dict[str, Any], protocol_accounts: Any
) -> None:
    """Equal-height blocks: the one carrying the proof must be the heavier."""
    from sccp.wallet.service import WalletService

    chain = live_chain.chain
    match = chain_match(chain, epoch=3)
    miner = miner_keys[match.proof.winner]
    proof_block = _propose(chain, miner, proofs=(match.proof,))
    tx = WalletService(chain.params, chain.state).build_transfer(
        live_chain.faucet, protocol_accounts["alice"].address, 1
    )
    heartbeat = _propose(chain, protocol_accounts["carol"].keypair, txs=(tx,))
    assert proof_block.header.height == heartbeat.header.height
    assert len(proof_block.proofs) == 1 and heartbeat.proofs == ()

    def connect(block: Any) -> Any:
        return connect_block(
            block,
            params=chain.params,
            parent_state=chain.state,
            parent_hash=chain.tip_hash,
            book=chain.book,
        )

    proof_connected = connect(proof_block)
    heartbeat_connected = connect(heartbeat)
    # Both declare the same difficulty, so they differ only in the chess term.
    declared = proof_connected.state.difficulty.work
    assert proof_connected.work == declared
    assert heartbeat_connected.work == declared - heartbeat.header.wins_required * 65536
    assert heartbeat_connected.work == 1 << heartbeat.header.seal_bits
    assert heartbeat_connected.work < proof_connected.work


def test_connect_still_verifies_a_signature_swapped_after_admission(
    live_chain: Any, protocol_accounts: Any
) -> None:
    """The mempool reuses admission's check; consensus never does."""
    from sccp.wallet.service import WalletService

    chain = live_chain.chain
    tx = WalletService(chain.params, chain.state).build_transfer(
        live_chain.faucet, protocol_accounts["alice"].address, 1
    )
    block = _propose(chain, protocol_accounts["carol"].keypair, txs=(tx,))
    forged = tx.model_copy(update={"signature": "00" * 3374})
    tampered = block.model_copy(update={"transactions": (forged,)})
    tampered = _header(tampered, merkle_root=merkle_root_of(tampered))
    assert _reason(chain, tampered) is BlockFailure.TRANSACTIONS


@pytest.mark.parametrize("bad_value", [1.5, 2**64, "\ud800"], ids=str)
def test_connect_rejects_a_body_that_cannot_be_canonicalized(
    live_chain: Any, protocol_accounts: Any, bad_value: object
) -> None:
    """An unencodable payload has no merkle root, so the block is a schema failure.

    ``_check_body`` sizes the block before it recomputes the merkle root; letting
    ``canonical_json`` raise there meant an adversarial block escaped as a bare
    ``SerializationError`` (or, for a surrogate, ``UnicodeEncodeError``).
    """
    from sccp.wallet.service import WalletService

    chain = live_chain.chain
    tx = WalletService(chain.params, chain.state).build_transfer(
        live_chain.faucet, protocol_accounts["alice"].address, 1
    )
    block = _propose(chain, protocol_accounts["carol"].keypair, txs=(tx,))
    broken = tx.model_copy(update={"payload": {**tx.payload, "memo": bad_value}})
    tampered = block.model_copy(update={"transactions": (broken,)})
    assert _reason(chain, tampered) is BlockFailure.SCHEMA


def test_connect_rejects_a_duplicated_transaction(
    live_chain: Any, chain_match: Any, miner_keys: dict[str, Any], protocol_accounts: Any
) -> None:
    from sccp.wallet.service import WalletService

    chain = live_chain.chain
    alice = protocol_accounts["alice"]
    wallet = WalletService(chain.params, chain.state)
    tx = wallet.build_transfer(alice.keypair, protocol_accounts["bob"].address, 1, fee=2_000)
    match = chain_match(chain, epoch=3)
    block = _propose(chain, miner_keys[match.proof.winner], txs=(tx,), proofs=(match.proof,))
    doubled = block.model_copy(update={"transactions": (*block.transactions, tx)})
    doubled = _header(doubled, merkle_root=merkle_root_of(doubled))
    assert _reason(chain, doubled) is BlockFailure.DUPLICATE


def test_the_fee_upgrade_forgets_a_debt_at_the_height_it_names(
    mine_block: Any, protocol_accounts: Any, protocol_book: Any
) -> None:
    """The repair is a scheduled upgrade, not a load-time fixup (audit C-01).

    A chain that ran the old fee rule can hold an account whose balance went
    negative. Every node has to forget that debt at the *same* block, or the
    roots they derive diverge, so the repair lives in block application and is
    gated on the height the upgrade names. The chain here is devnet's genesis
    with that height set to 3, the last block of the bootstrap window.
    """
    from sccp.chain.chain import Chain

    params = DEVNET.model_copy(update={"balance_invariant_height": 3, "genesis_hash": None})
    genesis_block, genesis_state = load_test_genesis(GENESIS_DIR / "devnet.json", params)
    chain = Chain(
        params=params,
        genesis_block=genesis_block,
        genesis_state=genesis_state,
        book=protocol_book,
    )
    debtor = sorted(chain.state.accounts)[0]
    chain.state.ensure(debtor).balance = -DEVNET.min_fee
    chain.state.mark_dirty(debtor)
    miner = protocol_accounts["carol"].keypair

    for height in (1, 2):
        below = mine_block(chain, miner)
        assert below.header.height == height
        # Below the upgrade height the debt is history: it replays unchanged, and
        # the block's own commitment covers it.
        assert chain.state.account(debtor).balance == -DEVNET.min_fee
        assert below.header.state_root == chain.state.state_root()

    repaired = mine_block(chain, miner)
    assert repaired.header.height == 3
    assert chain.state.account(debtor).balance == 0
    # The repair happens before the block's transactions, so the block commits
    # the repaired root rather than one that still carries the debt.
    assert repaired.header.state_root == chain.state.state_root()


def test_the_proof_context_is_built_once_per_epoch_per_block(
    devnet_chain: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ledger-wide indexes are built per block, not per proof (D-05).

    ``_proof_context`` rebuilds ``public_keys()`` and the known game/proof id
    sets, all O(ledger). Called inside the proof loop that costs O(k x ledger)
    per block for values that cannot change while the block is validated. The
    loop now builds one per epoch and layers the live sets on top; this asserts
    both halves -- one build, and the same set objects handed to every proof --
    since either one alone would leave the amplification in place.
    """
    from types import SimpleNamespace

    from sccp.chain import block as block_module
    from sccp.chain.block import apply_block_body

    work = devnet_chain.state.copy()
    header = devnet_chain.tip.header
    built: list[int] = []
    seen: list[tuple[int, object, int, int]] = []

    def fake_context(work_state: object, params: object, record_epoch: int, book: object = None):
        built.append(record_epoch)
        return SimpleNamespace(record_epoch=record_epoch)

    def record_check(*args: Any, **kwargs: Any) -> None:
        seen.append(
            (
                args[3].epoch,
                kwargs["context"],
                id(kwargs["game_hashes"]),
                id(kwargs["proof_ids"]),
            )
        )

    monkeypatch.setattr(block_module, "_proof_context", fake_context)
    monkeypatch.setattr(block_module, "check_proof", record_check)
    monkeypatch.setattr(block_module, "_apply_proof", lambda *args, **kwargs: None)
    proofs: tuple[Any, ...] = (
        SimpleNamespace(epoch=3, loser="aa" * 32, game_hash="bb" * 32, proof_id="cc" * 32),
        SimpleNamespace(epoch=3, loser="dd" * 32, game_hash="ee" * 32, proof_id="ff" * 32),
    )
    apply_block_body(work, devnet_chain.params, header, (), proofs)

    assert built == [3]
    assert [entry[0] for entry in seen] == [3, 3]
    assert seen[0][1] is seen[1][1]
    assert seen[0][2] == seen[1][2]
    assert seen[0][3] == seen[1][3]


def test_witness_forfeit_payouts_split_the_subsidy_slice() -> None:
    """A time-forfeit block pays its witnesses a 10% slice, split exactly.

    The ``witness_time_forfeit_share_bps`` share of the block subsidy (1000 bps on
    devnet) is divided equally across the distinct witnesses named by the
    ``time_forfeit`` proofs, and the integer-division remainder goes to the
    lowest-address witness so the credits sum to exactly the slice. With no
    time-forfeit proof, nobody is paid (docs/design/NO_BOND.md §6).

    An address the claim names is paid only if it could have witnessed the
    certificate's epoch (audit H-06), so a seat registered inside that epoch is
    named in the receipt and paid nothing.
    """
    from types import SimpleNamespace

    params = DEVNET
    assert params.witness_time_forfeit_share_bps == 1_000
    state = State(params=params, height=10, timestamps=[1_700_000_000])
    addresses = ["sccpt1-witness-a", "sccpt1-witness-b", "sccpt1-witness-c"]
    for address in addresses[:2]:
        state.witnesses[address] = WitnessRecord(public_key="ab" * 32, registered_at_height=0)
    # The third seat is registered at height 10, which is inside the epoch the
    # certificate names (devnet opens a new epoch every block).
    assert state.current_epoch() == 10
    state.witnesses[addresses[2]] = WitnessRecord(public_key="cd" * 32, registered_at_height=10)
    # Stand-ins with only the attributes the payout rule reads: the rule is about
    # who is paid and how the slice is split, not about proof serialization.
    final: Any = SimpleNamespace(
        witnesses=[SimpleNamespace(witness=address) for address in addresses]
    )
    claim: Any = SimpleNamespace(clock_evidence=SimpleNamespace(final=final))
    state.timeout_claims["claim"] = claim
    proof: Any = SimpleNamespace(
        termination="time_forfeit",
        timeout_claim_id="claim",
        clock_evidence=None,
        certificate=SimpleNamespace(epoch=10),
        variant="standard",
    )
    subsidy = params.subsidy

    payouts = witness_forfeit_payouts(state, params, [proof], subsidy)

    slice_total = subsidy * params.witness_time_forfeit_share_bps // 10_000
    assert sum(payouts.values()) == slice_total
    assert set(payouts) == set(addresses[:2])
    ordered = sorted(addresses[:2])
    each = slice_total // len(ordered)
    assert payouts[ordered[0]] == each + slice_total - each * len(ordered)
    for address in ordered[1:]:
        assert payouts[address] == each

    # No time-forfeit proof, or no subsidy, pays nobody.
    assert witness_forfeit_payouts(state, params, [], subsidy) == {}
    assert witness_forfeit_payouts(state, params, [proof], 0) == {}

    # A custom token's forfeit never reaches into the native slice: its
    # witnesses are paid out of that token's own mint (token_reward_payouts).
    token_proof: Any = SimpleNamespace(
        termination="time_forfeit",
        timeout_claim_id="claim",
        clock_evidence=None,
        certificate=SimpleNamespace(epoch=10),
        variant="dragonchess",
    )
    assert witness_forfeit_payouts(state, params, [token_proof], subsidy) == {}


def test_token_reward_payouts_split_the_mint_between_sealer_and_winners() -> None:
    """A custom token's mint pays its witnesses, then the sealer, then the winners.

    A custom token's proofs are unweighed extras that any miner may carry, so its
    minted subsidy for the block is divided by a rule that never asks whose proof
    it is: the time-forfeit witness slice in the token itself, then the sealer's
    settlement share, then equal shares across the proofs of that variant. A
    sealer that won every proof still receives the whole mint.
    """
    from types import SimpleNamespace

    params = DEVNET
    assert params.token_settlement_share_bps == 1_000
    asset = "ab" * 32
    variant = VariantParams(
        name="dragonchess",
        rules="chess",
        ruleset="standard",
        asset=asset,
        symbol="DRG",
        display_name="Dragon Chess",
        subsidy=1_000_000,
        min_plies=1,
    )
    variants = {STANDARD_VARIANT: params.standard_variant, variant.name: variant}
    state = State(params=params, height=10, timestamps=[1_700_000_000])
    first: Any = SimpleNamespace(
        variant=variant.name,
        winner="sccpt1-alice",
        proof_id="aa",
        termination="checkmate",
        timeout_claim_id=None,
    )
    second: Any = SimpleNamespace(
        variant=variant.name,
        winner="sccpt1-bob",
        proof_id="bb",
        termination="checkmate",
        timeout_claim_id=None,
    )

    credits, witness_payouts = token_reward_payouts(
        state, params, "sccpt1-miner", (first, second), {asset: 1_000_000}, variants
    )

    assert witness_payouts == {}
    assert credits == {
        asset: {"sccpt1-miner": 100_000, "sccpt1-alice": 450_000, "sccpt1-bob": 450_000}
    }
    assert sum(credits[asset].values()) == 1_000_000

    # The sealer won every proof of that variant: the settlement share plus the
    # winner shares is the whole mint, exactly as a self-mined token always paid.
    own: Any = SimpleNamespace(
        variant=variant.name,
        winner="sccpt1-miner",
        proof_id="aa",
        termination="checkmate",
        timeout_claim_id=None,
    )
    credits, _ = token_reward_payouts(
        state, params, "sccpt1-miner", (own,), {asset: 1_000_000}, variants
    )
    assert credits == {asset: {"sccpt1-miner": 1_000_000}}

    # An amount too small to split still credits every unit: the remainder goes to
    # the lowest ``proof_id``, whichever order the body lists them in.
    credits, _ = token_reward_payouts(
        state, params, "sccpt1-miner", (second, first), {asset: 101}, variants
    )
    assert credits == {asset: {"sccpt1-miner": 10, "sccpt1-alice": 46, "sccpt1-bob": 45}}

    # A one-unit mint cannot give a second proof a share at all.
    credits, _ = token_reward_payouts(
        state, params, "sccpt1-miner", (first, second), {asset: 1}, variants
    )
    assert credits == {asset: {"sccpt1-alice": 1}}

    # Nothing is minted for a zero amount, and a variant no proof names falls to
    # the sealer rather than dropping a minted unit on the floor.
    assert token_reward_payouts(state, params, "sccpt1-miner", (), {asset: 0}, variants) == (
        {},
        {},
    )
    credits, _ = token_reward_payouts(state, params, "sccpt1-miner", (), {asset: 500}, variants)
    assert credits == {asset: {"sccpt1-miner": 500}}

    # A sealer's cut of zero leaves the whole remainder to the proofs.
    no_cut = params.model_copy(update={"token_settlement_share_bps": 0})
    credits, _ = token_reward_payouts(
        state, no_cut, "sccpt1-miner", (first, second), {asset: 1_000_000}, variants
    )
    assert credits == {asset: {"sccpt1-alice": 500_000, "sccpt1-bob": 500_000}}

    # A time-forfeit proof pays its clock witnesses out of the token's own slice.
    state.witnesses["sccpt1-witness"] = WitnessRecord(public_key="ab" * 32, registered_at_height=0)
    final: Any = SimpleNamespace(witnesses=[SimpleNamespace(witness="sccpt1-witness")])
    claim: Any = SimpleNamespace(clock_evidence=SimpleNamespace(final=final))
    state.timeout_claims["claim"] = claim
    forfeit: Any = SimpleNamespace(
        variant=variant.name,
        winner="sccpt1-alice",
        proof_id="cc",
        termination="time_forfeit",
        timeout_claim_id="claim",
        clock_evidence=None,
        certificate=SimpleNamespace(epoch=10),
    )

    credits, witness_payouts = token_reward_payouts(
        state, params, "sccpt1-miner", (forfeit,), {asset: 1_000_000}, variants
    )

    slice_total = 1_000_000 * params.witness_time_forfeit_share_bps // 10_000
    assert witness_payouts == {asset: {"sccpt1-witness": slice_total}}
    remainder = 1_000_000 - slice_total
    settlement = remainder * params.token_settlement_share_bps // 10_000
    assert credits == {asset: {"sccpt1-miner": settlement, "sccpt1-alice": remainder - settlement}}
    assert sum(witness_payouts[asset].values()) + sum(credits[asset].values()) == 1_000_000

    # A witness slice of the whole mint leaves the sealer and the proofs nothing.
    all_witnesses = params.model_copy(update={"witness_time_forfeit_share_bps": 10_000})
    credits, witness_payouts = token_reward_payouts(
        state, all_witnesses, "sccpt1-miner", (forfeit,), {asset: 1_000_000}, variants
    )
    assert witness_payouts == {asset: {"sccpt1-witness": 1_000_000}}
    assert credits == {}


def test_apply_block_rewards_credits_token_witnesses_spendable() -> None:
    """A token's witness slice is spendable at once, and its mint still adds up.

    ``credits`` (sealer and winners) mature like the native coinbase; the token's
    time-forfeit witness slice is service income paid spendable and counted as
    minted, so ``minted_assets`` equals the coinbase's ``variant_rewards`` either
    way.
    """
    params = DEVNET
    asset = "cd" * 32
    miner = "sccpt1miner0"
    witness = "sccpt1witness0"
    state = State(params=params, height=9, timestamps=[1_700_000_000])
    header = BlockHeader(
        version=HEADER_VERSION,
        network=params.network_id,
        height=10,
        prev_hash=ZERO_HASH,
        merkle_root=ZERO_HASH,
        state_root=ZERO_HASH,
        roster_root=ZERO_HASH,
        timestamp=1_700_000_010,
        epoch=0,
        beacon_hash=ZERO_HASH,
        wins_required=params.wins_required,
        seal_bits=0,
        seal_nonce=0,
        miner=miner,
    )
    rewards = BlockRewards(
        subsidy=0,
        witness_payouts={},
        witness_slice=0,
        reserve_share=0,
        burn_share=0,
        fees=0,
        coinbase_value=0,
        variant_rewards={asset: 7},
        token_payouts={asset: {miner: 3}},
        token_witness_payouts={asset: {witness: 4}},
    )

    apply_block_rewards(state, params, header, rewards)

    assert state.minted_assets[asset] == 7
    assert state.asset_balance(witness, asset) == 4, "spendable, not matured"
    assert state.account(witness).immature_assets == {}
    assert state.account(miner).immature_assets[asset] == 3


def _check(
    chain: Any, header: Any, proof: Any, *, opponents: set[str] | None = None, **kwargs: Any
) -> Any:
    """``check_proof`` against the chain's own state, with the block-level sets defaulted."""
    return check_proof(
        chain.state,
        chain.params,
        header,
        proof,
        opponents=set() if opponents is None else opponents,
        game_hashes=kwargs.pop("game_hashes", set()),
        proof_ids=kwargs.pop("proof_ids", set()),
        book=chain.book,
        **kwargs,
    )


def _refuses(chain: Any, header: Any, proof: Any, **kwargs: Any) -> BlockFailure:
    with pytest.raises(BlockValidationError) as caught:
        _check(chain, header, proof, **kwargs)
    return caught.value.reason


@pytest.fixture()
def proof_header(live_chain: Any, chain_match: Any, miner_keys: dict[str, Any]) -> Any:
    """A valid epoch-3 proof, and the header it was mined under."""
    chain = live_chain.chain
    match = chain_match(chain, epoch=3)
    block = _propose(chain, miner_keys[match.proof.winner], proofs=(match.proof,))
    return chain, match.proof, block.header


def test_check_proof_binds_the_proof_to_the_chain_and_its_variant(
    proof_header: Any,
) -> None:
    """Every "which game is this?" question is answered before anything is replayed."""
    chain, proof, header = proof_header
    other_network = proof.model_copy(update={"network": "testnet"})
    assert _refuses(chain, header, other_network) is BlockFailure.PROOFS

    unknown_variant = proof.model_copy(update={"variant": "no-such-variant"})
    assert _refuses(chain, header, unknown_variant) is BlockFailure.PROOFS

    cert_variant = proof.model_copy(
        update={"certificate": proof.certificate.model_copy(update={"variant": "no-such-variant"})}
    )
    assert _refuses(chain, header, cert_variant) is BlockFailure.PROOFS

    opening_variant = proof.model_copy(
        update={"opening": proof.opening.model_copy(update={"variant": "no-such-variant"})}
    )
    assert _refuses(chain, header, opening_variant) is BlockFailure.PROOFS


def test_a_proof_belongs_to_the_miner_that_mined_it(proof_header: Any) -> None:
    """A weighed proof is the sealer's own win: a standard game it did not win is refused.

    A custom token's proof may be carried by any sealer (it is an unweighed extra,
    see ``weighed_proofs``); standard chess is the weighed kind, so its proof has
    to be the block miner's own.
    """
    chain, proof, header = proof_header
    stranger = proof.certificate.black
    moved = proof.model_copy(update={"winner": stranger})
    assert _refuses(chain, header, moved) is BlockFailure.PROOFS


def test_a_proof_must_point_at_a_finished_epoch(proof_header: Any) -> None:
    chain, proof, header = proof_header
    same_epoch = proof.model_copy(update={"epoch": header.epoch})
    assert _refuses(chain, header, same_epoch) is BlockFailure.PROOFS

    genesis_epoch = proof.model_copy(update={"epoch": 0})
    assert _refuses(chain, header, genesis_epoch) is BlockFailure.PROOFS


def test_a_proof_needs_both_seats_on_the_epoch_roster(proof_header: Any) -> None:
    """The roster is the entry list: a win against someone who sat out that epoch is not one."""
    chain, proof, header = proof_header
    from dataclasses import replace as _replace

    record = chain.state.epochs[proof.epoch]
    no_loser = {seat: entry for seat, entry in record.roster.items() if seat != proof.loser}
    chain.state.epochs[proof.epoch] = _replace(record, roster=no_loser)
    assert _refuses(chain, header, proof) is BlockFailure.PROOFS


def test_a_proof_needs_the_winner_on_the_roster(proof_header: Any) -> None:
    chain, proof, header = proof_header
    from dataclasses import replace as _replace

    record = chain.state.epochs[proof.epoch]
    no_winner = {seat: entry for seat, entry in record.roster.items() if seat != proof.winner}
    chain.state.epochs[proof.epoch] = _replace(record, roster=no_winner)
    assert _refuses(chain, header, proof) is BlockFailure.PROOFS


def test_a_seat_registered_for_another_variant_cannot_settle_this_one(
    proof_header: Any,
) -> None:
    chain, proof, header = proof_header
    from dataclasses import replace as _replace

    record = chain.state.epochs[proof.epoch]
    mixed = dict(record.roster)
    mixed[proof.winner] = mixed[proof.winner].model_copy(update={"variant": "other"})
    chain.state.epochs[proof.epoch] = _replace(record, roster=mixed)
    assert _refuses(chain, header, proof) is BlockFailure.PROOFS


def test_one_block_may_not_settle_the_same_opponent_or_game_twice(
    proof_header: Any,
) -> None:
    """Two proofs for one game is the double-spend this check exists to stop."""
    chain, proof, header = proof_header
    assert _refuses(chain, header, proof, opponents={proof.loser}) is BlockFailure.PROOFS
    assert _refuses(chain, header, proof, game_hashes={proof.game_hash}) is BlockFailure.DUPLICATE
    assert _refuses(chain, header, proof, proof_ids={proof.proof_id}) is BlockFailure.DUPLICATE


def test_a_win_is_claimable_only_inside_its_window(proof_header: Any) -> None:
    """Too early and the epoch has not ended; too late and the claim window has closed."""
    chain, proof, header = proof_header
    ended = epoch_end_height(proof.epoch, chain.params)
    early = header.model_copy(update={"epoch": header.epoch + 1, "height": max(ended - 1, 0)})
    assert _refuses(chain, early, proof) is BlockFailure.PROOFS

    late = header.model_copy(
        update={
            "epoch": header.epoch + 1,
            "height": ended + chain.params.claim_window + 1,
        }
    )
    assert _refuses(chain, late, proof) is BlockFailure.PROOFS


def test_low_ply_and_time_forfeit_are_checked_against_the_variant(
    proof_header: Any,
) -> None:
    chain, proof, header = proof_header
    flipped = proof.model_copy(update={"low_ply": not proof.low_ply})
    assert _refuses(chain, header, flipped) is BlockFailure.PROOFS

    forfeit = proof.model_copy(update={"termination": "time_forfeit"})
    assert _refuses(chain, header, forfeit) is BlockFailure.PROOFS
