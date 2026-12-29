"""The mempool: admission, ordering, maintenance and proof pooling."""

from __future__ import annotations

from collections import Counter
from typing import Any, cast

import chess
import pytest

from sccp.chain.genesis import faucet_keypair
from sccp.chain.mempool import Mempool, proof_size, selection_rank
from sccp.chain.state import State, TokenRecord, epoch_end_height
from sccp.chain.tx import apply_transaction, tx_size, txid
from sccp.chess.pgn import validate_pgn
from sccp.config import C960, C960_ASSET_ID, C960_VARIANT, TESTNET
from sccp.crypto.address import encode_address
from sccp.crypto.pq import HybridKeypair, hybrid_keypair_from_seed
from sccp.errors import MempoolError, PgnValidationError
from sccp.protocol.beacon import commitment
from sccp.protocol.models import Availability, Color, OpeningRef, Transaction, TxType, WinProof
from sccp.protocol.transcript import (
    build_win_proof,
    create_result,
    expected_from_certificate,
    opening_hash,
    render_transcript_pgn,
    sign_certificate,
    sign_result,
)
from sccp.serialization import Domain, domain_hex
from sccp.wallet.service import WalletService

COINS = 100_000_000

DRAW_MOVES = (
    "e3",
    "a5",
    "Qh5",
    "Ra6",
    "Qxa5",
    "h5",
    "Qxc7",
    "Rah6",
    "h4",
    "f6",
    "Qxd7+",
    "Kf7",
    "Qxb7",
    "Qd3",
    "Qxb8",
    "Qh7",
    "Qxc8",
    "Kg6",
    "Qe6",
)


def _pool(chain: Any) -> Mempool:
    return Mempool(params=chain.params, tip_state=chain.state, book=chain.book)


def _drawn_proof(match: Any, accounts: Any) -> WinProof:
    """A fully signed drawn game, wrapped as the ``WinProof`` a bad miner sends."""
    opening = OpeningRef(
        book_version="test",
        line_id=0,
        hash=opening_hash("test", 0, (), start_fen=chess.STARTING_FEN),
        moves=(),
        start_fen=chess.STARTING_FEN,
    )
    by_address = {account.address: account for account in accounts.values()}
    certificate = match.certificate.model_copy(update={"opening": opening, "start_signatures": {}})
    for seat in ("white", "black"):
        address = getattr(certificate, seat)
        certificate = sign_certificate(certificate, seat, by_address[address].keypair)

    board = chess.Board()
    for san in DRAW_MOVES:
        board.push(board.parse_san(san))
    pgn = render_transcript_pgn(certificate, board, result="1/2-1/2", termination="draw")
    parsed = validate_pgn(
        pgn,
        params=match.params,
        expected=expected_from_certificate(certificate),
    )
    result = create_result(certificate, parsed)
    for seat in ("white", "black"):
        address = getattr(certificate, seat)
        result = sign_result(result, certificate, cast("Color", seat), by_address[address].keypair)

    winner = certificate.white
    loser = certificate.black
    return WinProof(
        network=certificate.network,
        proof_id=domain_hex(
            Domain.PROOF,
            {
                "game_hash": parsed.game_hash,
                "match_id": certificate.match_id,
                "winner": winner,
            },
        ),
        game_hash=parsed.game_hash,
        match_id=certificate.match_id,
        epoch=certificate.epoch,
        round=certificate.round,
        winner=winner,
        loser=loser,
        winner_seat="white",
        result="1/2-1/2",
        termination="draw",
        plies=parsed.plies,
        move_commitment=result.move_commitment,
        low_ply=parsed.low_ply,
        variant=certificate.variant,
        opening=opening,
        pgn=pgn,
        certificate=certificate,
        result_signatures=result.result_signatures,
    )


SECOND_WIN_MOVES = ("Qh5", "Nc6", "Qxf7#")


def _second_win(match: Any, accounts: Any) -> WinProof:
    """A win for the same seat over the same opponent, from a *different* game.

    The fixture plays the same finish every time, so a second proof naming the
    same loser cannot be another copy of that match: it is the same certificate
    and the same book opening with a different mate after it (2.Bc4 Bc5 3.Qh5
    Nc6?? 4.Qxf7#). Only the moves after the opening are free -- the opening is
    the line the beacon selected -- and that is enough for a distinct game.
    """
    by_address = {account.address: account for account in accounts.values()}
    certificate = match.certificate
    board = chess.Board()
    for san in certificate.opening.moves:
        board.push(board.parse_san(san))
    for san in SECOND_WIN_MOVES:
        board.push(board.parse_san(san))
    pgn = render_transcript_pgn(certificate, board, result="1-0", termination="checkmate")
    parsed = validate_pgn(
        pgn,
        params=match.params,
        expected=expected_from_certificate(certificate),
        require_win=True,
    )
    result = create_result(certificate, parsed)
    for seat in ("white", "black"):
        address = getattr(certificate, seat)
        result = sign_result(result, certificate, seat, by_address[address].keypair)
    return build_win_proof(certificate, pgn, result.result_signatures, params=match.params)


def _transfer(chain: Any, to: str, amount: int = 10 * COINS, fee: int | None = None) -> Any:
    faucet = faucet_keypair("devnet")
    return WalletService(chain.params, chain.state).build_transfer(faucet, to, amount, fee=fee)


def test_admission_updates_the_projection(devnet_chain: Any, protocol_accounts: Any) -> None:
    chain = devnet_chain
    alice = protocol_accounts["alice"].address
    pool = _pool(chain)
    assert pool.next_height == 1
    tx = _transfer(chain, alice)
    assert pool.add_transaction(tx) == txid(tx)
    assert len(pool) == 1
    assert pool.has_transaction(txid(tx)) is True
    assert pool.projection.account(alice).balance == 10 * COINS
    assert chain.state.account(alice).balance == 0


def test_the_pool_rejects_a_duplicate_txid(devnet_chain: Any, protocol_accounts: Any) -> None:
    chain = devnet_chain
    tx = _transfer(chain, protocol_accounts["alice"].address)
    pool = _pool(chain)
    pool.add_transaction(tx)
    with pytest.raises(MempoolError, match="already in the mempool"):
        pool.add_transaction(tx)


def test_the_pool_rejects_a_second_transaction_for_one_nonce(
    devnet_chain: Any, protocol_accounts: Any
) -> None:
    chain = devnet_chain
    pool = _pool(chain)
    pool.add_transaction(_transfer(chain, protocol_accounts["alice"].address))
    clash = _transfer(chain, protocol_accounts["bob"].address)
    with pytest.raises(MempoolError, match="nonce 0"):
        pool.add_transaction(clash)


def test_a_chained_nonce_is_admitted_against_the_projection(
    devnet_chain: Any, protocol_accounts: Any
) -> None:
    chain = devnet_chain
    alice = protocol_accounts["alice"].address
    pool = _pool(chain)
    first = _transfer(chain, alice, 1 * COINS)
    pool.add_transaction(first)
    faucet = faucet_keypair("devnet")
    second = WalletService(chain.params, pool.projection).build_transfer(
        faucet, protocol_accounts["bob"].address, 1 * COINS
    )
    pool.add_transaction(second)
    assert len(pool) == 2
    faucet_address = encode_address(faucet.public_key_bytes, chain.params)
    assert pool.projection.account(faucet_address).nonce == 2


