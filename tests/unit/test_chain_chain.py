"""Block tree, fork choice and reorganisation (PROTOCOL.md sections 12-13)."""

from __future__ import annotations

from typing import Any

import pytest
from tests.support import GENESIS_DIR, load_test_genesis

from sccp.chain.block import block_hash, connect_block
from sccp.chain.chain import Chain, Reorg, new_chain_from_document
from sccp.chain.genesis import genesis_document
from sccp.chain.mempool import Mempool
from sccp.chess.openings import OpeningBook
from sccp.config import DEVNET, NetworkParams, derive_variant_asset_id
from sccp.errors import ChainError
from sccp.miner.block_builder import BlockBuilder
from sccp.wallet.service import WalletService


def _mine(chain: Chain, keypair: Any, *, offset: int = 0) -> Any:
    """Mine one block on ``chain`` with a deterministic timestamp."""
    stamp = chain.state.timestamps[-1] + 1 + offset
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    block = BlockBuilder(params=chain.params, chain=chain, mempool=pool, keypair=keypair).build(
        timestamp=stamp
    )
    assert block is not None
    return block


def _replay(chain: Chain, blocks: list[Any]) -> Chain:
    """A second chain object holding the same prefix, to mine a side branch."""
    fork = Chain(
        params=chain.params,
        genesis_block=chain.genesis_block,
        genesis_state=chain.genesis_state,
        book=chain.book,
    )
    for block in blocks:
        fork.add_block(block)
    return fork


def test_a_new_chain_holds_only_its_genesis(devnet_chain: Chain) -> None:
    chain = devnet_chain
    assert chain.height == 0
    assert chain.tip_hash == chain.genesis_hash
    # The fixture's one-ply rule set is its own chain, so its genesis hash is
    # computed rather than pinned (audit D-14). Length is the property that
    # matters here: it is a header digest, and the chain is at its height 0.
    assert len(chain.genesis_hash) == 64
    assert chain.tip.block_hash == chain.tip_hash
    assert chain.has(chain.tip_hash) is True
    assert chain.get("00" * 32) is None
    assert [stored.height for stored in chain.main_chain()] == [0]
    assert chain.block_at_height(0) is chain.tip
    assert chain.block_at_height(1) is None
    assert chain.block_at_height(-1) is None
    assert chain.is_main_chain(chain.tip_hash) is True


def test_chain_rejects_a_bogus_genesis(devnet_chain: Chain) -> None:
    bad_state = devnet_chain.state.copy()
    bad_state.height = 1
    with pytest.raises(ChainError, match="height 0"):
        Chain(
            params=devnet_chain.params,
            genesis_block=devnet_chain.genesis_block,
            genesis_state=bad_state,
        )


def test_adding_the_same_block_twice_is_a_no_op(
    devnet_chain: Chain, protocol_accounts: Any
) -> None:
    chain = devnet_chain
    block = _mine(chain, protocol_accounts["carol"].keypair)
    assert isinstance(chain.add_block(block), Reorg)
    assert chain.height == 1
    assert chain.add_block(block) is None
    assert chain.height == 1
    assert len(chain.blocks) == 2


def test_an_orphan_waits_for_its_parent(devnet_chain: Chain, protocol_accounts: Any) -> None:
    chain = devnet_chain
    miner = protocol_accounts["carol"].keypair
    first = _mine(chain, miner)
    side = _replay(chain, [first])
    second = _mine(side, miner)
    assert chain.add_block(second) is None
    assert chain.height == 0
    assert chain.pending_orphans() == 1
    chain.add_block(first)
    assert chain.height == 2
    assert chain.pending_orphans() == 0
    assert chain.tip.block_hash == block_hash(second.header)


def test_fork_choice_breaks_ties_on_the_lower_hash(
    devnet_chain: Chain, protocol_accounts: Any
) -> None:
    chain = devnet_chain
    miner = protocol_accounts["carol"].keypair
    left = _mine(chain, miner)
    chain.add_block(left)
    right = _mine(_replay(chain, []), miner, offset=10)
    assert right.header.timestamp != left.header.timestamp
    chain.add_block(right)
    winner = min((left, right), key=lambda block: block_hash(block.header))
    assert chain.tip_hash == block_hash(winner.header)


