"""The opponent cooldown as it crosses an epoch boundary (audit 12-3-26, H-01).

``State.open_epoch`` fills each roster member's ``recent_opponents`` from the
counters as of the boundary block, before that block's own proofs apply. A game
settled *at* the boundary is therefore invisible to the next epoch's hint, and a
pairing derived from the hint can be a rematch of the game just settled. That is
legal: the hint is the only window the protocol measures, and the round has no
swap that could avoid the pair. This test pins that the proof settles. The chain
used to refuse it against the live counters -- a window no relay can read and no
roster carries -- so the reward was lost with nothing to see.
"""

from __future__ import annotations

from pathlib import Path

from sccp.chain.chain import Chain
from sccp.chain.genesis import faucet_keypair
from sccp.chain.mempool import Mempool
from sccp.chess.openings import books_from_document
from sccp.config import DEVNET, NetworkParams
from sccp.protocol.pairing import RosterEntry, pair
from sccp.protocol.verification import verify_win_proof
from sccp.wallet.service import WalletService
from support import load_test_genesis

GENESIS_DIR = Path(__file__).resolve().parents[2] / "genesis"

# Five scholar's-mate prefixes: the fixture's mate works from each of them, but
# every line is a different game, so two settles of the same roster do not
# collide on ``game_hash``.
LINES = [
    ["e4", "e5", "Bc4", "Bc5"],
    ["e4", "e5", "Bc4", "Nc6"],
    ["e4", "e5", "Bc4", "d6"],
    ["e4", "e5", "Bc4", "Be7"],
    ["e4", "e5", "Bc4", "h6"],
]


def _params(cooldown: int) -> NetworkParams:
    """Devnet with a real cooldown and one-ply games, so proofs stay cheap."""
    document = DEVNET.model_dump()
    document["min_plies"] = 1
    document["variants"] = [{**variant, "min_plies": 1} for variant in document["variants"]]
    document["opponent_cooldown"] = cooldown
    # A different rule set is a different chain: the shipped pin does not name it.
    document["genesis_hash"] = None
    return NetworkParams.model_validate(document)


def _chain(params: NetworkParams) -> Chain:
    """The devnet genesis rebuilt under ``params``, with a one-line-per-game book."""
    books = books_from_document(
        {
            "format": 1,
            "books": {
                params.book_version: {
                    "lines": [
                        {"name": f"Line {index}", "moves": moves}
                        for index, moves in enumerate(LINES)
                    ]
                }
            },
        }
    )
    block, state = load_test_genesis(GENESIS_DIR / "devnet.json", params)
    return Chain(
        params=params,
        genesis_block=block,
        genesis_state=state,
        book=books[params.book_version],
    )


def _bootstrap(mine_block, chain: Chain, accounts, secrets: dict[str, str]) -> None:
    """Fund, register and ready a two-seat roster, leaving the chain at height 3.

    Availability is committed two epochs ahead, so this is the shortest path to a
    matchable epoch 3 -- the earliest epoch a fresh network can pair in.
    """
    params = chain.params
    faucet = faucet_keypair("devnet")
    funding = 100 * 100_000_000
    later = {name: secret[:-2] + "ff" for name, secret in secrets.items()}

    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    wallet = WalletService(params, pool.projection)
    for name in secrets:
        pool.add_transaction(wallet.build_transfer(faucet, accounts[name].address, funding))
        pool.add_transaction(wallet.build_register(accounts[name].keypair, engine="mock-v1"))
        pool.add_transaction(
            wallet.build_availability(
                accounts[name].keypair,
                nonce_secret=secrets[name],
                max_games=params.rounds_per_epoch,
            )
        )
    mine_block(chain, accounts["carol"].keypair, mempool=pool)

    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    wallet = WalletService(params, pool.projection)
    for name in secrets:
        pool.add_transaction(wallet.build_reveal(accounts[name].keypair, secrets[name]))
        pool.add_transaction(
            wallet.build_availability(
                accounts[name].keypair,
                nonce_secret=later[name],
                max_games=params.rounds_per_epoch,
            )
        )
    mine_block(chain, accounts["carol"].keypair, mempool=pool)

    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    wallet = WalletService(params, pool.projection)
    for name in secrets:
        pool.add_transaction(wallet.build_reveal(accounts[name].keypair, later[name]))
    mine_block(chain, accounts["carol"].keypair, mempool=pool)


def test_a_rematch_the_record_cannot_avoid_settles(
    mine_block, chain_match, protocol_accounts, miner_keys
) -> None:
    """Settle epoch 3, then settle the epoch-4 rematch the hint cannot see.

    The epoch-4 roster is opened by the same block that carries the epoch-3
    proof, so its hint is empty while the counters already name the opponent.
    ``pair()`` therefore returns the rematch, ``verify_win_proof`` accepts the
    proof that carries it, and the block settles: the cooldown is a constraint on
    the pairing, and this round has no other pairing to offer.
    """
    params = _params(4)
    chain = _chain(params)
    _bootstrap(
        mine_block,
        chain,
        protocol_accounts,
        {"alice": "11" * 32, "bob": "22" * 32},
    )

    settled = chain_match(chain, epoch=3)
    mine_block(chain, miner_keys[settled.proof.winner], proofs=[settled.proof])
    seats = {settled.proof.winner, settled.proof.loser}

    record = chain.state.epochs[4]
    assert {member.recent_opponents for member in record.roster.values()} == {()}, (
        "the boundary hint cannot carry the game the same block settles"
    )
    assert all(chain.state.recent_opponents(address, 4) for address in record.roster), (
        "the counters the hint is derived from already know the game"
    )

    derived = pair(
        [
            RosterEntry(
                address=address,
                max_games=member.max_games,
                variant=member.variant,
                recent_opponents=member.recent_opponents,
            )
            for address, member in record.roster.items()
        ],
        bytes.fromhex(record.beacon.hash),
        network=params.network_id,
        epoch=4,
        round_number=0,
        rounds_per_epoch=params.rounds_per_epoch,
        opponent_cooldown=params.opponent_cooldown,
    )
    assert derived, "the epoch-4 roster pairs round 0"
    assert {derived[0].white, derived[0].black} == seats, "pair() returns the rematch"

    rematch = chain_match(chain, epoch=4)
    verified = verify_win_proof(rematch.proof, rematch.context)
    assert verified.proof.proof_id == rematch.proof.proof_id

    mine_block(chain, miner_keys[rematch.proof.winner], proofs=[rematch.proof])
    stats = chain.state.miner_stats[rematch.proof.winner]
    assert stats.last_opponent_epoch[rematch.proof.loser] == 4, "the rematch settled"