def test_the_pool_rejects_an_invalid_transaction(devnet_chain: Any, protocol_accounts: Any) -> None:
    from sccp.chain.tx import sign_transaction

    chain = devnet_chain
    faucet = faucet_keypair("devnet")
    tx = _transfer(chain, protocol_accounts["alice"].address)
    greedy = tx.model_copy(update={"payload": {**tx.payload, "amount": 10**15}})
    with pytest.raises(MempoolError, match="balance"):
        _pool(chain).add_transaction(
            sign_transaction(faucet, greedy.model_copy(update={"signature": None}))
        )


def test_selection_orders_senders_by_fee_and_keeps_nonce_order(
    live_chain: Any, protocol_accounts: Any
) -> None:
    chain = live_chain.chain
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    pool = _pool(chain)
    wallet = WalletService(chain.params, chain.state)
    pool.add_transaction(wallet.build_transfer(alice.keypair, bob.address, COINS, fee=1_000))
    pool.add_transaction(
        WalletService(chain.params, pool.projection).build_transfer(
            alice.keypair, bob.address, COINS, fee=5_000
        )
    )
    pool.add_transaction(
        WalletService(chain.params, pool.projection).build_transfer(
            bob.keypair, alice.address, COINS, fee=3_000
        )
    )
    chosen = pool.select_transactions(height=chain.height + 1)
    assert [(tx.sender, tx.nonce) for tx in chosen] == [
        (bob.address, 3),
        (alice.address, 3),
        (alice.address, 4),
    ]
    assert pool.select_transactions(height=chain.height + 1) == chosen
    assert pool.select_transactions(height=chain.height + 1, limit=2) == chosen[:2]
    assert pool.select_transactions(height=chain.height + 1, limit=1) == chosen[:1]


def test_equal_fee_senders_rotate_with_height(live_chain: Any, protocol_accounts: Any) -> None:
    chain = live_chain.chain
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    pool = _pool(chain)
    pool.add_transaction(
        WalletService(chain.params, chain.state).build_transfer(
            alice.keypair, bob.address, COINS, fee=1_000
        )
    )
    pool.add_transaction(
        WalletService(chain.params, pool.projection).build_transfer(
            bob.keypair, alice.address, COINS, fee=1_000
        )
    )
    # Both senders pay the same fee, so only the tie-break orders them. The
    # tie-break rotates with the height, so consecutive proofless blocks (which
    # carry one transaction each) must alternate rather than starve the higher
    # address forever -- the live-testnet witness-renewal deadlock.
    first_senders = {
        pool.select_transactions(height=chain.height + offset, limit=1)[0].sender
        for offset in range(1, 9)
    }
    assert first_senders == {alice.address, bob.address}
    # Rotation is still a pure function of the pool and the height.
    assert pool.select_transactions(height=chain.height + 5) == pool.select_transactions(
        height=chain.height + 5
    )


# --- selection rank: the roster comes before the fee market ------------------

SEATS = 6
"""Seats in one round: wider than the four-seat testnet, so an epoch has a surplus."""

SEAT_EPOCH = 3
"""TESTNET epoch 3 (heights 15-19): the first epoch every window is open."""

ROSTER_EPOCHS = 8
"""Epochs a running stack is replayed for: enough for the rotation to be seen."""


def _seat(index: int) -> tuple[HybridKeypair, str, str]:
    """One deterministic seat: keypair, address, and its availability secret."""
    keypair = hybrid_keypair_from_seed(bytes([10 + index]) * 32)
    return keypair, encode_address(keypair.public_key_bytes, TESTNET), f"{index:02x}" * 32


def _seat_pool() -> tuple[Mempool, State, list[tuple[HybridKeypair, str, str]]]:
    """The pool a six-seat testnet stack posts at the start of an epoch.

    Every seat is owed a reveal for epoch 4 -- its availability was committed two
    epochs earlier, as ``availability_lead`` requires -- and posts, each epoch,
    availability for epoch 5 plus that reveal. A transfer paying ten times the
    seats' fee stands in for the traffic drip that keeps the clock moving when
    nothing else is mineable.
    """
    state = State(params=TESTNET, height=(SEAT_EPOCH * TESTNET.epoch_length) - 1)
    seats = [_seat(index) for index in range(SEATS)]
    state.availability[SEAT_EPOCH + 1] = {}
    for keypair, address, secret in seats:
        account = state.ensure(address)
        account.public_key = keypair.public_key_hex
        account.balance = 100 * COINS
        state.availability[SEAT_EPOCH + 1][address] = Availability(
            network=TESTNET.network_id,
            miner=address,
            epoch=SEAT_EPOCH + 1,
            max_games=TESTNET.rounds_per_epoch,
            commitment=commitment(address, SEAT_EPOCH + 1, secret),
        )
    drip = hybrid_keypair_from_seed(b"\x77" * 32)
    state.ensure(encode_address(drip.public_key_bytes, TESTNET)).balance = 100 * COINS

    pool = Mempool(params=TESTNET, tip_state=state)
    for keypair, _address, secret in seats:
        pool.add_transaction(
            WalletService(TESTNET, pool.projection).build_availability(
                keypair, nonce_secret=secret, max_games=TESTNET.rounds_per_epoch
            )
        )
        pool.add_transaction(WalletService(TESTNET, pool.projection).build_reveal(keypair, secret))
    pool.add_transaction(
        WalletService(TESTNET, pool.projection).build_transfer(
            drip, seats[0][1], COINS, fee=TESTNET.min_fee * 10
        )
    )
    return pool, state, seats


@pytest.mark.parametrize(
    ("kind", "rank"),
    [
        (TxType.REVEAL, 0),
        (TxType.TIMEOUT_CLAIM, 0),
        (TxType.TIMEOUT_DISPUTE, 0),
        (TxType.AVAILABILITY, 1),
        (TxType.TRANSFER, 2),
        (TxType.SWAP, 2),
    ],
)
def test_selection_rank_puts_the_expendable_transaction_last(kind: TxType, rank: int) -> None:
    """The rank is a pure function of the type, so every node ranks identically."""
    keypair = hybrid_keypair_from_seed(bytes(32))
    tx = Transaction(
        network=TESTNET.network_id,
        type=kind,
        sender=encode_address(keypair.public_key_bytes, TESTNET),
        nonce=0,
        fee=TESTNET.min_fee,
    )
    assert selection_rank(tx) == rank


def test_a_proofless_block_spends_its_one_slot_on_a_seat_not_a_fee() -> None:
    """Rank before fee: the drip's 10x transfer never takes a seat's only slot."""
    pool, _, seats = _seat_pool()
    chosen = pool.select_transactions(height=SEAT_EPOCH * TESTNET.epoch_length, limit=1)
    assert len(chosen) == 1
    assert chosen[0].type is TxType.AVAILABILITY
    assert chosen[0].sender in {address for _, address, _ in seats}
    # The transfer that used to win the slot outright is still waiting.
    assert chosen[0].fee < TESTNET.min_fee * 10


def test_an_epoch_of_heartbeats_still_completes_a_matchable_pair() -> None:
    """Five one-transaction blocks finish two seats, so a game can open.

    This is the live-testnet deadlock: an empty roster matches no game, no game
    yields no proof, and a run of proofless blocks never regains the capacity
    that would let an availability and a reveal share a block. Under the old
    ``(-fee, rotation)`` order the transfer opened the epoch and the four
    remaining slots paid for four different seats' availabilities -- five
    transactions, no completed seat, an empty roster.
    """
    pool, state, seats = _seat_pool()
    start = SEAT_EPOCH * TESTNET.epoch_length
    work = state.copy()
    for height in range(start, start + TESTNET.epoch_length):
        chosen = pool.select_transactions(height=height, limit=1)
        assert len(chosen) == 1, f"height {height} had nothing to build"
        apply_transaction(work, chosen[0], height=height)
        work.height = height
        pool.reset(work)

    revealed = set(work.reveals.get(SEAT_EPOCH + 1, {}))
    committed = set(work.availability.get(SEAT_EPOCH + 2, {}))
    # Two seats hold both halves of the pair epoch 4's roster is built from.
    assert len(revealed) == 2
    assert revealed <= committed
    assert {address for _, address, _ in seats} >= revealed
    # Only the seat whose availability took the epoch's last slot is left
    # half-finished; no seat is split across the epoch's blocks.
    assert len(committed - revealed) == 1


