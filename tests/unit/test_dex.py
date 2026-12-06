"""The DEX: constant-product pools as a consensus state transition."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from sccp.chain.dex import (
    MINIMUM_LIQUIDITY,
    NATIVE_ASSET,
    added_shares,
    deposit_amounts,
    initial_shares,
    normalize_pair,
    proportional_amount,
    removed_amounts,
    swap_output,
)
from sccp.chain.dex import (
    pool_id as derive_pool_id,
)
from sccp.chain.genesis import faucet_keypair
from sccp.chain.state import Pool, State, TokenRecord
from sccp.chain.tx import (
    MAX_SWAP_DEADLINE_BLOCKS,
    TxFailure,
    apply_transaction,
    plan_swaps,
    sign_transaction,
    validate_transaction,
)
from sccp.config import C960, C960_ASSET_ID, C960_VARIANT, DEVNET
from sccp.crypto.address import encode_address
from sccp.errors import StateError, TxValidationError
from sccp.protocol.models import Transaction, TxType

COINS = 100_000_000
HEIGHT = 5
START = 1_700_000_000


def _state(accounts: Mapping[str, Any]) -> State:
    state = State(params=DEVNET, height=HEIGHT - 1, timestamps=[START])
    state.tokens[C960_VARIANT] = TokenRecord(
        name=C960_VARIANT,
        variant=C960,
        owner=next(iter(accounts.values())).address,
        registered_at_height=0,
    )
    for account in accounts.values():
        entry = state.ensure(account.address)
        entry.public_key = account.keypair.public_key_hex
        entry.balance = 1_000 * COINS
        entry.assets[C960_ASSET_ID] = 100 * COINS
    return state


def _tx(keypair: Any, kind: TxType, nonce: int, payload: dict[str, object]) -> Transaction:
    unsigned = Transaction(
        network=DEVNET.network_id,
        type=kind,
        sender=encode_address(keypair.public_key_bytes, DEVNET),
        nonce=nonce,
        fee=DEVNET.min_fee,
        payload={"public_key": keypair.public_key_hex, **payload},
    )
    return sign_transaction(keypair, unsigned)


def _apply(state: State, tx: Transaction, *, plan: Mapping[str, Any] | None = None) -> None:
    validate_transaction(tx, DEVNET, state, height=HEIGHT)
    apply_transaction(state, tx, height=HEIGHT, swap_plan=plan)


def _swap(
    keypair: Any,
    pool_id: str,
    *,
    amount_in: int,
    min_amount_out: int = 0,
    nonce: int = 0,
    asset_in: str | None = None,
    deadline: int = HEIGHT + 10,
) -> Transaction:
    payload: dict[str, object] = {
        "pool_id": pool_id,
        "amount_in": amount_in,
        "min_amount_out": min_amount_out,
        "deadline_height": deadline,
    }
    if asset_in is not None:
        payload["asset_in"] = asset_in
    return _tx(keypair, TxType.SWAP, nonce, payload)


def _reason(state: State, tx: Transaction) -> TxFailure:
    with pytest.raises(TxValidationError) as excinfo:
        validate_transaction(tx, DEVNET, state, height=HEIGHT)
    return excinfo.value.reason


def _create(
    keypair: Any,
    native_amount: int,
    token_amount: int,
    *,
    nonce: int = 0,
    asset: str = C960_ASSET_ID,
) -> Transaction:
    return _tx(
        keypair,
        TxType.CREATE_POOL,
        nonce,
        {
            "asset_b": asset,
            "amount_a": native_amount,
            "amount_b": token_amount,
        },
    )


def test_create_pool_mints_shares_and_holds_both_reserves(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    before_native = state.account(alice.address).balance
    before_token = state.asset_balance(alice.address, C960_ASSET_ID)

    native_amount = 10 * COINS
    token_amount = 20 * COINS
    tx = _create(alice.keypair, native_amount, token_amount)
    _apply(state, tx)

    expected_id = derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)
    pool = state.pools[expected_id]
    expected_shares = initial_shares(native_amount, token_amount)
    assert pool.asset_a == NATIVE_ASSET
    assert pool.asset_b == C960_ASSET_ID
    assert (pool.reserve_a, pool.reserve_b) == (native_amount, token_amount)
    # The floor is counted in total_shares and owned by nobody, so the creator's
    # ledger starts exactly MINIMUM_LIQUIDITY short of the pool's share count.
    assert pool.total_shares == expected_shares
    assert pool.shares == {alice.address: expected_shares - MINIMUM_LIQUIDITY}
    assert sum(pool.shares.values()) == pool.total_shares - MINIMUM_LIQUIDITY
    assert state.account(alice.address).balance == before_native - native_amount - DEVNET.min_fee
    assert state.asset_balance(alice.address, C960_ASSET_ID) == before_token - token_amount


def test_add_liquidity_is_proportional_to_the_pool(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    native_amount = 10 * COINS
    token_amount = 20 * COINS
    _apply(state, _create(alice.keypair, native_amount, token_amount))
    pool_id = derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)
    pool = state.pools[pool_id]
    before = pool.total_shares
    owned_before = pool.shares[alice.address]

    extra_native = 5 * COINS
    extra_token = 10 * COINS
    tx = _tx(
        alice.keypair,
        TxType.ADD_LIQUIDITY,
        1,
        {"pool_id": pool_id, "amount_a": extra_native, "amount_b": extra_token},
    )
    _apply(state, tx)

    expected = added_shares(native_amount, token_amount, before, extra_native, extra_token)
    used_a, used_b = deposit_amounts(native_amount, token_amount, before, expected)
    assert expected > 0
    assert (used_a, used_b) == (extra_native, extra_token)
    assert pool.reserve_a == native_amount + used_a
    assert pool.reserve_b == token_amount + used_b
    assert pool.total_shares == before + expected
    assert pool.shares[alice.address] == owned_before + expected


def test_a_swap_fills_at_the_blocks_clearing_price(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    _apply(state, _create(alice.keypair, 10 * COINS, 20 * COINS))
    pool_id = derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)
    pool = state.pools[pool_id]
    amount_in = COINS
    expected_out = swap_output(10 * COINS, 20 * COINS, amount_in, DEVNET.dex_fee_bps)
    assert expected_out > 0

    tx = _swap(bob.keypair, pool_id, amount_in=amount_in, min_amount_out=expected_out)
    plan = plan_swaps(state, [tx], fee_bps=DEVNET.dex_fee_bps)
    _apply(state, tx, plan=plan)

    assert pool.reserve_a == 11 * COINS
    assert pool.reserve_b == 20 * COINS - expected_out
    assert state.asset_balance(bob.address, C960_ASSET_ID) == 100 * COINS + expected_out
    assert state.account(bob.address).balance == 1_000 * COINS - amount_in - DEVNET.min_fee


def test_an_order_below_its_limit_is_cancelled_not_failed(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    _apply(state, _create(alice.keypair, 10 * COINS, 20 * COINS))
    pool_id = derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)
    pool = state.pools[pool_id]
    before = (pool.reserve_a, pool.reserve_b, state.account(bob.address).balance)

    greedy = _swap(bob.keypair, pool_id, amount_in=COINS, min_amount_out=20 * COINS)
    plan = plan_swaps(state, [greedy], fee_bps=DEVNET.dex_fee_bps)
    _apply(state, greedy, plan=plan)

    # Nothing moved except the nonce and the fee: the order was cancelled.
    assert (pool.reserve_a, pool.reserve_b) == before[:2]
    assert state.account(bob.address).balance == before[2] - DEVNET.min_fee
    assert state.account(bob.address).nonce == 1
    assert state.asset_balance(bob.address, C960_ASSET_ID) == 100 * COINS


def test_two_swaps_in_one_block_pay_the_same_price_whatever_their_order(
    protocol_accounts: Mapping[str, Any],
) -> None:
    """The property the auction exists for: block order cannot move the price."""
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    carol = protocol_accounts["carol"]

    def settle(order: tuple[str, ...]) -> tuple[int, int, dict[str, int]]:
        state = _state(protocol_accounts)
        _apply(state, _create(alice.keypair, 10 * COINS, 20 * COINS))
        pool_id = derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)
        first = _swap(bob.keypair, pool_id, amount_in=COINS)
        second = _swap(carol.keypair, pool_id, amount_in=2 * COINS)
        by_name = {"bob": first, "carol": second}
        transactions = [by_name[name] for name in order]
        plan = plan_swaps(state, transactions, fee_bps=DEVNET.dex_fee_bps)
        for tx in transactions:
            _apply(state, tx, plan=plan)
        pool = state.pools[pool_id]
        balances = {
            bob.address: state.asset_balance(bob.address, C960_ASSET_ID),
            carol.address: state.asset_balance(carol.address, C960_ASSET_ID),
        }
        return pool.reserve_a, pool.reserve_b, balances

    forward = settle(("bob", "carol"))
    backward = settle(("carol", "bob"))
    assert forward == backward
    # The clearing price is the batch's, not the marginal price of either order.
    single = swap_output(10 * COINS, 20 * COINS, COINS, DEVNET.dex_fee_bps)
    assert forward[2][bob.address] - 100 * COINS != single


def test_a_block_applies_the_auction_through_apply_block_body(
    protocol_accounts: Mapping[str, Any],
) -> None:
    """The block path, not only the helper, fills a batch at one price."""
    from sccp.chain.block import HEADER_VERSION, apply_block_body
    from sccp.chain.state import ZERO_HASH
    from sccp.protocol.models import BlockHeader

    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    carol = protocol_accounts["carol"]
    _apply(state, _create(alice.keypair, 10 * COINS, 20 * COINS))
    pool_id = derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)
    first = _swap(bob.keypair, pool_id, amount_in=COINS)
    second = _swap(carol.keypair, pool_id, amount_in=2 * COINS)
    header = BlockHeader(
        version=HEADER_VERSION,
        network=DEVNET.network_id,
        height=HEIGHT,
        prev_hash="00" * 32,
        merkle_root=ZERO_HASH,
        state_root=ZERO_HASH,
        roster_root=ZERO_HASH,
        timestamp=START + 1,
        epoch=0,
        beacon_hash=ZERO_HASH,
        wins_required=DEVNET.wins_required,
        seal_bits=0,
        seal_nonce=0,
        miner=alice.address,
    )
    work = state.copy()
    work.height = HEIGHT
    work.timestamps = [START, START + 1]
    apply_block_body(work, DEVNET, header, (first, second), ())

    pool = work.pools[pool_id]
    gained_bob = work.asset_balance(bob.address, C960_ASSET_ID) - 100 * COINS
    gained_carol = work.asset_balance(carol.address, C960_ASSET_ID) - 100 * COINS
    # Same clear price for both orders: two units in pay exactly twice one unit.
    assert gained_bob > 0 and gained_carol == 2 * gained_bob
    assert pool.reserve_a == 13 * COINS
    assert pool.reserve_b == 20 * COINS - gained_bob - gained_carol


def test_a_swap_deadline_is_bounded_at_both_ends(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    _apply(state, _create(alice.keypair, 10 * COINS, 20 * COINS))
    pool_id = derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)

    stale = _swap(bob.keypair, pool_id, amount_in=1, deadline=HEIGHT - 1)
    assert _reason(state, stale) is TxFailure.WINDOW
    distant = _swap(
        bob.keypair, pool_id, amount_in=1, deadline=HEIGHT + MAX_SWAP_DEADLINE_BLOCKS + 1
    )
    assert _reason(state, distant) is TxFailure.WINDOW
    last = _swap(bob.keypair, pool_id, amount_in=1, deadline=HEIGHT + MAX_SWAP_DEADLINE_BLOCKS)
    validate_transaction(last, DEVNET, state, height=HEIGHT)


def test_removing_every_owned_share_leaves_the_locked_floor_in_the_pool(
    protocol_accounts: Mapping[str, Any],
) -> None:
    """The floor is unreachable: a full redemption still leaves a pool behind."""
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    _apply(state, _create(alice.keypair, 10 * COINS, 20 * COINS))
    pool_id = derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)
    pool = state.pools[pool_id]
    shares = pool.shares[alice.address]
    before_native = state.account(alice.address).balance
    before_token = state.asset_balance(alice.address, C960_ASSET_ID)

    tx = _tx(
        alice.keypair,
        TxType.REMOVE_LIQUIDITY,
        1,
        {"pool_id": pool_id, "shares": shares},
    )
    _apply(state, tx)

    # Every share alice owned is gone, the pool is not: the locked floor and the
    # dust backing it stay behind, and no address can name them.
    assert pool_id in state.pools
    assert pool.total_shares == MINIMUM_LIQUIDITY
    assert pool.shares == {}
    assert pool.reserve_a < 1_000 and pool.reserve_b < 2_000
    assert state.account(alice.address).balance > before_native
    assert state.asset_balance(alice.address, C960_ASSET_ID) > before_token

    # A pool nobody owns can still be deposited into: the floor is a price, not
    # a tombstone.
    bob = protocol_accounts["bob"]
    deposit = _tx(
        bob.keypair,
        TxType.ADD_LIQUIDITY,
        0,
        {"pool_id": pool_id, "amount_a": 1_000_000, "amount_b": 2_000_000},
    )
    _apply(state, deposit)
    assert pool.shares[bob.address] > 0


def test_a_depositor_keeps_the_unused_side_of_a_lopsided_deposit(
    protocol_accounts: Mapping[str, Any],
) -> None:
    """The pool takes what the minted shares are worth, and nothing more.

    This is the donation a first depositor used to harvest: a deposit minted
    ``min(by_a, by_b)`` shares while *both* amounts were debited in full, so the
    excess side stayed in the pool for the existing holders to withdraw.
    """
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    _apply(state, _create(alice.keypair, 10 * COINS, 20 * COINS))
    pool_id = derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)
    pool = state.pools[pool_id]
    shares_before = pool.total_shares
    reserve_a, reserve_b = pool.reserve_a, pool.reserve_b
    native_before = state.account(bob.address).balance
    token_before = state.asset_balance(bob.address, C960_ASSET_ID)

    amount_a, amount_b = 5 * COINS, 1 * COINS  # far off the pool's 1:2 ratio
    tx = _tx(
        bob.keypair,
        TxType.ADD_LIQUIDITY,
        0,
        {"pool_id": pool_id, "amount_a": amount_a, "amount_b": amount_b},
    )
    _apply(state, tx)

    minted = pool.total_shares - shares_before
    used_a, used_b = deposit_amounts(reserve_a, reserve_b, shares_before, minted)
    assert minted == amount_b * shares_before // reserve_b  # the scarce side caps it
    assert used_b == amount_b
    assert used_a < amount_a  # the excess native side is not taken
    assert native_before - state.account(bob.address).balance == used_a + DEVNET.min_fee
    assert token_before - state.asset_balance(bob.address, C960_ASSET_ID) == used_b
    assert (pool.reserve_a, pool.reserve_b) == (reserve_a + used_a, reserve_b + used_b)


def test_remove_liquidity_rejects_more_than_the_sender_owns(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    _apply(state, _create(alice.keypair, 10 * COINS, 20 * COINS))
    pool_id = derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)
    tx = _tx(
        bob.keypair,
        TxType.REMOVE_LIQUIDITY,
        0,
        {"pool_id": pool_id, "shares": 1},
    )
    assert _reason(state, tx) is TxFailure.BALANCE


def test_pools_are_committed_by_state_root_and_snapshots(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    empty_root = state.state_root()
    _apply(state, _create(alice.keypair, 10 * COINS, 20 * COINS))
    assert state.state_root() != empty_root

    restored = State.from_snapshot(DEVNET, state.snapshot())
    pool_id = derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)
    assert restored.pools == state.pools
    assert restored.pools[pool_id].shares == state.pools[pool_id].shares
    assert restored.state_root() == state.state_root()


def test_pool_rejects_an_unordered_book_or_more_shares_than_exist() -> None:
    pool_id = derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)
    with pytest.raises(StateError):
        Pool(
            pool_id,
            C960_ASSET_ID,
            NATIVE_ASSET,
            1,
            1,
            1,
            {"sccpt1alice": 1},
        )
    # Shares nobody can name -- the locked floor -- are legal; more shares than
    # the pool has issued are not.
    Pool(pool_id, NATIVE_ASSET, C960_ASSET_ID, 1, 1, 2, {"sccpt1alice": 1})
    with pytest.raises(StateError, match="must not exceed total_shares"):
        Pool(pool_id, NATIVE_ASSET, C960_ASSET_ID, 1, 1, 1, {"sccpt1alice": 2})


def test_duplicate_pool_and_unknown_asset_are_refused(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    _apply(state, _create(alice.keypair, 10 * COINS, 20 * COINS))
    duplicate = _create(alice.keypair, 10 * COINS, 20 * COINS, nonce=1)
    assert _reason(state, duplicate) is TxFailure.DUPLICATE

    unknown = _create(alice.keypair, 10 * COINS, 20 * COINS, nonce=1, asset="ab" * 32)
    assert _reason(state, unknown) is TxFailure.TYPE


def test_a_create_pool_transaction_survives_a_real_block(
    devnet_chain: Any, mine_block: Any
) -> None:
    """The builder, block validation and state root all see the new pool."""
    faucet = faucet_keypair("devnet")
    address = encode_address(faucet.public_key_bytes, DEVNET)
    devnet_chain.state.ensure(address).assets[C960_ASSET_ID] = 20 * COINS
    tx = _create(faucet, 10 * COINS, 20 * COINS)

    block = mine_block(devnet_chain, faucet, txs=(tx,))

    assert len(block.transactions) == 1
    assert devnet_chain.height == 1
    pool_id = derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)
    assert pool_id in devnet_chain.state.pools
    assert devnet_chain.state.pools[pool_id].reserve_b == 20 * COINS


def test_a_first_depositor_cannot_skew_the_pool_or_keep_the_excess(
    protocol_accounts: Mapping[str, Any],
) -> None:
    """Audit H-01, re-run against the fix.

    The repro was one pool, two deposits and one withdrawal: create at the
    smallest legal size, deposit hugely lopsidedly so the next deposit mints one
    share, then withdraw. Three things now stop it: a pool below the locked floor
    cannot be created at all, a lopsided deposit is only debited for the shares it
    mints (so the skew never lands in the reserves), and the depositor who follows
    pays exactly what their shares are worth.
    """
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    pool_id = derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)

    def wallet(address: str) -> tuple[int, int]:
        return state.account(address).balance, state.asset_balance(address, C960_ASSET_ID)

    # 1. The pool the repro created is not creatable: isqrt(1 * 1) < the floor.
    dust = _create(alice.keypair, 1, 1)
    assert _reason(state, dust) is TxFailure.TYPE
    assert _reason(state, _create(alice.keypair, 31, 32)) is TxFailure.TYPE  # isqrt == 31

    # 2. A real pool keeps its floor, and a lopsided deposit cannot donate value
    #    into it to move the price: the excess stays with the depositor.
    attacker_before = wallet(alice.address)
    _apply(state, _create(alice.keypair, 100 * COINS, 50 * COINS))
    pool = state.pools[pool_id]
    assert pool.total_shares - pool.shares[alice.address] == MINIMUM_LIQUIDITY
    reserves = (pool.reserve_a, pool.reserve_b)
    shares_before = pool.total_shares
    _apply(
        state,
        _tx(
            alice.keypair,
            TxType.ADD_LIQUIDITY,
            1,
            {"pool_id": pool_id, "amount_a": 500 * COINS, "amount_b": 1},
        ),
    )
    minted = pool.total_shares - shares_before
    assert minted == 1  # the one-unit side caps the mint, as the repro had it
    # The whole lopsided amount is *not* in the pool: only the two units the one
    # share is worth are, so the price per share did not move.
    assert (pool.reserve_a - reserves[0], pool.reserve_b - reserves[1]) == deposit_amounts(
        reserves[0], reserves[1], shares_before, minted
    )

    # 3. The victim's deposit is priced, not confiscated.
    victim_before = wallet(bob.address)
    deposit = (10 * COINS, 10 * COINS)
    _apply(
        state,
        _tx(
            bob.keypair,
            TxType.ADD_LIQUIDITY,
            0,
            {"pool_id": pool_id, "amount_a": deposit[0], "amount_b": deposit[1]},
        ),
    )
    victim_shares = pool.shares[bob.address]
    paid = (
        victim_before[0] - state.account(bob.address).balance - DEVNET.min_fee,
        victim_before[1] - state.asset_balance(bob.address, C960_ASSET_ID),
    )
    claim = (
        pool.reserve_a * victim_shares // pool.total_shares,
        pool.reserve_b * victim_shares // pool.total_shares,
    )
    assert paid[0] <= deposit[0] and paid[1] <= deposit[1]
    # Paid and claim are the same quantity up to integer rounding, where the
    # repro had the token side confiscated whole.
    assert claim[0] + 4 >= paid[0]
    assert claim[1] + 4 >= paid[1]

    # 4. And the round trip is not a source of income for the attacker.
    _apply(
        state,
        _tx(
            alice.keypair,
            TxType.REMOVE_LIQUIDITY,
            2,
            {"pool_id": pool_id, "shares": pool.shares[alice.address]},
        ),
    )
    attacker_after = wallet(alice.address)
    assert attacker_after[0] < attacker_before[0] - 2 * DEVNET.min_fee
    # The attacker recovers their own deposit and not one unit more: the repro
    # had them net +333,333,333 native and +666,666,666 token.
    assert attacker_after[1] <= attacker_before[1]
    # The victim's claim survived the attacker leaving the pool.
    assert pool.reserve_a * victim_shares // pool.total_shares > 0
    assert pool.reserve_b * victim_shares // pool.total_shares > 0


def test_a_deposit_states_its_own_floor_on_shares(
    protocol_accounts: Mapping[str, Any],
) -> None:
    """``min_shares`` is the depositor's bound, the deposit-side ``min_amount_out``."""
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    _apply(state, _create(alice.keypair, 10 * COINS, 20 * COINS))
    pool_id = derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)
    pool = state.pools[pool_id]
    amount_a, amount_b = 1 * COINS, 2 * COINS
    minted = added_shares(pool.reserve_a, pool.reserve_b, pool.total_shares, amount_a, amount_b)
    assert minted > 0

    def deposit(minimum: object, *, nonce: int = 0) -> Transaction:
        return _tx(
            bob.keypair,
            TxType.ADD_LIQUIDITY,
            nonce,
            {
                "pool_id": pool_id,
                "amount_a": amount_a,
                "amount_b": amount_b,
                "min_shares": minimum,
            },
        )

    # Exactly what the ratio promises, one more than it promises, and nothing.
    validate_transaction(deposit(minted), DEVNET, state, height=HEIGHT)
    validate_transaction(deposit(0), DEVNET, state, height=HEIGHT)
    assert _reason(state, deposit(minted + 1)) is TxFailure.TYPE
    assert _reason(state, deposit(-1)) is TxFailure.SCHEMA
    # The bound is optional, so a payload without it keeps its old meaning.
    _apply(state, deposit(minted))
    assert pool.shares[bob.address] == minted