def test_a_proofless_branch_cannot_outrun_a_proof_branch(
    live_chain: Any, chain_match: Any, miner_keys: dict[str, Any], protocol_accounts: Any
) -> None:
    """Equal-height branches: the one carrying the proof must be heavier.

    Crediting the declared ``block_work`` to a proofless block made both
    branches equal, so a fork fell to the hash tie-break and any miner could
    rewrite history for a seal and a self-paid transfer.
    """
    from sccp.wallet.service import WalletService

    chain = live_chain.chain
    match = chain_match(chain, epoch=3)
    miner = miner_keys[match.proof.winner]
    prefix = [stored.block for stored in chain.main_chain() if stored.height > 0]
    stamp = chain.state.timestamps[-1] + 1

    heartbeat_branch = _replay(chain, prefix)
    tx = WalletService(chain.params, heartbeat_branch.state).build_transfer(
        live_chain.faucet, protocol_accounts["alice"].address, 1
    )
    heartbeat_pool = Mempool(
        params=chain.params, tip_state=heartbeat_branch.state, book=heartbeat_branch.book
    )
    heartbeat_pool.add_transaction(tx)
    heartbeat = BlockBuilder(
        params=chain.params, chain=heartbeat_branch, mempool=heartbeat_pool, keypair=miner
    ).build(timestamp=stamp)
    assert heartbeat is not None and heartbeat.proofs == ()
    heartbeat_branch.add_block(heartbeat)

    proof_branch = _replay(chain, prefix)
    proof_pool = Mempool(params=chain.params, tip_state=proof_branch.state, book=proof_branch.book)
    proof_pool.add_proof(match.proof)
    proof = BlockBuilder(
        params=chain.params, chain=proof_branch, mempool=proof_pool, keypair=miner
    ).build(timestamp=stamp)
    assert proof is not None and len(proof.proofs) == 1
    proof_branch.add_block(proof)

    assert proof.header.height == heartbeat.header.height
    assert proof_branch.tip.chain_work > heartbeat_branch.tip.chain_work

    chain.add_block(heartbeat)
    chain.add_block(proof)
    assert chain.tip_hash == block_hash(proof.header)


def test_a_heavier_branch_reorganises_the_tip(devnet_chain: Chain, protocol_accounts: Any) -> None:
    from sccp.chain.genesis import faucet_keypair
    from sccp.wallet.service import WalletService

    chain = devnet_chain
    miner = protocol_accounts["carol"].keypair
    faucet = faucet_keypair("devnet")
    tx = WalletService(chain.params, chain.state).build_transfer(
        faucet, protocol_accounts["alice"].address, 100 * 100_000_000
    )
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    pool.add_transaction(tx)
    stamp = chain.state.timestamps[-1] + 1
    left = BlockBuilder(params=chain.params, chain=chain, mempool=pool, keypair=miner).build(
        timestamp=stamp
    )
    assert left is not None
    chain.add_block(left)

    side = _replay(chain, [])
    adopted: list[Any] = []
    # The first side block is at the same height as ``left``. Equal-work ties break
    # on the *lower* block hash, so choose a timestamp whose hash is higher than the
    # main block's and therefore loses the tie -- then adopting it is a no-op, as
    # the test's premise requires. (The bond-free rule set changed every hash in
    # this branch, so the outcome is now picked rather than assumed.)
    left_hash = int(block_hash(left.header), 16)
    offset = 1
    while True:
        first = _mine(side, miner, offset=offset)
        if int(block_hash(first.header), 16) > left_hash:
            break
        offset += 1
    side.add_block(first)
    adopted.append(first)
    second = _mine(side, miner, offset=offset + 1)
    side.add_block(second)
    adopted.append(second)
    assert chain.add_block(adopted[0]) is None
    reorg = chain.add_block(adopted[1])
    assert isinstance(reorg, Reorg)
    assert reorg.old_tip == block_hash(left.header)
    assert reorg.new_tip == chain.tip_hash == block_hash(adopted[1].header)
    assert [block_hash(block.header) for block in reorg.orphaned] == [block_hash(left.header)]
    assert [block_hash(block.header) for block in reorg.adopted] == [
        block_hash(block.header) for block in adopted
    ]
    assert reorg.orphaned_transactions == (tx,)
    assert reorg.orphaned_proofs == ()
    assert chain.height == 2
    assert chain.is_main_chain(block_hash(left.header)) is False
    assert [stored.height for stored in chain.main_chain()] == [0, 1, 2]