def _replay_running_stack(variants: dict[str, str] | None = None) -> dict[int, set[str]]:
    """Replay ``ROSTER_EPOCHS`` epochs of the live stack and return its rosters.

    Seats sign the reveal the chain lets them sign -- for the epoch whose
    availability is already on chain -- and commit availability for the epoch two
    out, in that order: :meth:`EpochPipeline.step` signs the reveal first, so a
    seat's reveal takes the lower nonce and is the head of its queue. The epoch's
    five single-transaction slots then decide which seats finish. Returns, per
    epoch played, the seats holding both halves of a pair (``revealed &
    committed``).
    """
    state = State(params=TESTNET, height=(SEAT_EPOCH * TESTNET.epoch_length) - 1)
    seats = [_seat(index) for index in range(SEATS)]
    for keypair, address, _secret in seats:
        account = state.ensure(address)
        account.public_key = keypair.public_key_hex
        account.balance = 100 * COINS
        if variants is not None:
            account.variant = variants[address]
    pool = Mempool(params=TESTNET, tip_state=state)
    work = state.copy()
    rosters: dict[int, set[str]] = {}
    for epoch in range(SEAT_EPOCH, SEAT_EPOCH + ROSTER_EPOCHS):
        for keypair, address, secret in seats:
            if address in work.availability.get(epoch + 1, {}):
                pool.add_transaction(
                    WalletService(TESTNET, pool.projection).build_reveal(keypair, secret)
                )
            pool.add_transaction(
                WalletService(TESTNET, pool.projection).build_availability(
                    keypair, nonce_secret=secret, max_games=TESTNET.rounds_per_epoch
                )
            )
        for offset in range(TESTNET.epoch_length):
            height = epoch * TESTNET.epoch_length + offset
            chosen = pool.select_transactions(height=height, limit=1)
            assert len(chosen) == 1, f"height {height} had nothing to build"
            apply_transaction(work, chosen[0], height=height)
            work.height = height
            pool.reset(work)
        revealed = set(work.reveals.get(epoch + 1, {}))
        committed = set(work.availability.get(epoch + 1, {}))
        rosters[epoch + 1] = revealed & committed
    return rosters


def test_every_epoch_of_a_running_stack_completes_a_pair() -> None:
    """A seat that re-commits every epoch must still reach its own reveal.

    An order that leaves the choice to the height-rotated turn completes two
    seats in some epochs and one in others (a seat's availability landing ahead
    of its reveal); a roster holding a single seat can be paired with nothing, no
    game opens, no proof is won, and the next epoch starts from the same empty
    roster. Every epoch after the seeding one must complete a whole pair.
    """
    rosters = _replay_running_stack()

    # The first epoch can only seed: nothing was committed for it beforehand.
    assert rosters[SEAT_EPOCH + 1] == set()
    short = {epoch: len(roster) for epoch, roster in rosters.items() if len(roster) < 2}
    assert short == {SEAT_EPOCH + 1: 0}, f"epochs that did not complete a pair: {short}"


def test_every_epoch_of_a_running_stack_completes_one_variant() -> None:
    """The pair an epoch completes has to be a pair the relay can match.

    Two seats of different variants are two half-games (PROTOCOL.md 8), so the
    replay with the live roster's variant split must leave a matchable pair every
    epoch -- two seats of one variant -- and the variant holding the epoch's turn
    must take it: a variant that never gets the focus never reaches the roster
    with a pair, and its reveals never win a proof again.
    """
    seats = [_seat(index) for index in range(SEATS)]
    variants = _variant_split(seats)
    rosters = _replay_running_stack(variants)
    paired: set[str] = set()

    for epoch, roster in rosters.items():
        if epoch == SEAT_EPOCH + 1:
            continue
        by_variant = Counter(variants[address] for address in roster)
        assert by_variant and max(by_variant.values()) >= 2, (
            f"epoch {epoch} left no matchable pair: {by_variant}"
        )
        paired.update(name for name, count in by_variant.items() if count >= 2)

    assert paired == {"standard", "token-0960"}, f"variants that never completed a pair: {paired}"


def _variant_split(seats: list[tuple[HybridKeypair, str, str]]) -> dict[str, str]:
    """The live roster's variant split, assigned in address order.

    Positions 0, 1 and 3 are standard seats, so a selection that ignores the
    pairing rule completes a standard seat and a Chess960 seat -- the roster the
    live chain held at epoch 553 while it opened no games.
    """
    order = sorted(address for _keypair, address, _secret in seats)
    return {
        address: "standard" if position in (0, 1, 3) else C960_VARIANT
        for position, address in enumerate(order)
    }


def _variant_seat_pool() -> tuple[Mempool, State, dict[str, tuple[HybridKeypair, str, str]]]:
    """The six-seat testnet stack split across the two variants the live one uses.

    Variants are assigned in address order so that, without the pairing rule, the
    epoch's two completed seats are a standard seat and a Chess960 seat -- the
    exact roster the live chain held at epoch 553 while it opened no games.
    """
    state = State(params=TESTNET, height=(SEAT_EPOCH * TESTNET.epoch_length) - 1)
    seats = [_seat(index) for index in range(SEATS)]
    by_address = {address: (keypair, address, secret) for keypair, address, secret in seats}
    variants = _variant_split(seats)
    state.availability[SEAT_EPOCH + 1] = {}
    for keypair, address, secret in seats:
        account = state.ensure(address)
        account.public_key = keypair.public_key_hex
        account.balance = 100 * COINS
        account.variant = variants[address]
        state.availability[SEAT_EPOCH + 1][address] = Availability(
            network=TESTNET.network_id,
            miner=address,
            epoch=SEAT_EPOCH + 1,
            max_games=TESTNET.rounds_per_epoch,
            commitment=commitment(address, SEAT_EPOCH + 1, secret),
        )
    pool = Mempool(params=TESTNET, tip_state=state)
    for keypair, _address, secret in seats:
        pool.add_transaction(
            WalletService(TESTNET, pool.projection).build_availability(
                keypair, nonce_secret=secret, max_games=TESTNET.rounds_per_epoch
            )
        )
        pool.add_transaction(WalletService(TESTNET, pool.projection).build_reveal(keypair, secret))
    return pool, state, by_address


def test_an_epoch_of_heartbeats_finishes_a_same_variant_pair() -> None:
    """Five one-transaction blocks must leave a roster the relay can pair.

    The epoch can complete only two seats. If those two registered for different
    variants the next roster has no legal match, no game opens, no proof is won,
    and the chain stays proofless -- the live testnet deadlock (epoch 81 to 553).
    The completed seats must therefore share a variant.
    """
    pool, state, seats = _variant_seat_pool()
    variants = {address: state.accounts[address].variant for address in seats}
    work = state.copy()
    start = SEAT_EPOCH * TESTNET.epoch_length
    for height in range(start, start + TESTNET.epoch_length):
        chosen = pool.select_transactions(height=height, limit=1)
        assert len(chosen) == 1, f"height {height} had nothing to build"
        apply_transaction(work, chosen[0], height=height)
        work.height = height
        pool.reset(work)

    revealed = set(work.reveals.get(SEAT_EPOCH + 1, {}))
    assert len(revealed) == 2, revealed
    assert len({variants[address] for address in revealed}) == 1, (
        f"the epoch completed a cross-variant pair: "
        f"{ {address: variants[address] for address in revealed} }"
    )


