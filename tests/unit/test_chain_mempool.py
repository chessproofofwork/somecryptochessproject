"""The mempool: admission, ordering, maintenance and proof pooling."""

from __future__ import annotations

from typing import Any

import chess
import pytest

from sccp.chain.genesis import faucet_keypair
from sccp.chain.mempool import Mempool, proof_size
from sccp.chain.state import EpochRecord, RosterMember, State, epoch_end_height
from sccp.chain.tx import tx_size, txid
from sccp.chess.pgn import validate_pgn
from sccp.crypto.address import encode_address
from sccp.errors import MempoolError, PgnValidationError
from sccp.protocol.models import OpeningRef, WinProof
from sccp.protocol.pairing import RosterEntry, pair
from sccp.protocol.transcript import (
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
        result = sign_result(result, certificate, seat, by_address[address].keypair)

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


def _hinted_epoch_state(
    params: Any,
    accounts: Any,
    beacon: Any,
    roster: Any,
    availability: Any,
) -> State:
    """A tip state whose epoch record is the roster a relay would pair from."""
    by_address = {account.address: account for account in accounts.values()}
    members = {
        address: RosterMember(
            public_key=by_address[address].keypair.public_key_hex,
            engine="mock-v1",
            max_games=entry.max_games,
            recent_opponents=entry.recent_opponents,
        )
        for address, entry in roster.items()
    }
    state = State(
        params=params,
        height=epoch_end_height(beacon.epoch, params),
        timestamps=[1_700_000_000],
    )
    for account in accounts.values():
        state.ensure(account.address).public_key = account.keypair.public_key_hex
    state.epochs[beacon.epoch] = EpochRecord(
        epoch=beacon.epoch,
        beacon=beacon,
        roster=members,
        availability=dict(availability),
        quotas={address: entry.max_games for address, entry in roster.items()},
        roster_root=State.roster_root_of(members),
        matchable=True,
    )
    return state


def test_a_proof_settles_against_the_cooldown_window_the_record_carries(
    protocol_params: Any,
    protocol_accounts: Any,
    protocol_availability: Any,
    protocol_book: Any,
    protocol_beacon: Any,
    protocol_public_keys: Any,
    signed_match_builder: Any,
) -> None:
    """Admission re-pairs from the epoch record, so it has to see the hint.

    The relay pairs from the record ``/v1/epochs/{e}`` serves, and admission
    runs the block's checklist against the same record. This drives the real
    admission path twice: once with the record carrying the cooldown window and
    once without it, which is the difference between a settled game and a block
    that can never carry the proof.
    """
    params = protocol_params.model_copy(update={"opponent_cooldown": 3})
    availability = {item.miner: item.commitment for item in protocol_availability.values()}
    plain = {
        account.address: RosterEntry(address=account.address, max_games=3)
        for account in protocol_accounts.values()
    }
    paired = pair(
        list(plain.values()),
        bytes.fromhex(protocol_beacon.hash),
        network=params.network_id,
        epoch=protocol_beacon.epoch,
        round_number=0,
        rounds_per_epoch=params.rounds_per_epoch,
    )
    assert len(paired) == 1, "three seats pair exactly once"
    rematch = (paired[0].white, paired[0].black)
    hinted = {
        address: RosterEntry(
            address=address,
            max_games=3,
            recent_opponents=(rematch[1],) if address == rematch[0] else (),
        )
        for address in plain
    }
    match = signed_match_builder(
        params=params,
        certificate_accounts=protocol_accounts,
        book=protocol_book,
        beacon=protocol_beacon,
        roster=hinted,
        public_keys=protocol_public_keys,
        availability=availability,
        opponent_cooldown=3,
    )
    assert {match.matchup.white, match.matchup.black} != set(rematch), "the hint steered the pair"

    admitted = Mempool(
        params=params,
        tip_state=_hinted_epoch_state(
            params, protocol_accounts, protocol_beacon, hinted, availability
        ),
        book=protocol_book,
    )
    assert admitted.add_proof(match.proof) == match.proof.proof_id

    blind = Mempool(
        params=params,
        tip_state=_hinted_epoch_state(
            params, protocol_accounts, protocol_beacon, plain, availability
        ),
        book=protocol_book,
    )
    with pytest.raises(MempoolError, match="not the one this roster and beacon produce"):
        blind.add_proof(match.proof)


def test_a_cooldown_reads_the_roster_not_the_live_counters(
    live_chain: Any, chain_match: Any
) -> None:
    """A rematch the record cannot avoid settles, whatever the counters say.

    ``open_epoch`` writes the hint before the block that opens the epoch applies
    its own proofs, so the counters that name an opponent one epoch back never
    reach that epoch's roster. Judging the proof by the counters instead of the
    roster refused a game the relay had legally paired -- a loss no miner could
    see. A positive cooldown therefore admits this proof: the record's roster
    cannot steer the round anywhere else.
    """
    from sccp.chain.state import MinerStats

    chain = live_chain.chain
    proof = chain_match(chain, epoch=3).proof
    state = chain.state.copy()
    state.miner_stats[proof.winner] = MinerStats(
        wins=1, games=1, last_opponent_epoch={proof.loser: proof.epoch}
    )

    pool = Mempool(params=chain.params, tip_state=state, book=chain.book)
    assert pool.add_proof(proof) == proof.proof_id

    strict = chain.params.model_copy(update={"opponent_cooldown": 1})
    guarded = Mempool(params=strict, tip_state=state, book=chain.book)
    assert guarded.add_proof(proof) == proof.proof_id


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

    Eviction is by fee per byte and a victim's whole queue goes, because dropping
    one of a sender's transactions would orphan the rest on its nonce. The pass
    also has to stop as soon as the newcomer fits: evicting a sender that was not
    needed would let a flood of cheap transactions push better-paying ones out.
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
