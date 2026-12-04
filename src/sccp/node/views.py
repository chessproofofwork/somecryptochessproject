"""Read-model projections: ``State``/block -> ``*View`` (audit D-11, step 1).

Everything here is a pure function of consensus data. That is the point of the
module: it takes the projections out of ``NodeService`` -- the object whose lock
and lifetime every route shares -- so a test can build a ``BlockSummary`` or a
``GameSummary`` without standing up a chain, a mempool, a store and a clock. The
audit's extraction order is views, then the sync engine, then the registries.

The names keep their leading underscore because ``NodeService`` calls them and the
call sites are unchanged by the move; nothing here is part of the public API.
"""

from __future__ import annotations

from collections.abc import Mapping

from sccp.chain.chain import StoredBlock
from sccp.chain.state import ProofRecord, State, TokenRecord
from sccp.chain.tx import txid
from sccp.node.models import BlockSummary, GameSummary
from sccp.protocol.models import Block, Transaction, TxType, WinProof


def _rounded(value: float) -> float:
    """Two decimals: enough to compare two ratings, short enough to read."""
    return round(value, 2)


def _rounded_volatility(value: float) -> float:
    """Volatility lives near 0.06, so it needs more than two decimals."""
    return round(value, 5)


def _body_items(block: Block) -> list[str]:
    """``[coinbase_txid, txids..., proof_ids...]``, the order ``merkle_root`` commits to."""
    items: list[str] = []
    if block.coinbase is not None:
        items.append(txid(block.coinbase))
    items.extend(txid(transaction) for transaction in block.transactions)
    items.extend(proof.proof_id for proof in block.proofs)
    return items


def _body_index(block: Block, digest: str) -> int | None:
    """Where ``digest`` sits in ``block``'s body, or ``None`` if it is absent.

    The same order :func:`_body_items` produces, resolved by comparing ids one at
    a time and stopping at the match. A miss therefore costs one ``txid`` per
    item instead of a hashed body per block, which is what the proof route needs
    when it scans the chain backwards looking for one id.
    """
    index = 0
    coinbase = block.coinbase
    if coinbase is not None:
        if txid(coinbase) == digest:
            return 0
        index = 1
    for transaction in block.transactions:
        if txid(transaction) == digest:
            return index
        index += 1
    for proof in block.proofs:
        if proof.proof_id == digest:
            return index
        index += 1
    return None


def _block_summary(stored: StoredBlock) -> BlockSummary:
    """Project one stored block onto its list row."""
    header = stored.header
    variants: dict[str, int] = {}
    for proof in stored.block.proofs:
        variants[proof.variant] = variants.get(proof.variant, 0) + 1
    return BlockSummary(
        hash=stored.block_hash,
        parent_hash=stored.parent_hash,
        height=stored.height,
        timestamp=header.timestamp,
        epoch=header.epoch,
        miner=header.miner,
        transactions=len(stored.block.transactions),
        proofs=len(stored.block.proofs),
        variants=dict(sorted(variants.items())),
        wins_required=header.wins_required,
        seal_bits=header.seal_bits,
    )


def _before_game_cursor(
    height: int,
    game_hash: str,
    before_height: int,
    before_game_hash: str | None,
) -> bool:
    """Whether a settled game sorts strictly after the page cursor.

    Games are ordered by ``(-height, game_hash)``. A block can hold several
    proofs, so a height-only cursor is ambiguous: it would drop the rest of a
    block's games on the next page. With the hash as a tie-break the boundary
    is exact; without it the old height-only behaviour is unchanged.
    """
    if height != before_height:
        return height < before_height
    if before_game_hash is None:
        return False
    return game_hash > before_game_hash


def _proof_in(stored: StoredBlock | None, game_hash: str) -> WinProof | None:
    """The full proof for ``game_hash`` if the node still holds its block."""
    if stored is None:
        return None
    for proof in stored.block.proofs:
        if proof.game_hash == game_hash:
            return proof
    return None


def _pending_summary(proof: WinProof) -> GameSummary:
    """Project a mempool proof onto its list row."""
    return GameSummary(
        game_hash=proof.game_hash,
        proof_id=proof.proof_id,
        match_id=proof.match_id,
        epoch=proof.epoch,
        round=proof.round,
        winner=proof.winner,
        loser=proof.loser,
        winner_seat=proof.winner_seat,
        result=proof.result,
        termination=proof.termination,
        plies=proof.plies,
        variant=proof.variant,
        in_mempool=True,
        low_ply=proof.low_ply,
    )


def _settled_summary(record: ProofRecord, proof: WinProof | None) -> GameSummary:
    """Project a settled proof onto its list row.

    The ledger keeps only ``(proof_id, height, winner)`` per game, so the result
    fields come from the block body. A node that snapshotted away the body still
    lists the game, it just cannot describe the game.
    """
    if proof is None:
        return GameSummary(
            game_hash=record.game_hash,
            proof_id=record.proof_id,
            winner=record.winner,
            variant=record.variant,
            height=record.height,
        )
    return GameSummary(
        game_hash=proof.game_hash,
        proof_id=record.proof_id,
        match_id=proof.match_id,
        epoch=proof.epoch,
        round=proof.round,
        winner=proof.winner,
        loser=proof.loser,
        winner_seat=proof.winner_seat,
        result=proof.result,
        termination=proof.termination,
        plies=proof.plies,
        variant=proof.variant,
        height=record.height,
        low_ply=proof.low_ply,
    )


def _trade_asset(payload: Mapping[str, object], key: str) -> str:
    """Read one DEX pool side, where an omitted key means native ZQWX."""
    value = payload.get(key)
    return value if isinstance(value, str) else ""


def _token_transaction_matches(tx: Transaction, token: TokenRecord, state: State) -> bool:
    """Whether ``tx`` creates, moves, trades or locks the token's asset.

    Registration is matched by ticket (or legacy variant name), never by display
    name or ticker: those are shared metadata. Liquidity and swap rows carry only
    a pool id, so the pool's immutable pair decides which tokens they touched.
    """
    asset = token.token_id
    payload = tx.payload
    if tx.type == TxType.REGISTER_TOKEN:
        if token.ticket is not None:
            return payload.get("ticket") == token.ticket
        return payload.get("variant") == token.name
    if tx.type in (TxType.TRANSFER, TxType.HTLC_LOCK):
        return payload.get("asset") == asset
    if tx.type == TxType.CREATE_POOL:
        return asset in (_trade_asset(payload, "asset_a"), _trade_asset(payload, "asset_b"))
    if tx.type in (TxType.ADD_LIQUIDITY, TxType.REMOVE_LIQUIDITY, TxType.SWAP):
        pool_id = payload.get("pool_id")
        pool = state.pools.get(pool_id) if isinstance(pool_id, str) else None
        return pool is not None and asset in (pool.asset_a, pool.asset_b)
    if tx.type in (TxType.HTLC_CLAIM, TxType.HTLC_REFUND):
        htlc_id = payload.get("htlc_id")
        record = state.htlcs.get(htlc_id) if isinstance(htlc_id, str) else None
        return record is not None and record.asset == asset
    return False