MAINNET_SHAPED = TESTNET.model_copy(update={"epoch_length": 20})
"""Testnet's rules on a mainnet-sized epoch: the shape the stress replays use."""


def _fund(state: State, index: int, variant: str) -> tuple[HybridKeypair, str, str]:
    """Register, fund and variant-tag one deterministic seat in ``state``."""
    keypair, address, secret = _seat(index)
    account = state.ensure(address)
    account.public_key = keypair.public_key_hex
    account.balance = 100 * COINS
    account.variant = variant
    return keypair, address, secret


def _replay_variant_layout(
    layout: list[tuple[str, int]],
    *,
    params: Any = TESTNET,
    epochs: int = ROSTER_EPOCHS,
) -> dict[int, Counter[str]]:
    """Replay ``epochs`` epochs of a stack split over ``layout``; return its rosters.

    :func:`_replay_running_stack` with the variant split, the seat count and the
    network parameters as arguments, so a stress shape (a large fleet plus many
    token variants, on a twenty-slot epoch) is a call rather than another copy of
    the loop. Each roster is counted by variant, as the replay that built it left
    it: the seats whose availability *and* reveal landed for that epoch.
    """
    names = [variant for variant, count in layout for _ in range(count)]
    state = State(params=params, height=(SEAT_EPOCH * params.epoch_length) - 1)
    seats = [_fund(state, index, variant) for index, variant in enumerate(names)]
    by_address = dict(
        zip(
            (address for _keypair, address, _secret in seats),
            names,
            strict=True,
        )
    )
    pool = Mempool(params=params, tip_state=state)
    work = state.copy()
    rosters: dict[int, Counter[str]] = {}
    for epoch in range(SEAT_EPOCH, SEAT_EPOCH + epochs):
        for keypair, address, secret in seats:
            if address in work.availability.get(epoch + 1, {}):
                pool.add_transaction(
                    WalletService(params, pool.projection).build_reveal(keypair, secret)
                )
            pool.add_transaction(
                WalletService(params, pool.projection).build_availability(
                    keypair, nonce_secret=secret, max_games=params.rounds_per_epoch
                )
            )
        for offset in range(params.epoch_length):
            height = epoch * params.epoch_length + offset
            chosen = pool.select_transactions(height=height, limit=1)
            assert len(chosen) == 1, f"height {height} had nothing to build"
            apply_transaction(work, chosen[0], height=height)
            work.height = height
            pool.reset(work)
        revealed = set(work.reveals.get(epoch + 1, {}))
        committed = set(work.availability.get(epoch + 1, {}))
        rosters[epoch + 1] = Counter(by_address[address] for address in revealed & committed)
    return rosters


def test_a_crowd_of_token_variants_leaves_the_weighed_roster_standing() -> None:
    """A mainnet-shaped epoch pays for standard chess whatever the token crowd does.

    The stress shape: a miner fleet (two standard seats here, standing for
    hundreds) beside twelve token variants of two seats each, every one of them
    posting availability and reveal every epoch. The focus used to be
    ``current // lead % len(variants)``, so the period was ``lead * N`` --
    eleven days at forty variants -- and the weighed roster went epochs with no
    pair at all. A token win weighs nothing, so a chain that spends its slots on
    tokens while standard is short never returns capacity to the pool. Standard
    must complete a pair in every epoch after the seeding one, and the turn must
    still reach the token variants.
    """
    layout = [("standard", 2)] + [(f"token-{index:04d}", 2) for index in range(1, 13)]
    rosters = _replay_variant_layout(layout, params=MAINNET_SHAPED, epochs=4)
    for epoch, roster in rosters.items():
        if epoch == SEAT_EPOCH + 1:
            continue
        assert roster["standard"] >= 2, f"epoch {epoch} left the weighed roster at {roster}"
    served = {
        name
        for name, _count in layout
        if any(counts[name] >= 2 for epoch, counts in rosters.items() if epoch > SEAT_EPOCH + 1)
    }
    assert len(served) >= 3, f"the turn did not rotate over the run: {served}"


def _seat_stack(
    variants: list[str],
    *,
    ready: tuple[int, ...] = (),
    served: tuple[int, ...] = (),
) -> tuple[Mempool, State, list[tuple[HybridKeypair, str, str]]]:
    """Seats that post availability for ``current+lead``, with optional chain state.

    ``ready`` names seats whose availability for ``current+1`` is already on
    chain and whose reveal for it is pending, so their variant is finishable this
    epoch -- which is what a variant that is not "short" looks like. ``served``
    names seats whose reveal landed for an earlier epoch: the chain state that
    says a variant has had its turn. Everything else has nothing mined at all.
    """
    state = State(params=TESTNET, height=(SEAT_EPOCH * TESTNET.epoch_length) - 1)
    seats = [_fund(state, index, variant) for index, variant in enumerate(variants)]
    for index in served:
        state.reveals.setdefault(SEAT_EPOCH - 2, {})[seats[index][1]] = "11" * 32
    reveal_epoch = SEAT_EPOCH + 1
    state.availability[reveal_epoch] = {
        seats[index][1]: Availability(
            network=TESTNET.network_id,
            miner=seats[index][1],
            epoch=reveal_epoch,
            max_games=TESTNET.rounds_per_epoch,
            commitment=commitment(seats[index][1], reveal_epoch, seats[index][2]),
        )
        for index in ready
    }
    pool = Mempool(params=TESTNET, tip_state=state)
    for index, (keypair, _address, secret) in enumerate(seats):
        wallet = WalletService(TESTNET, pool.projection)
        if index in ready:
            pool.add_transaction(wallet.build_reveal(keypair, secret))
        pool.add_transaction(
            wallet.build_availability(
                keypair, nonce_secret=secret, max_games=TESTNET.rounds_per_epoch
            )
        )
    return pool, state, seats


def test_the_turn_goes_to_the_variant_the_chain_has_not_served() -> None:
    """The turn follows the chain's roster history, not the pool's fee market.

    A weighed roster that was on chain one epoch ago yields the focus to a token
    variant that has never been on one, so the token's availability is picked
    first even though the weighed roster's work outranks every token variant's
    everywhere else (:func:`sccp.chain.mempool._variant_priority`).
    """
    pool, _state, seats = _seat_stack(
        ["standard", "standard", "token-0960", "token-0960"], ready=(0, 1), served=(0,)
    )
    height = SEAT_EPOCH * TESTNET.epoch_length
    chosen = pool.select_transactions(height=height, limit=2)
    assert {tx.sender for tx in chosen} == {seats[2][1], seats[3][1]}
    # The weighed roster's own work is still next, not behind the other variant.
    whole = pool.select_transactions(height=height)
    assert {tx.sender for tx in whole[2:]} == {seats[0][1], seats[1][1]}


def test_a_variant_with_one_seat_cannot_take_the_turn() -> None:
    """Two slots are the whole focus, so a variant that fields one seat wastes it.

    A single-seat variant cannot become a game: the pairing rule needs two seats of
    one variant, and an epoch has five slots in total.
    """
    pool, _state, seats = _seat_stack(
        ["standard", "standard", "token-0001"], ready=(0, 1), served=(0, 1)
    )
    chosen = pool.select_transactions(height=SEAT_EPOCH * TESTNET.epoch_length, limit=4)
    # token-0001 was served longest ago, but one seat is not a pair: the weighed
    # pair's reveal and availability take every slot the focus can reach.
    assert {tx.sender for tx in chosen} == {seats[0][1], seats[1][1]}