def test_block_lookups_are_served_from_the_height_index(
    devnet_chain: Chain, protocol_accounts: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``block_at_height`` and ``is_main_chain`` never walk the branch (D-07).

    The API calls both per request and per item, and each call used to
    materialise the whole adopted branch. The index is rebuilt when the tip
    moves, so the walk survives -- it just stops happening per reader.
    """
    chain = devnet_chain
    miner = protocol_accounts["carol"].keypair
    for offset in (0, 1):
        chain.add_block(_mine(chain, miner, offset=offset))
    assert chain.height == 2

    walked: list[str] = []
    original = Chain.ancestors

    def counting(self: Chain, block_hash_hex: str) -> list[Any]:
        walked.append(block_hash_hex)
        return original(self, block_hash_hex)

    monkeypatch.setattr(Chain, "ancestors", counting)
    found = [chain.block_at_height(height) for height in range(3)]
    assert [None if block is None else block.height for block in found] == [0, 1, 2]
    assert chain.block_at_height(3) is None
    assert chain.block_at_height(-1) is None
    assert [chain.is_main_chain(stored.block_hash) for stored in chain.main_chain()] == [
        True,
        True,
        True,
    ]
    assert chain.is_main_chain("aa" * 32) is False
    assert walked == []


def test_only_the_state_window_and_genesis_keep_a_state(
    devnet_chain: Chain, protocol_accounts: Any
) -> None:
    """Retention is a window, not a property of the chain (audit D-01).

    The genesis state is the base every reconnection replays from, and the tip
    is what the mempool and the next block are written against; everything
    between them is dropped at the next adoption. ``boundary_states`` is off here
    so the window is the only thing retaining anything -- on devnet every block is
    the start of an epoch, so the boundary set would keep all of them.
    """
    chain = devnet_chain
    chain.state_window = 1
    chain.boundary_states = 0
    miner = protocol_accounts["carol"].keypair
    first = _mine(chain, miner, offset=0)
    chain.add_block(first)
    second = _mine(chain, miner, offset=1)
    chain.add_block(second)

    retained = {digest for digest, stored in chain.blocks.items() if stored.state is not None}
    assert retained == {chain.genesis_hash, chain.tip_hash}
    dropped = chain.get(block_hash(first.header))
    assert dropped is not None
    assert dropped.state is None
    assert chain.tip.state is not None
    assert chain.retained_states() == 2


def test_a_pruned_state_is_reconnected_from_its_nearest_ancestor(
    devnet_chain: Chain, protocol_accounts: Any
) -> None:
    """Asking for an old state replays it, and the replay is itself a check.

    Every block header commits to the root of the state it produces, so a
    reconnected state that disagrees with consensus cannot be served: the
    replay raises before the caller sees it.
    """
    chain = devnet_chain
    chain.state_window = 1
    chain.boundary_states = 0
    miner = protocol_accounts["carol"].keypair
    first = _mine(chain, miner, offset=0)
    chain.add_block(first)
    chain.add_block(_mine(chain, miner, offset=1))

    stored = chain.get(block_hash(first.header))
    assert stored is not None and stored.state is None
    reconnected = chain.state_of(stored)
    assert reconnected.height == 1
    assert reconnected.state_root() == stored.block.header.state_root
    # The answer is kept: a request path that asks twice does not replay twice.
    assert chain.state_of(stored) is reconnected


def test_a_side_branch_is_reconnected_when_its_parent_state_was_evicted(
    devnet_chain: Chain, protocol_accounts: Any
) -> None:
    """The behaviour retention exists for: a branch nobody adopted is replayed.

    Three blocks are mined on a side branch and connected to a chain that never
    makes them its tip. With a window of one, a block's state is evicted as soon
    as the next connection runs, so connecting the branch replays from the
    nearest retained ancestor -- and the state it lands on is the root that the
    side chain computed when the block was first connected.
    """
    chain = devnet_chain
    chain.state_window = 1
    chain.boundary_states = 0
    miner = protocol_accounts["carol"].keypair
    for offset in range(3):
        chain.add_block(_mine(chain, miner, offset=offset))
    assert chain.height == 3

    # A different miner and its own genesis state object, mined one block at a
    # time so each block is a child of the one before it, not a sibling.
    side = Chain(
        params=chain.params,
        genesis_block=chain.genesis_block,
        genesis_state=chain.genesis_state.copy(),
        book=chain.book,
    )
    other = protocol_accounts["alice"].keypair
    branch = []
    for offset in range(3):
        block = _mine(side, other, offset=offset)
        side.add_block(block)
        branch.append(block)
    for block in branch:
        chain.add_block(block)

    for block in branch:
        stored = chain.get(block_hash(block.header))
        side_stored = side.get(block_hash(block.header))
        assert stored is not None and side_stored is not None
        assert chain.state_of(stored).state_root() == block.header.state_root
        assert chain.state_of(stored).state_root() == side.state_of(side_stored).state_root()
    retained = {digest for digest, stored in chain.blocks.items() if stored.state is not None}
    # Bounded by the window, its genesis base and the pinned read cache -- not by
    # how many blocks the chain holds (nine here). The boundary set is off, so the
    # nine devnet blocks -- every one of them a boundary -- do not count.
    assert len(retained) <= 2 * chain.state_window + 1
    assert chain.retained_states() <= 2 * chain.state_window + 1


def test_an_epoch_boundary_state_stays_resident_for_the_finality_walk(
    devnet_chain: Chain, protocol_accounts: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The finality walk reads a boundary below the tip window, so keep the boundary.

    ``state_of`` keeps four states and the walk asks for the state at an epoch
    boundary -- older than four blocks on any chain with a real epoch, which is
    the read that replayed from genesis and held the testnet's ``/v1/finality``
    past 90 seconds. A boundary state is one the node already computed when it
    connected the block, so keeping it turns that replay into a dict lookup.
    """
    chain = devnet_chain
    chain.state_window = 1
    chain.boundary_states = 3
    miner = protocol_accounts["carol"].keypair
    for offset in range(3):
        chain.add_block(_mine(chain, miner, offset=offset))

    boundary = chain.block_at_height(1)
    assert boundary is not None and boundary.state is not None
    assert chain.state_window == 1, "the boundary is never inside the tip window"

    replayed: list[int] = []
    original = connect_block

    def counting(block: Any, **kwargs: Any) -> Any:
        replayed.append(block.header.height)
        return original(block, **kwargs)

    monkeypatch.setattr("sccp.chain.chain.connect_block", counting)
    digest = boundary.block_hash
    assert chain.state_of(digest).state_root() == boundary.block.header.state_root
    assert replayed == [], "the boundary was replayed instead of retained"

    # The old behaviour is still reachable, which is what makes this a fix and not
    # a restatement of the tip window: with the boundary set off, the same read
    # has to reconnect the block.
    chain.boundary_states = 0
    chain._prune_states()
    chain._pinned.clear()
    assert chain.state_of(digest).state_root() == boundary.block.header.state_root
    assert replayed == [1], "the boundary was not replayed once the set was off"


def test_the_retained_boundary_is_the_last_block_of_its_epoch(
    protocol_params: NetworkParams, protocol_book: OpeningBook, protocol_accounts: Any
) -> None:
    """The walk reads an epoch's *last* block, so retention must keep that one.

    :func:`sccp.chain.finality.checkpoint_height_for_tip` names height 9 of a
    five-block epoch, not the epoch's first block at 10. Retention used to count
    down from ``height - height % epoch``, the first block of the *current* epoch,
    so the boundary the walk asked for was never in the set: on the 2026-12-11
    testnet, at height 928, the walk asked for 924 while 925 was resident and
    replayed the four blocks between them -- on every poll, in a walk that
    competes with the miner for the same interpreter. With the boundary set
    aligned, state 9 stays resident once the tip is 11 and state 10, the next
    epoch's first block, does not.
    """
    params = NetworkParams.model_validate({**protocol_params.model_dump(), "epoch_length": 5})
    genesis_block, genesis_state = load_test_genesis(GENESIS_DIR / "devnet.json", params)
    chain = Chain(
        params=params,
        genesis_block=genesis_block,
        genesis_state=genesis_state,
        book=protocol_book,
    )
    chain.state_window = 1
    chain.boundary_states = 2
    miner = protocol_accounts["carol"].keypair
    for offset in range(11):
        chain.add_block(_mine(chain, miner, offset=offset))

    boundary = chain.block_at_height(9)
    assert boundary is not None and boundary.state is not None
    earlier = chain.block_at_height(4)
    assert earlier is not None and earlier.state is not None

    # The first block of the next epoch is not a boundary, and keeping it is how
    # the state the walk actually reads (9) got evicted.
    first_of_next = chain.block_at_height(10)
    assert first_of_next is not None and first_of_next.state is None


def test_add_blocks_reports_every_reorg(devnet_chain: Chain, protocol_accounts: Any) -> None:
    chain = devnet_chain
    miner = protocol_accounts["carol"].keypair
    side = _replay(chain, [])
    blocks = []
    for offset in (1, 2):
        block = _mine(side, miner, offset=offset)
        side.add_block(block)
        blocks.append(block)
    reorgs = chain.add_blocks(blocks)
    assert reorgs
    assert reorgs[-1].new_tip == chain.tip_hash == block_hash(blocks[-1].header)
    assert chain.height == 2


def test_a_registered_token_survives_a_block_and_a_snapshot(
    live_chain: Any, mine_block: Any
) -> None:
    """``register_token`` is ordinary consensus state, not a node-only view."""
    chain = live_chain.chain
    alice = live_chain.accounts["alice"]
    before = chain.state.account(alice.address).balance
    asset = derive_variant_asset_id("dragonchess", "DRG", 6, "standard")
    initial_supply = 250_000_000
    tx = WalletService(chain.params, chain.state).build_register_token(
        alice.keypair,
        name="dragonchess",
        ruleset="standard",
        symbol="DRG",
        display_name="Dragon Chess",
        subsidy=25_000_000,
        initial_supply=initial_supply,
        decimals=6,
        halving_interval=100,
        max_supply=1_000,
        min_plies=1,
    )

    block = mine_block(chain, live_chain.accounts["carol"].keypair, txs=[tx])
    state = chain.state
    assert block.header.height == 4
    assert state.tokens["dragonchess"].owner == alice.address
    assert state.tokens["dragonchess"].variant.asset == asset
    assert state.variant("dragonchess").decimals == 6
    assert state.variant_for_asset(asset).name == "dragonchess"
    assert state.asset_balance(alice.address, asset) == initial_supply
    assert state.minted_assets[asset] == initial_supply
    assert state.account(alice.address).balance == before - tx.fee

    restored = state.copy()
    assert restored.tokens == state.tokens
    assert restored.minted_assets == state.minted_assets
    assert restored.state_root() == state.state_root()


def test_new_chain_from_document_and_file() -> None:
    from pathlib import Path

    params = DEVNET.model_copy(update={"genesis_hash": None})
    document = genesis_document(params, timestamp=1_700_000_000)
    chain = new_chain_from_document(params, document)
    assert chain.height == 0
    assert chain.params is params
    assert chain.tip_hash == document["hash"]

    path = Path(__file__).resolve().parents[2] / "genesis" / "devnet.json"
    loaded = Chain.from_genesis_file("devnet", str(path), params=DEVNET.model_copy(update={}))
    assert loaded.params.genesis_hash == DEVNET.genesis_hash
    assert loaded.tip_hash == DEVNET.genesis_hash