def test_the_pure_dex_helpers_cover_zero_and_invalid_inputs() -> None:
    assert normalize_pair("b", 2, "a", 1) == ("a", 1, "b", 2)
    assert normalize_pair("a", 1, "b", 2) == ("a", 1, "b", 2)
    with pytest.raises(StateError, match="two different assets"):
        normalize_pair("a", 1, "a", 2)
    with pytest.raises(StateError, match="two different assets"):
        derive_pool_id("a", "a")

    assert initial_shares(0, 5) == 0
    assert added_shares(0, 1, 1, 1, 1) == 0
    assert added_shares(1, 0, 1, 1, 1) == 0
    assert added_shares(0, 0, 1, 1, 1) == 0
    assert added_shares(1, 1, 0, 1, 1) == 0
    assert added_shares(10, 10, 10, 2, 2) == 2
    assert removed_amounts(10, 20, 10, 2) == (2, 4)
    assert removed_amounts(10, 20, 10, 0) == (0, 0)
    assert removed_amounts(10, 20, 0, 1) == (0, 0)

    assert swap_output(0, 1, 1, 30) == 0
    assert swap_output(1, 0, 1, 30) == 0
    assert swap_output(1, 1, 0, 30) == 0
    with pytest.raises(StateError, match="outside"):
        swap_output(1, 1, 1, 10_000)
    assert proportional_amount(0, 1, 1) == 0
    assert proportional_amount(1, 0, 1) == 0
    assert proportional_amount(3, 10, 4) == 2