def test_a_commitment_inside_the_grace_window_can_hold_the_turn() -> None:
    """A seat that committed past the lead is seeded, and its variant a candidate.

    ``availability_grace_epochs`` lets a recovering miner commit for
    ``current + lead + grace``, and a reveal is valid for any epoch whose
    availability is on chain. The focus only ever looked at ``current + lead``, so
    a variant seeded inside the grace window was invisible to it and waited behind
    variants that committed on time.
    """
    variants = ["token-0001", "token-0001", "token-0002", "token-0002"]
    pool, state, seats = _seat_stack(variants)
    grace_epoch = SEAT_EPOCH + TESTNET.availability_lead + TESTNET.availability_grace_epochs
    state.availability[grace_epoch] = {
        address: Availability(
            network=TESTNET.network_id,
            miner=address,
            epoch=grace_epoch,
            max_games=TESTNET.rounds_per_epoch,
            commitment=commitment(address, grace_epoch, secret),
        )
        for _keypair, address, secret in seats[:2]
    }
    chosen = pool.select_transactions(height=SEAT_EPOCH * TESTNET.epoch_length, limit=2)
    assert {tx.sender for tx in chosen} == {seats[0][1], seats[1][1]}, (
        "the grace-window seats did not hold the turn"
    )


def test_the_weighed_rosters_seats_outrank_a_token_crowd() -> None:
    """Outside the focus, standard's seat work comes before any token variant's.

    The focus is two seats; the epoch's other slots are shared out by priority. A
    token crowd is unbounded (a ticket is a ``u64`` and a registration costs a
    fee), so a flat "everybody else's roster work" rank lets it dilute the weighed
    roster's leftovers to nothing -- which is what left standard with no seats at
    all in the forty-variant replay.
    """
    variants = ["standard", "standard", "token-0001", "token-0001", "token-0002", "token-0002"]
    pool, _state, seats = _seat_stack(variants, ready=(0, 1, 2, 3), served=(0, 1))
    chosen = pool.select_transactions(height=SEAT_EPOCH * TESTNET.epoch_length)
    order = [tx.sender for tx in chosen]
    # token-0001 holds the turn -- its reveal and its availability, both slots of
    # the focus and every later one -- then the weighed roster's reveals and
    # availabilities, and only then the token variant that does not hold the turn.
    assert set(order[:4]) == {seats[2][1], seats[3][1]}
    assert set(order[4:8]) == {seats[0][1], seats[1][1]}
    assert set(order[8:]) == {seats[4][1], seats[5][1]}


def test_selection_respects_the_size_cap(devnet_chain: Any, protocol_accounts: Any) -> None:
    chain = devnet_chain
    pool = _pool(chain)
    pool.add_transaction(_transfer(chain, protocol_accounts["alice"].address))
    full = pool.select_transactions(height=1)
    assert len(full) == 1
    assert pool.select_transactions(height=1, max_bytes=10) == []
    assert pool.select_transactions(height=1, limit=1) == full
    with pytest.raises(MempoolError, match="limit must be positive"):
        pool.select_transactions(height=1, limit=0)


def test_removal_and_expiry_rebuild_the_projection(
    devnet_chain: Any, protocol_accounts: Any
) -> None:
    chain = devnet_chain
    alice = protocol_accounts["alice"].address
    pool = _pool(chain)
    tx = _transfer(chain, alice)
    digest = pool.add_transaction(tx)
    pool.remove_transaction(digest)
    assert len(pool) == 0
    assert pool.projection.account(alice).balance == 0

    pool.add_transaction(tx)
    assert pool.prune(chain.params.mempool_ttl_blocks) == ()
    expired = pool.prune(chain.params.mempool_ttl_blocks + 2)
    assert expired == (digest,)
    assert len(pool) == 0
    assert pool.projection.account(alice).balance == 0


def test_removing_a_nonce_gap_reprojects_the_later_transaction(
    devnet_chain: Any, protocol_accounts: Any
) -> None:
    """A later nonce cannot stay pending once its predecessor is gone."""
    chain = devnet_chain
    pool = _pool(chain)
    first = _transfer(chain, protocol_accounts["alice"].address)
    pool.add_transaction(first)
    second = WalletService(chain.params, pool.projection).build_transfer(
        faucet_keypair("devnet"), protocol_accounts["bob"].address, 1 * COINS
    )
    pool.add_transaction(second)
    assert len(pool) == 2
    pool.remove_transaction(txid(first))
    assert len(pool) == 0
    pool.remove_transaction("00" * 32)  # unknown txid is a no-op
    assert len(pool) == 0


def test_reset_drops_what_the_new_tip_already_contains(
    devnet_chain: Any, protocol_accounts: Any
) -> None:
    chain = devnet_chain
    pool = _pool(chain)
    tx = _transfer(chain, protocol_accounts["alice"].address)
    pool.add_transaction(tx)
    tip = chain.state.copy()
    tip.ensure(tx.sender).nonce = 1
    pool.reset(tip)
    assert len(pool) == 0


def test_rebroadcast_reports_what_was_re_admitted(
    devnet_chain: Any, protocol_accounts: Any
) -> None:
    chain = devnet_chain
    pool = _pool(chain)
    tx = _transfer(chain, protocol_accounts["alice"].address)
    assert pool.rebroadcast((tx,), tip_state=chain.state) == (1, 0)
    assert pool.rebroadcast((tx,), tip_state=chain.state) == (0, 0), "already pending"
    stale_tip = chain.state.copy()
    stale_tip.ensure(tx.sender).nonce = 1
    assert pool.rebroadcast((tx,), tip_state=stale_tip) == (0, 0), "the nonce is spent"


def test_a_signed_draw_cannot_enter_the_mempool(
    live_chain: Any, chain_match: Any, protocol_accounts: Any
) -> None:
    """A valid draw transcript is not a settlement artifact.

    Both seats sign the drawn result, so every signature check passes; the
    admission path still refuses it because a ``WinProof`` requires a decisive
    replay. This is the end-to-end counterpart to ``require_win`` in
    ``validate_pgn``: a draw cannot become a mempool proof or a block body.
    """
    chain = live_chain.chain
    match = chain_match(chain, epoch=3)
    drawn = _drawn_proof(match, protocol_accounts)
    assert drawn.result == "1/2-1/2"

    with pytest.raises(MempoolError, match="needs a win"):
        _pool(chain).add_proof(drawn)

    with pytest.raises(PgnValidationError, match="needs a win"):
        validate_pgn(
            drawn.pgn,
            params=chain.params,
            expected=expected_from_certificate(drawn.certificate),
            require_win=True,
        )


def test_proof_admission_reports_the_settlement_window(live_chain: Any, chain_match: Any) -> None:
    """A proof for a future epoch is refused with the height it becomes usable at."""
    chain = live_chain.chain
    match = chain_match(chain, epoch=3)
    pool = _pool(chain)
    early = match.proof.model_copy(update={"epoch": 99})
    with pytest.raises(MempoolError, match="settlement starts at height"):
        pool.add_proof(early)


def test_proof_admission_names_a_closed_claim_window(live_chain: Any, chain_match: Any) -> None:
    """A proof past its window is refused with the wording a miner drops it on."""
    chain = live_chain.chain
    proof = chain_match(chain, epoch=3).proof
    closed = chain.state.copy()
    closed.height = epoch_end_height(3, chain.params) + chain.params.claim_window + 1
    pool = Mempool(params=chain.params, tip_state=closed, book=chain.book)
    with pytest.raises(MempoolError, match="claim window, which closed at height"):
        pool.add_proof(proof)


def test_proof_admission_dedupes_ids_and_games(live_chain: Any, chain_match: Any) -> None:
    chain = live_chain.chain
    pool = _pool(chain)
    proof = chain_match(chain, epoch=3).proof
    assert pool.add_proof(proof) == proof.proof_id
    assert pool.has_proof(proof.proof_id) is True
    assert len(pool) == 1
    with pytest.raises(MempoolError, match="already in the mempool"):
        pool.add_proof(proof)
    same_game = proof.model_copy(update={"proof_id": "aa" * 32})
    with pytest.raises(MempoolError, match="already has a pending proof"):
        pool.add_proof(same_game)
    pool.remove_proof(proof.proof_id)
    assert len(pool) == 0


def test_proof_selection_filters_by_winner_and_count(live_chain: Any, chain_match: Any) -> None:
    chain = live_chain.chain
    match = chain_match(chain, epoch=3)
    pool = _pool(chain)
    pool.add_proof(match.proof)
    winner = match.proof.winner
    assert pool.select_proofs(winner, 1, height=4) == [match.proof]
    assert pool.select_proofs(winner, 0, height=4) == []
    assert pool.select_proofs("not-a-miner", 1, height=4) == []
    # A standard proof is weighed and never an extra, whoever won it.
    assert pool.select_extras(1, height=4) == []


def test_two_proofs_against_one_loser_both_wait_in_the_pool(
    live_chain: Any, chain_match: Any, protocol_accounts: Any
) -> None:
    """Distinct opponents is a block rule; the pool is not a block.

    A two-seat roster loses every game as one seat or the other, so admission
    that refused a proof naming an already-pending loser could hold one proof
    per seat and nothing else. The node then took no further proof at all, and
    the epoch's other games were refused one after another: on the 2026-12-27
    testnet that was every finished match from epoch 6 on. The two proofs are
    settled in different blocks, and :meth:`Mempool.select_proofs` -- not
    admission -- is what keeps them out of the same one.
    """
    chain = live_chain.chain
    match = chain_match(chain, epoch=3)
    first = match.proof
    second = _second_win(match, protocol_accounts)
    assert second.winner == first.winner
    assert second.loser == first.loser, "same seats, same colours, a different game"
    assert second.game_hash != first.game_hash
    pool = _pool(chain)
    assert pool.add_proof(first) == first.proof_id
    assert pool.add_proof(second) == second.proof_id
    assert len(pool) == 2
    # One block carries one win over that seat: the lower proof id goes first
    # and the other waits for the next block.
    settle_height = epoch_end_height(3, chain.params) + 1
    ordered = sorted((first, second), key=lambda proof: proof.proof_id)
    assert pool.select_proofs(first.winner, 2, height=settle_height) == [ordered[0]]
    pool.remove_proof(ordered[0].proof_id)
    assert pool.select_proofs(first.winner, 2, height=settle_height) == [ordered[1]]


def test_proof_selection_opens_after_the_epochs_last_block(
    live_chain: Any, chain_match: Any
) -> None:
    """A proof settles from the first block after its epoch, as consensus allows."""
    chain = live_chain.chain
    match = chain_match(chain, epoch=3)
    pool = _pool(chain)
    pool.add_proof(match.proof)
    last = epoch_end_height(3, chain.params)
    window = chain.params.claim_window
    assert pool.select_proofs(match.proof.winner, 1, height=last) == []
    assert pool.select_proofs(match.proof.winner, 1, height=last + 1) == [match.proof]
    assert pool.select_proofs(match.proof.winner, 1, height=last + window) == [match.proof]
    assert pool.select_proofs(match.proof.winner, 1, height=last + window + 1) == []


def test_reset_keeps_only_proofs_the_next_block_can_settle(
    live_chain: Any, chain_match: Any
) -> None:
    chain = live_chain.chain
    proof = chain_match(chain, epoch=3).proof
    last = epoch_end_height(3, chain.params)
    window = chain.params.claim_window

    def kept(height: int) -> bool:
        """Whether a pool re-based on a tip at ``height`` still offers the proof."""
        tip = chain.state.copy()
        tip.height = height
        pool = _pool(chain)
        pool.add_proof(proof)
        pool.reset(tip)
        return proof.proof_id in pool.proofs

    assert kept(last - 1) is False, "the next block is still epoch 3's last"
    assert kept(last) is True, "the next block opens epoch 4"
    assert kept(last + window - 1) is True, "the claim window is still open"
    assert kept(last + window) is False, "the claim window has closed"


def test_rebasing_and_selection_reuse_admission_signature_verification(
    devnet_chain: Any, protocol_accounts: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pool entry is immutable and was verified on the way in.

    Re-checking the hybrid signature on every block re-base and every selection
    pass was the dominant cost of a deep pool. The consensus path still verifies
    (see ``test_connect_still_verifies_a_signature_swapped_after_admission``).
    """
    chain = devnet_chain
    pool = _pool(chain)
    tx = _transfer(chain, protocol_accounts["alice"].address)
    pool.add_transaction(tx)

    def forbidden(*args: Any, **kwargs: Any) -> bool:
        raise AssertionError("mempool maintenance must not re-verify the signature")

    monkeypatch.setattr("sccp.chain.tx.hybrid_verify", forbidden)
    pool.reset(chain.state)
    assert pool.has_transaction(txid(tx)) is True
    assert [txid(chosen) for chosen in pool.select_transactions(height=1)] == [txid(tx)]
    assert pool.projection.account(protocol_accounts["alice"].address).balance == 10 * COINS


def test_the_nonce_index_survives_removal_and_rebasing(
    devnet_chain: Any, protocol_accounts: Any
) -> None:
    chain = devnet_chain
    pool = _pool(chain)
    first = _transfer(chain, protocol_accounts["alice"].address)
    pool.add_transaction(first)
    pool.remove_transaction(txid(first))
    replacement = _transfer(chain, protocol_accounts["bob"].address)
    assert pool.add_transaction(replacement) == txid(replacement)

    pool.reset(chain.state)
    clash = _transfer(chain, protocol_accounts["alice"].address)
    with pytest.raises(MempoolError, match="nonce 0"):
        pool.add_transaction(clash)


def test_a_payload_changed_after_admission_is_dropped_on_rebase(
    devnet_chain: Any, protocol_accounts: Any
) -> None:
    """A frozen model still exposes its nested payload; the txid guard covers it."""
    chain = devnet_chain
    pool = _pool(chain)
    tx = _transfer(chain, protocol_accounts["alice"].address)
    pool.add_transaction(tx)
    tx.payload["amount"] = 2 * COINS
    assert pool.select_transactions(height=1) == []
    assert len(pool) == 0
    pool.reset(chain.state)
    assert len(pool) == 0


def test_admission_reports_an_unencodable_payload_as_a_mempool_error(
    devnet_chain: Any, protocol_accounts: Any
) -> None:
    """Admission hashes the tx before validating it, so it translates the failure."""
    chain = devnet_chain
    pool = _pool(chain)
    tx = _transfer(chain, protocol_accounts["alice"].address)
    tx.payload["memo"] = "\ud800"
    with pytest.raises(MempoolError, match=r"rejected \(schema\)"):
        pool.add_transaction(tx)
    assert len(pool) == 0


def test_a_payload_mutated_into_an_unencodable_value_is_dropped(
    devnet_chain: Any, protocol_accounts: Any
) -> None:
    """The maintenance txid guard cannot hash ``1.5`` or a surrogate; it drops instead."""
    chain = devnet_chain
    selecting, resetting = _pool(chain), _pool(chain)
    for pool, mutated in ((selecting, 1.5), (resetting, "\ud800")):
        tx = _transfer(chain, protocol_accounts["alice"].address)
        assert pool.add_transaction(tx) == txid(tx)
        tx.payload["memo"] = mutated
    assert selecting.select_transactions(height=1) == []
    assert len(selecting) == 0
    resetting.reset(chain.state)
    assert len(resetting) == 0


# --- node policy: the pool is bounded ---------------------------------------


def test_the_byte_cap_refuses_a_transaction_the_pool_cannot_hold(
    devnet_chain: Any, protocol_accounts: Any
) -> None:
    chain = devnet_chain
    first = _transfer(chain, protocol_accounts["alice"].address)
    faucet = faucet_keypair("devnet")
    pool = Mempool(
        params=chain.params,
        tip_state=chain.state,
        book=chain.book,
        max_bytes=tx_size(first),
    )
    pool.add_transaction(first)
    assert pool.transaction_bytes == tx_size(first)
    # The pending transaction has the same sender, and a sender's queue is never
    # split: evicting it would orphan the new one's nonce, so the pool refuses.
    second = WalletService(chain.params, pool.projection).build_transfer(
        faucet, protocol_accounts["bob"].address, 1 * COINS
    )
    with pytest.raises(MempoolError, match="mempool is full"):
        pool.add_transaction(second)
    assert len(pool) == 1


def test_pool_pressure_evicts_the_cheapest_whole_queue_and_then_stops(live_chain: Any) -> None:
    """A sender queueing cheap transactions must not cost more than its own queue.

    Eviction ranks a sender's queue by the *fee* a builder reads first -- the
    queue's cheapest transaction stands for all of it -- and a victim's whole
    queue goes, because dropping one of a sender's transactions would orphan the
    rest on its nonce. The pass also has to stop as soon as the newcomer fits:
    evicting a sender that was not needed would let a flood of cheap transactions
    push better-paying ones out.
    """
    chain = live_chain.chain
    params = chain.params
    faucet = faucet_keypair("devnet")
    alice = live_chain.accounts["alice"]
    bob = live_chain.accounts["bob"]
    to = live_chain.accounts["carol"].address

    def build(pool: Mempool, keypair: Any, fee: int) -> Any:
        return WalletService(params, pool.projection).build_transfer(
            keypair, to, 1 * COINS, fee=fee
        )

    # Build and size the three queues in a scratch pool: the cheap one holds two
    # chained transactions, the other two hold one each at a higher fee.
    probe = Mempool(params=params, tip_state=chain.state, book=chain.book)
    cheap_one = build(probe, faucet, params.min_fee)
    probe.add_transaction(cheap_one)
    cheap_two = build(probe, faucet, params.min_fee)
    probe.add_transaction(cheap_two)
    middle = build(probe, alice.keypair, params.min_fee * 4)
    probe.add_transaction(middle)
    rich = build(probe, bob.keypair, params.min_fee * 8)

    cap = tx_size(cheap_one) + tx_size(cheap_two) + tx_size(middle)
    pool = Mempool(params=params, tip_state=chain.state, book=chain.book, max_bytes=cap)
    for tx in (cheap_one, cheap_two, middle):
        pool.add_transaction(tx)
    assert pool.transaction_bytes == cap

    pool.add_transaction(rich)
    assert txid(rich) in pool.transactions
    # The two cheap transactions left together, so no orphaned nonce remains,
    # and the mid-fee sender was kept because the pool already fit.
    assert sorted(entry.tx.sender for entry in pool.transactions.values()) == sorted(
        [alice.address, bob.address]
    )


def test_a_full_pool_evicts_traffic_before_roster_work() -> None:
    """A seat's availability outlives a better-paying transfer at the byte cap.

    Eviction ranked by fee alone, so a seat's minimum-fee availability was the
    first queue overboard and the epoch lost the seat: no selection-time focus can
    recover a transaction admission already dropped. A transfer refused at the cap
    is signed again at the next height; a dropped availability is an epoch gone.
    """
    state = State(params=TESTNET, height=(SEAT_EPOCH * TESTNET.epoch_length) - 1)
    seat = _fund(state, 0, "standard")
    drip = hybrid_keypair_from_seed(b"\x77" * 32)
    drip_address = encode_address(drip.public_key_bytes, TESTNET)
    state.ensure(drip_address).balance = 100 * COINS
    other = _fund(state, 1, "standard")

    probe = Mempool(params=TESTNET, tip_state=state)
    wallet = WalletService(TESTNET, probe.projection)
    availability = wallet.build_availability(
        seat[0], nonce_secret=seat[2], max_games=TESTNET.rounds_per_epoch
    )
    rich = wallet.build_transfer(drip, seat[1], 1 * COINS, fee=TESTNET.min_fee * 10)
    newcomer = WalletService(TESTNET, probe.projection).build_transfer(
        other[0], seat[1], 1 * COINS, fee=TESTNET.min_fee
    )
    cap = tx_size(availability) + tx_size(rich) + tx_size(newcomer)
    pool = Mempool(params=TESTNET, tip_state=state, max_bytes=cap - tx_size(newcomer) + 1)
    pool.add_transaction(availability)
    pool.add_transaction(rich)
    assert pool.transaction_bytes == cap - tx_size(newcomer)

    pool.add_transaction(newcomer)
    senders = {entry.tx.sender for entry in pool.transactions.values()}
    assert seat[1] in senders, "the seat's availability was evicted for traffic"
    assert drip_address not in senders, "the better-paying transfer was not the victim"
    assert other[1] in senders


def _variant_state(chain: Any) -> Any:
    """A copy of the tip state that knows the C960 variant.

    A variant transfer carries the asset id, so it is a few dozen canonical bytes
    larger than a native one: the cheapest way to hold two transactions of the same
    fee at different sizes in a test.
    """
    state = chain.state.copy()
    state.tokens[C960_VARIANT] = TokenRecord(
        name=C960_VARIANT,
        variant=C960,
        owner=next(iter(state.accounts)),
        registered_at_height=0,
    )
    return state


def test_a_queue_is_ranked_by_its_cheapest_transaction(live_chain: Any) -> None:
    """A rich transaction does not protect the cheap one beside it.

    Alice queues one transaction at 8x the minimum and a chained one at the
    minimum. Ranking her queue by its *best* transaction would make her look like
    the richest sender in the pool and evict Bob instead; ranking it by the fee a
    builder actually reads first -- the floor of the queue -- evicts her.
    """
    chain = live_chain.chain
    params = chain.params
    carol = live_chain.accounts["carol"]
    alice = live_chain.accounts["alice"]
    bob = live_chain.accounts["bob"]
    to = carol.address

    def build(pool: Mempool, keypair: Any, fee: int) -> Any:
        wallet = WalletService(params, pool.projection)
        recipient = to if wallet.address_for(keypair) != to else alice.address
        return wallet.build_transfer(keypair, recipient, 1 * COINS, fee=fee)

    probe = Mempool(params=params, tip_state=chain.state, book=chain.book)
    rich = build(probe, alice.keypair, params.min_fee * 8)
    probe.add_transaction(rich)
    cheap = build(probe, alice.keypair, params.min_fee)
    probe.add_transaction(cheap)
    middle = build(probe, bob.keypair, params.min_fee * 4)
    probe.add_transaction(middle)
    incoming = build(probe, faucet_keypair("devnet"), params.min_fee * 6)

    cap = sum(tx_size(item) for item in (rich, cheap, middle))
    pool = Mempool(params=params, tip_state=chain.state, book=chain.book, max_bytes=cap)
    for item in (rich, cheap, middle):
        pool.add_transaction(item)
    assert pool.transaction_bytes == cap

    pool.add_transaction(incoming)
    # Alice's whole queue went, so her chained nonce left with it, and Bob was kept
    # because the pool already fit once her two transactions were gone.
    assert set(pool.transactions) == {txid(middle), txid(incoming)}


def test_eviction_prefers_the_newest_queue_when_the_fees_tie(live_chain: Any) -> None:
    """Equal fees fall back to arrival order, not to the largest transaction.

    Alice's queue is the older *and* the larger of the two (a variant transfer,
    a few dozen bytes longer), so a per-byte ranking evicts her and an
    oldest-first ranking keeps her forever. The documented tie-break is the
    newest queue first, with the txid only for queues that arrived in the same
    block -- two nodes holding the same pool then choose the same victim.
    """
    chain = live_chain.chain
    params = chain.params
    state = _variant_state(chain)
    alice = live_chain.accounts["alice"]
    bob = live_chain.accounts["bob"]
    to = live_chain.accounts["carol"].address
    state.credit_asset(alice.address, C960_ASSET_ID, 10 * COINS)

    wallet = WalletService(params, state)
    fee = params.min_fee * 4
    older = wallet.build_transfer(alice.keypair, to, 1 * COINS, fee=fee, asset=C960_ASSET_ID)
    newer = wallet.build_transfer(bob.keypair, to, 1 * COINS, fee=fee)
    incoming = wallet.build_transfer(faucet_keypair("devnet"), alice.address, 1 * COINS, fee=fee)
    assert tx_size(older) > tx_size(newer)

    cap = tx_size(older) + tx_size(newer)
    pool = Mempool(params=params, tip_state=state, book=chain.book, max_bytes=cap)
    pool.add_transaction(older, height=pool.next_height)
    pool.add_transaction(newer, height=pool.next_height + 1)

    pool.add_transaction(incoming)
    assert set(pool.transactions) == {txid(older), txid(incoming)}


def test_a_rejected_admission_leaves_the_pool_exactly_as_it_was(live_chain: Any) -> None:
    """Eviction is a decision taken after the checks, not before them (audit M-03).

    The audit's repro showed one unsigned payload emptying another sender's queue
    and then being refused for a balance it never had, and a payload larger than
    the pool emptying it and being refused with an error that reported the emptied
    pool. Neither attempt may change the pool.
    """
    chain = live_chain.chain
    params = chain.params
    state = _variant_state(chain)
    faucet = faucet_keypair("devnet")
    alice = live_chain.accounts["alice"]
    bob = live_chain.accounts["bob"]
    carol = live_chain.accounts["carol"]
    state.credit_asset(alice.address, C960_ASSET_ID, 10 * COINS)
    wallet = WalletService(params, state)

    honest = [
        wallet.build_transfer(faucet, alice.address, 1 * COINS),
        wallet.build_transfer(bob.keypair, alice.address, 1 * COINS),
    ]
    cap = sum(tx_size(item) for item in honest)
    pool = Mempool(params=params, tip_state=state, book=chain.book, max_bytes=cap + 8)
    for item in honest:
        pool.add_transaction(item)
    before = (set(pool.transactions), pool.transaction_bytes, pool.projection.state_root())

    def unchanged() -> None:
        after = (set(pool.transactions), pool.transaction_bytes, pool.projection.state_root())
        assert after == before

    # 1. Unsigned. The audit's repro needed no signature at all to evict.
    unsigned = WalletService(params, pool.projection).build_transfer(faucet, bob.address, 1 * COINS)
    unsigned = unsigned.model_copy(update={"signature": None})
    with pytest.raises(MempoolError, match="signature"):
        pool.add_transaction(unsigned)
    unchanged()

    # 2. Signed, but against a balance the sender does not hold: the check the
    #    repro ran last, after the eviction had already happened.
    optimistic = pool.projection.copy()
    optimistic.ensure(bob.address).balance = 10_000 * COINS
    broke = WalletService(params, optimistic).build_transfer(
        bob.keypair, carol.address, 5_000 * COINS
    )
    with pytest.raises(MempoolError, match="balance"):
        pool.add_transaction(broke)
    unchanged()

    # 3. Larger than the pool can hold at all: refused, and the error reports the
    #    pool as it stands rather than one it just emptied.
    tight = Mempool(params=params, tip_state=state, book=chain.book, max_bytes=tx_size(honest[0]))
    tight.add_transaction(honest[0])
    oversized = wallet.build_transfer(alice.keypair, bob.address, 1 * COINS, asset=C960_ASSET_ID)
    assert tx_size(oversized) > tight.max_bytes
    with pytest.raises(MempoolError) as caught:
        tight.add_transaction(oversized)
    assert f"{tight.max_bytes} of {tight.max_bytes} bytes" in str(caught.value)
    assert set(tight.transactions) == {txid(honest[0])}


def test_a_zero_byte_cap_means_unbounded(devnet_chain: Any, protocol_accounts: Any) -> None:
    chain = devnet_chain
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book, max_bytes=0)
    pool.add_transaction(_transfer(chain, protocol_accounts["alice"].address))
    assert pool.transaction_bytes > 0


def test_one_sender_cannot_keep_more_than_its_share_pending(
    devnet_chain: Any, protocol_accounts: Any
) -> None:
    chain = devnet_chain
    faucet = faucet_keypair("devnet")
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book, max_per_sender=1)
    pool.add_transaction(_transfer(chain, protocol_accounts["alice"].address))
    queued = WalletService(chain.params, pool.projection).build_transfer(
        faucet, protocol_accounts["bob"].address, 1 * COINS
    )
    with pytest.raises(MempoolError, match="already has 1 transactions pending"):
        pool.add_transaction(queued)
    assert len(pool) == 1


def test_the_node_fee_floor_is_above_the_consensus_minimum(
    devnet_chain: Any, protocol_accounts: Any
) -> None:
    chain = devnet_chain
    tx = _transfer(chain, protocol_accounts["alice"].address, fee=chain.params.min_fee)
    pool = Mempool(
        params=chain.params,
        tip_state=chain.state,
        book=chain.book,
        fee_per_byte=chain.params.min_fee,
    )
    with pytest.raises(MempoolError, match="below this node's policy"):
        pool.add_transaction(tx)
    assert len(pool) == 0
    generous = Mempool(params=chain.params, tip_state=chain.state, book=chain.book, fee_per_byte=0)
    assert generous.add_transaction(tx) == txid(tx)


def test_the_proof_pool_is_bounded_and_accounts_for_removals(
    live_chain: Any, chain_match: Any
) -> None:
    chain = live_chain.chain
    proof = chain_match(chain, epoch=3).proof
    size = proof_size(proof)
    assert size > 0
    pool = Mempool(
        params=chain.params,
        tip_state=chain.state,
        book=chain.book,
        max_proof_bytes=size - 1,
    )
    with pytest.raises(MempoolError, match="proof pool is full"):
        pool.add_proof(proof)
    roomy = Mempool(
        params=chain.params, tip_state=chain.state, book=chain.book, max_proof_bytes=size
    )
    roomy.add_proof(proof)
    assert roomy.proof_bytes == size
    roomy.remove_proof(proof.proof_id)
    assert roomy.proof_bytes == 0
    roomy.add_proof(proof)
    roomy.reset(chain.state.copy())
    assert roomy.proof_bytes == sum(proof_size(item) for item in roomy.proofs.values())
