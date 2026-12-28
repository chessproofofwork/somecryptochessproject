"""Chain-registered variants settle proofs and mint their own token.

A registration is ordinary consensus state: a certificate, a PGN and a win
proof for a token that did not exist at the parent tip must verify exactly like
a standard one's. What a custom token's proofs cannot do is buy the network
anything: they are *unweighed* extras -- no quota slot, no chain work, no ZQWX
subsidy, no finality weight (see :func:`sccp.chain.block.weighed_proofs`).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from sccp.chain.block import BlockFailure, connect_block, weighed_proofs
from sccp.chain.mempool import Mempool
from sccp.chess.openings import OpeningBook
from sccp.chess.pgn import validate_pgn
from sccp.chess.rulesets import ruleset_for
from sccp.chess.variants import board_for_variant
from sccp.config import NetworkParams, VariantParams, derive_token_asset_id, derive_variant_asset_id
from sccp.crypto.address import encode_address
from sccp.crypto.pq import hybrid_keypair_from_seed
from sccp.errors import BlockValidationError, ProofVerificationError, RelayError
from sccp.miner.block_builder import BlockBuilder
from sccp.miner.matchmaker import Matchmaker
from sccp.node.miner import NodeMiner
from sccp.node.service import NodeService
from sccp.protocol.models import OpeningRef, RosterMember
from sccp.protocol.pairing import RosterEntry, pair
from sccp.protocol.transcript import (
    build_win_proof,
    create_certificate,
    create_result,
    expected_from_certificate,
    opening_hash,
    pgn_headers,
    render_transcript_pgn,
    sign_certificate,
    sign_result,
    token_opening_ref,
)
from sccp.protocol.verification import ProofContext, ProofFailure, verify_win_proof
from sccp.variants import STANDARD_VARIANT
from sccp.wallet.service import WalletService

TOKEN = "dragonchess"
SYMBOL = "DRG"
DISPLAY_NAME = "Dragon Chess"
TOKEN_MIN_PLIES = 4
TOKEN_SUBSIDY = 40


def _token(*, min_plies: int = TOKEN_MIN_PLIES, opening_book: str = "v1") -> VariantParams:
    """A chain-registered token settled by the built-in standard ruleset."""
    return VariantParams(
        name=TOKEN,
        rules="chess",
        ruleset="standard",
        asset=derive_variant_asset_id(TOKEN, SYMBOL, 8, "standard"),
        symbol=SYMBOL,
        display_name=DISPLAY_NAME,
        subsidy=TOKEN_SUBSIDY,
        min_plies=min_plies,
        opening_book=opening_book,
    )


def _registered_match(
    *,
    params: NetworkParams,
    accounts: Any,
    book: OpeningBook,
    beacon: Any,
    roster: dict[str, RosterEntry],
    token: VariantParams,
) -> Any:
    """Play a scholar's mate as ``token`` and return its proof.

    The roster has already been rewritten to the token, so pairing, the
    certificate and the proof all name a variant the parent state does not
    contain.
    """
    beacon_bytes = bytes.fromhex(beacon.hash)
    matchups = pair(
        list(roster.values()),
        beacon_bytes,
        network=params.network_id,
        epoch=beacon.epoch,
        round_number=0,
        rounds_per_epoch=params.rounds_per_epoch,
    )
    assert len(matchups) == 1
    matchup = matchups[0]
    assert matchup.variant == token.name
    variants = {token.name: token}
    rules = ruleset_for(token.ruleset or token.name)
    opening = token_opening_ref(
        token,
        beacon_bytes,
        matchup.match_id,
        rules=rules,
    )
    if opening is None:
        line = book.select(beacon_bytes, matchup.match_id)
        opening = OpeningRef(
            book_version=line.book_version,
            line_id=line.line_id,
            hash=opening_hash(
                line.book_version,
                line.line_id,
                line.moves,
                variant=token.name,
            ),
            moves=line.moves,
            variant=token.name,
        )
    engines = {
        account.address: f"mock-v1:{index:016d}"
        for index, account in enumerate(accounts.values(), start=1)
    }
    certificate = create_certificate(
        matchup,
        opening,
        engine_white=engines[matchup.white],
        engine_black=engines[matchup.black],
        variants=variants,
    )
    by_address = {account.address: account for account in accounts.values()}
    certificate = sign_certificate(certificate, "white", by_address[certificate.white].keypair)
    certificate = sign_certificate(certificate, "black", by_address[certificate.black].keypair)

    board = board_for_variant(
        token.ruleset or token.name,
        certificate.opening.start_fen,
        token_start_fen=token.start_fen,
    )
    for san in certificate.opening.moves:
        board.push(board.parse_san(san))
    for san in ("Qh5", "Nf6", "Qxf7#"):
        board.push(board.parse_san(san))
    pgn = render_transcript_pgn(
        certificate,
        board,
        result="1-0",
        termination="checkmate",
        variants=variants,
    )
    parsed = validate_pgn(
        pgn,
        params=params,
        expected=expected_from_certificate(certificate),
        require_win=True,
        variants=variants,
    )
    result = create_result(certificate, parsed)
    for seat in ("white", "black"):
        result = sign_result(
            result,
            certificate,
            seat,
            by_address[getattr(certificate, seat)].keypair,
        )
    return build_win_proof(
        certificate,
        pgn,
        result.result_signatures,
        params=params,
        variants=variants,
    )


def test_a_registered_variant_builds_a_standard_pgn_and_verifies(
    protocol_params: NetworkParams,
    protocol_accounts: Any,
    protocol_book: OpeningBook,
    protocol_beacon: Any,
    protocol_availability: Any,
    protocol_public_keys: dict[str, str],
) -> None:
    token = _token()
    roster = {
        account.address: RosterEntry(
            address=account.address,
            max_games=3,
            variant=token.name,
        )
        for account in protocol_accounts.values()
    }
    availability = {item.miner: item.commitment for item in protocol_availability.values()}
    proof = _registered_match(
        params=protocol_params,
        accounts=protocol_accounts,
        book=protocol_book,
        beacon=protocol_beacon,
        roster=roster,
        token=token,
    )

    variants = {token.name: token}
    headers = pgn_headers(proof.certificate, variants=variants)
    assert headers["Rules"] == token.rules
    assert "Variant" not in headers
    assert "FEN" not in headers

    context = ProofContext(
        params=protocol_params,
        beacon=protocol_beacon,
        roster=roster,
        public_keys=protocol_public_keys,
        book=protocol_book,
        availability=availability,
        variants=variants,
    )
    verified = verify_win_proof(proof, context)
    assert verified.proof.variant == token.name
    assert verified.parsed.plies >= token.min_plies

    shorter = token.model_copy(update={"min_plies": 99})
    assert proof.low_ply is False
    short_context = ProofContext(
        params=protocol_params,
        beacon=protocol_beacon,
        roster=roster,
        public_keys=protocol_public_keys,
        book=protocol_book,
        availability=availability,
        variants={token.name: shorter},
    )
    with pytest.raises(ProofVerificationError) as excinfo:
        verify_win_proof(proof, short_context)
    assert excinfo.value.reason is ProofFailure.PGN
    assert "at least 99" in str(excinfo.value)


def test_a_token_can_start_from_a_pinned_middle_game_fen(
    protocol_params: NetworkParams,
    protocol_accounts: Any,
    protocol_book: OpeningBook,
    protocol_beacon: Any,
    protocol_availability: Any,
    protocol_public_keys: dict[str, str],
) -> None:
    """A pinned FEN is the shared prefix, and a proof replay carries it."""
    token = VariantParams(
        name="token-0048",
        ticket="0048",
        rules="chess",
        ruleset="standard",
        asset=derive_token_asset_id("0048", 8, "standard"),
        symbol="PIN",
        display_name="Pinned Start",
        subsidy=TOKEN_SUBSIDY,
        min_plies=1,
        start_fen="rnbqk1nr/pppp1ppp/8/2b1p3/2B1P3/8/PPPP1PPP/RNBQK1NR w KQkq - 2 3",
        opening_book="none",
    )
    canonical = "rnbqk1nr/pppp1ppp/8/2b1p3/2B1P3/8/PPPP1PPP/RNBQK1NR w KQkq - 0 1"
    assert token.start_fen == canonical
    roster = {
        account.address: RosterEntry(
            address=account.address,
            max_games=3,
            variant=token.name,
        )
        for account in protocol_accounts.values()
    }
    availability = {item.miner: item.commitment for item in protocol_availability.values()}
    proof = _registered_match(
        params=protocol_params,
        accounts=protocol_accounts,
        book=protocol_book,
        beacon=protocol_beacon,
        roster=roster,
        token=token,
    )

    assert proof.opening.book_version == "none"
    assert proof.opening.moves == ()
    assert proof.opening.start_fen == canonical
    variants = {token.name: token}
    headers = pgn_headers(proof.certificate, variants=variants)
    assert headers["FEN"] == canonical
    assert headers["SetUp"] == "1"

    context = ProofContext(
        params=protocol_params,
        beacon=protocol_beacon,
        roster=roster,
        public_keys=protocol_public_keys,
        book=protocol_book,
        availability=availability,
        variants=variants,
    )
    verified = verify_win_proof(proof, context)
    assert verified.parsed.start_fen == canonical
    assert verified.parsed.san_moves[:3] == ("Qh5", "Nf6", "Qxf7#")


def test_a_relay_opening_a_registered_variant_uses_its_ruleset(
    protocol_params: NetworkParams,
    protocol_accounts: Any,
    protocol_book: OpeningBook,
    protocol_beacon: Any,
    protocol_public_keys: dict[str, str],
) -> None:
    """The relay resolves a token to its ruleset instead of executing token code.

    A token name is not a registered ruleset, so the certificate builder has to
    look the token up and play it with the ruleset the registration named.
    """
    token = _token(opening_book=protocol_book.version)
    roster = {
        account.address: RosterEntry(
            address=account.address,
            max_games=3,
            variant=token.name,
        )
        for account in protocol_accounts.values()
    }
    engines = {
        account.address: f"mock-v1:{index:016d}"
        for index, account in enumerate(protocol_accounts.values(), start=1)
    }
    relay = Matchmaker(
        protocol_params,
        beacon=protocol_beacon,
        roster=roster,
        public_keys=protocol_public_keys,
        engines=engines,
        book=protocol_book,
        variants={token.name: token},
    )
    relay.require_witnesses = False
    views = relay.open_round(0)
    assert len(views) == 1
    certificate = views[0].certificate
    assert certificate.variant == token.name
    assert certificate.opening.variant == token.name
    assert certificate.opening.book_version == protocol_book.version


def test_a_fixed_start_token_falls_back_when_a_network_line_does_not_fit(
    protocol_params: NetworkParams,
    protocol_accounts: Any,
    protocol_book: OpeningBook,
    protocol_beacon: Any,
    protocol_public_keys: dict[str, str],
) -> None:
    """A network book line that is illegal for the token's ruleset is skipped.

    Horde starts with pawns already on e4 and has no knights, so a standard
    opening line cannot be the shared prefix. The relay must start from the
    Horde position with book version ``none`` rather than publish a certificate
    no verifier can replay.
    """
    token = VariantParams(
        name="token-0042",
        ticket="0042",
        rules="horde",
        ruleset="horde",
        asset=derive_token_asset_id("0042", 8, "horde"),
        symbol="HORDE",
        display_name="Horde Token",
        subsidy=TOKEN_SUBSIDY,
        min_plies=TOKEN_MIN_PLIES,
        opening_book=protocol_book.version,
    )
    roster = {
        account.address: RosterEntry(
            address=account.address,
            max_games=3,
            variant=token.name,
        )
        for account in protocol_accounts.values()
    }
    engines = {
        account.address: f"mock-v1:{index:016d}"
        for index, account in enumerate(protocol_accounts.values(), start=1)
    }
    relay = Matchmaker(
        protocol_params,
        beacon=protocol_beacon,
        roster=roster,
        public_keys=protocol_public_keys,
        engines=engines,
        book=protocol_book,
        variants={token.name: token},
    )
    relay.require_witnesses = False
    views = relay.open_round(0)
    assert len(views) == 1
    opening = views[0].certificate.opening
    assert opening.variant == token.name
    assert opening.book_version == "none"
    assert opening.line_id == 0
    assert opening.moves == ()
    assert opening.start_fen == ruleset_for("horde").normalise_start_fen(None)


def test_a_relay_store_remembers_a_registered_token(
    protocol_params: NetworkParams,
    protocol_accounts: Any,
    protocol_book: OpeningBook,
    protocol_beacon: Any,
    protocol_public_keys: dict[str, str],
    tmp_path: Path,
) -> None:
    """A restart must not forget the ruleset of an already-open session's token.

    Built-in variants come from the network parameters on every start; tokens do
    not, so the relay store carries them alongside its sessions.
    """
    token = _token(opening_book=protocol_book.version)
    roster = {
        account.address: RosterEntry(
            address=account.address,
            max_games=3,
            variant=token.name,
        )
        for account in protocol_accounts.values()
    }
    engines = {
        account.address: f"mock-v1:{index:016d}"
        for index, account in enumerate(protocol_accounts.values(), start=1)
    }
    store = tmp_path / "relay.json"
    relay = Matchmaker(
        protocol_params,
        beacon=protocol_beacon,
        roster=roster,
        public_keys=protocol_public_keys,
        engines=engines,
        book=protocol_book,
        store=store,
    )
    assert token.name not in relay.variants
    relay.set_variants({token.name: token})
    assert store.exists()

    reloaded = Matchmaker(
        protocol_params,
        beacon=protocol_beacon,
        roster=roster,
        public_keys=protocol_public_keys,
        engines=engines,
        book=protocol_book,
        store=store,
    )
    assert reloaded.variants[token.name] == token


def test_a_relay_store_cannot_shadow_a_built_in_variant(
    protocol_params: NetworkParams,
    protocol_accounts: Any,
    protocol_beacon: Any,
    protocol_public_keys: dict[str, str],
    tmp_path: Path,
) -> None:
    """A tampered store cannot replace the network's own variant parameters."""
    store = tmp_path / "relay.json"
    store.write_text(
        json.dumps(
            {
                "format": 2,
                "network": protocol_params.network_id,
                "variants": [protocol_params.variant("standard").model_dump(mode="json")],
                "sessions": [],
            }
        ),
        encoding="utf-8",
    )
    account = next(iter(protocol_accounts.values()))
    with pytest.raises(RelayError, match="cannot redefine built-in variant"):
        Matchmaker(
            protocol_params,
            beacon=protocol_beacon,
            roster={
                account.address: RosterEntry(
                    address=account.address,
                    max_games=1,
                    variant="standard",
                )
            },
            public_keys={account.address: protocol_public_keys[account.address]},
            engines={account.address: "mock-v1:0000000000000001"},
            store=store,
        )


@dataclass(frozen=True, slots=True)
class StagedToken:
    """A token registration and the mate-in-one proof that depends on it."""

    token: VariantParams
    asset: str
    proof: Any
    registration: Any
    pool: Mempool
    builder: BlockBuilder


def _stage_a_token_proof(live_chain: Any) -> StagedToken:
    """Stage a registration and its proof in one pool, as a body would carry them.

    A token reaches an epoch roster in the epoch after its registration, so the
    epoch record's roster is rewritten to the token here in order to exercise
    the body-ordering rule: the block's transaction creates the token before its
    proof is checked and its reward is validated. The synthetic part is the
    roster's history, not the ordering the tests assert.
    """
    chain = live_chain.chain
    record = chain.state.epochs[chain.state.current_epoch()]
    assert record is not None and record.beacon is not None
    token = _token(opening_book=chain.book.version)
    record.roster = {
        address: member.model_copy(update={"variant": token.name})
        for address, member in record.roster.items()
    }
    roster = {
        address: RosterEntry(
            address=address,
            max_games=member.max_games,
            variant=member.variant,
        )
        for address, member in record.roster.items()
    }
    accounts = live_chain.accounts
    proof = _registered_match(
        params=chain.params,
        accounts=accounts,
        book=chain.book,
        beacon=record.beacon,
        roster=roster,
        token=token,
    )
    by_address = {account.address: account for account in accounts.values()}
    winner = by_address[proof.winner]
    asset = token.asset
    assert asset is not None
    registration = WalletService(chain.params, chain.state).build_register_token(
        winner.keypair,
        name=token.name,
        ruleset="standard",
        symbol=token.symbol,
        display_name=token.display_name,
        subsidy=token.subsidy,
        decimals=token.decimals,
        min_plies=token.min_plies,
    )
    pool = Mempool(params=chain.params, tip_state=chain.state, book=chain.book)
    pool.add_transaction(registration)
    assert token.name in pool.projection.tokens
    # The proof sees the pending registration, exactly as the block will.
    pool.add_proof(proof)
    builder = BlockBuilder(
        params=chain.params,
        chain=chain,
        mempool=pool,
        keypair=winner.keypair,
    )
    return StagedToken(
        token=token,
        asset=asset,
        proof=proof,
        registration=registration,
        pool=pool,
        builder=builder,
    )


def test_a_token_proof_never_fills_the_quota(live_chain: Any) -> None:
    """A custom token's win is an unweighed extra: it cannot buy a block.

    The pool holds the registration and a mate-in-one proof of the token that
    depends on it. The builder settles the registration in a heartbeat block --
    no proofs, no subsidy -- and keeps the proof pending as an extra, because a
    block's quota is filled by standard-chess wins by the miner that seals it and
    nothing else. A mate-in-one token registered for one fee buys the chain
    nothing.
    """
    chain = live_chain.chain
    staged = _stage_a_token_proof(live_chain)
    token, asset, proof, registration = (
        staged.token,
        staged.asset,
        staged.proof,
        staged.registration,
    )

    block = staged.builder.build(timestamp=chain.state.timestamps[-1] + 1)

    assert block is not None
    assert block.transactions == (registration,)
    assert block.proofs == ()
    assert block.header.proofs_settled == 0
    coinbase = block.coinbase
    assert coinbase is not None
    # A heartbeat mints nothing: the coinbase carries only the registration's
    # fee (see make_coinbase, which omits an empty variant_rewards map).
    assert coinbase.payload.get("variant_rewards", {}) == {}
    minted_before = chain.state.minted

    chain.add_block(block)
    state = chain.state
    # The registration is ordinary consensus state: the token exists and its
    # games stay settlable.
    assert state.tokens[token.name].variant.asset == asset
    assert state.variant_for_asset(asset) == token
    assert state.minted - minted_before == registration.fee, "a heartbeat mints no subsidy"
    assert state.minted_assets.get(asset, 0) == 0
    assert proof.game_hash not in state.proofs
    assert state.miner_stats.get(proof.winner) is None
    # It is still pending, to ride along as an extra beside a later block's full
    # quota of weighed proofs -- and in no other way.
    assert proof.proof_id in staged.pool.proofs
    next_height = chain.height + 1
    assert staged.pool.select_proofs(proof.winner, 1, height=next_height) == []
    assert staged.pool.select_extras(1, height=next_height) == [proof]
    # Extras are chosen against the room the block has left: a proof that cannot
    # fit is passed over, so a stranger's 256 KiB PGN cannot oversize the block.
    assert staged.pool.select_extras(1, height=next_height, max_bytes=8) == []
    # One predicate answers the quota, the chain work and ``proofs_settled``: a
    # custom token's win is never weighed, whoever won it.
    assert weighed_proofs((proof,), proof.winner) == 0
    other = next(
        account.address
        for account in live_chain.accounts.values()
        if account.address != proof.winner
    )
    assert weighed_proofs((proof,), other) == 0


def test_a_block_of_token_proofs_alone_is_refused(live_chain: Any) -> None:
    """The heartbeat body with the token proof in it fails the quota check.

    Every block past the bootstrap window owes weighed proofs, and a custom
    token's proof cannot be one of them: a body whose only proof is a token's is
    refused as a proof-count failure rather than accepted as a cheap block.
    """
    chain = live_chain.chain
    staged = _stage_a_token_proof(live_chain)
    block = staged.builder.build(timestamp=chain.state.timestamps[-1] + 1)
    assert block is not None
    body = block.model_copy(update={"proofs": (staged.proof,)})

    with pytest.raises(BlockValidationError) as refused:
        connect_block(
            body,
            params=chain.params,
            parent_state=chain.state,
            parent_hash=chain.tip_hash,
            book=chain.book,
        )
    assert refused.value.reason is BlockFailure.PROOFS
    assert "0 weighed" in str(refused.value)
    # Nothing was applied: the registration is still pending work, not state.
    assert staged.token.name not in chain.state.tokens


def _proof_for(
    *,
    params: NetworkParams,
    keypairs: Any,
    book: OpeningBook,
    beacon: Any,
    matchup: Any,
    variant: VariantParams,
) -> Any:
    """Play a scholar's mate as ``variant`` in ``matchup`` and return its proof."""
    beacon_bytes = bytes.fromhex(beacon.hash)
    variants = {variant.name: variant}
    rules = ruleset_for(variant.ruleset or variant.name)
    opening = token_opening_ref(variant, beacon_bytes, matchup.match_id, rules=rules)
    if opening is None:
        line = book.select(beacon_bytes, matchup.match_id)
        opening = OpeningRef(
            book_version=line.book_version,
            line_id=line.line_id,
            hash=opening_hash(line.book_version, line.line_id, line.moves, variant=variant.name),
            moves=line.moves,
            variant=variant.name,
        )
    engines = {
        address: f"mock-v1:{index:016d}" for index, address in enumerate(sorted(keypairs), start=1)
    }
    certificate = create_certificate(
        matchup,
        opening,
        engine_white=engines[matchup.white],
        engine_black=engines[matchup.black],
        variants=variants,
    )
    certificate = sign_certificate(certificate, "white", keypairs[certificate.white])
    certificate = sign_certificate(certificate, "black", keypairs[certificate.black])
    board = board_for_variant(
        variant.ruleset or variant.name,
        certificate.opening.start_fen,
        token_start_fen=variant.start_fen,
    )
    for san in certificate.opening.moves:
        board.push(board.parse_san(san))
    for san in ("Qh5", "Nf6", "Qxf7#"):
        board.push(board.parse_san(san))
    pgn = render_transcript_pgn(
        certificate, board, result="1-0", termination="checkmate", variants=variants
    )
    parsed = validate_pgn(
        pgn,
        params=params,
        expected=expected_from_certificate(certificate),
        require_win=True,
        variants=variants,
    )
    result = create_result(certificate, parsed)
    for seat in ("white", "black"):
        result = sign_result(result, certificate, seat, keypairs[getattr(certificate, seat)])
    return build_win_proof(
        certificate, pgn, result.result_signatures, params=params, variants=variants
    )


@dataclass(frozen=True, slots=True)
class StagedVariants:
    """One standard and one custom-token win of one epoch, pending in one pool."""

    chain: Any
    token: VariantParams
    asset: str
    standard_proof: Any
    token_proof: Any
    registration: Any
    pool: Mempool
    sealer: Any


def _staged_variant_proofs(
    live_chain: Any, *, token_seeds: tuple[int, int] = (9, 10)
) -> StagedVariants:
    """Stage a standard pair and a token pair in one epoch, proofed and pooled.

    The epoch roster holds two standard seats and two seats of a custom token, so
    the epoch pairs once per variant. The token's registration is pending in the
    pool, so the proof is admitted against it exactly as its block will carry it.

    ``token_seeds`` picks the token seats' keys. Callers that care about address
    order -- the node's candidate loop does -- move them: seeds 9 and 10 sort
    between the two fixed standard seats, seeds 100 and 115 below both.
    """
    chain = live_chain.chain
    params = chain.params
    record = chain.state.epochs[chain.state.current_epoch()]
    assert record is not None and record.beacon is not None
    token = _token(opening_book=chain.book.version)
    accounts = live_chain.accounts

    # Two extra seats, funded only in the ledger's key ring: a token seat needs
    # no ZQWX to win a game, and this block's registration is paid by the sealer.
    standard_seats = [accounts[name].address for name in ("alice", "bob")]
    keypairs = {accounts[name].address: accounts[name].keypair for name in ("alice", "bob")}
    token_seats: list[str] = []
    for seed in token_seeds:
        keypair = hybrid_keypair_from_seed(bytes([seed]) * 32)
        address = encode_address(keypair.public_key_bytes, params)
        chain.state.ensure(address).public_key = keypair.public_key_hex
        keypairs[address] = keypair
        token_seats.append(address)
    assert len(token_seats) == 2
    variants_by_seat = {
        **{address: STANDARD_VARIANT for address in standard_seats},
        **{address: token.name for address in token_seats},
    }
    record.roster = {
        address: (
            record.roster[address].model_copy(update={"variant": variant})
            if address in record.roster
            else RosterMember(
                public_key=keypairs[address].public_key_hex,
                engine=f"mock-v1:{index:016d}",
                variant=variant,
                max_games=3,
            )
        )
        for index, (address, variant) in enumerate(variants_by_seat.items(), start=1)
    }
    record.quotas = {address: 3 for address in variants_by_seat}
    roster = {
        address: RosterEntry(address=address, max_games=3, variant=variant)
        for address, variant in variants_by_seat.items()
    }
    matchups = pair(
        list(roster.values()),
        bytes.fromhex(record.beacon.hash),
        network=params.network_id,
        epoch=record.beacon.epoch,
        round_number=0,
        rounds_per_epoch=params.rounds_per_epoch,
    )
    assert len(matchups) == 2, "one match per variant"
    by_variant = {matchup.variant: matchup for matchup in matchups}
    standard_proof = _proof_for(
        params=params,
        keypairs=keypairs,
        book=chain.book,
        beacon=record.beacon,
        matchup=by_variant[STANDARD_VARIANT],
        variant=params.standard_variant,
    )
    token_proof = _proof_for(
        params=params,
        keypairs=keypairs,
        book=chain.book,
        beacon=record.beacon,
        matchup=by_variant[token.name],
        variant=token,
    )
    assert standard_proof.winner != token_proof.winner
    asset = token.asset
    assert asset is not None

    sealer = keypairs[standard_proof.winner]
    registration = WalletService(params, chain.state).build_register_token(
        sealer,
        name=token.name,
        ruleset="standard",
        symbol=token.symbol,
        display_name=token.display_name,
        subsidy=token.subsidy,
        decimals=token.decimals,
        min_plies=token.min_plies,
    )
    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    pool.add_transaction(registration)
    pool.add_proof(token_proof)
    pool.add_proof(standard_proof)
    return StagedVariants(
        chain=chain,
        token=token,
        asset=asset,
        standard_proof=standard_proof,
        token_proof=token_proof,
        registration=registration,
        pool=pool,
        sealer=sealer,
    )


def test_a_token_proof_rides_as_an_extra_beside_a_weighed_proof(live_chain: Any) -> None:
    """A sealer carries a stranger's custom-token win, and both are paid.

    The epoch roster holds two standard seats and two seats of a custom token, so
    the epoch pairs once per variant. The sealer won the standard game and nothing
    else: the token's proof rides as an unweighed extra, the header counts one
    weighed proof, and the token's mint is divided between the sealer
    (``token_settlement_share_bps``) and the winner who actually won it. The
    winner's win is recorded as a win and carries no finality weight.
    """
    staged = _staged_variant_proofs(live_chain)
    chain = staged.chain
    params = chain.params
    asset = staged.asset
    standard_proof, token_proof = staged.standard_proof, staged.token_proof
    registration, pool = staged.registration, staged.pool

    builder = BlockBuilder(params=params, chain=chain, mempool=pool, keypair=staged.sealer)
    block = builder.build(timestamp=chain.state.timestamps[-1] + 1)

    assert block is not None
    assert block.transactions == (registration,)
    # Both proofs, in the one order a validator accepts: by proof_id, across the
    # weighed quota and the extra, whichever way their two ids happen to sort.
    assert [proof.proof_id for proof in block.proofs] == sorted(
        [standard_proof.proof_id, token_proof.proof_id]
    )
    assert {proof.proof_id for proof in block.proofs} == {
        standard_proof.proof_id,
        token_proof.proof_id,
    }
    assert block.header.proofs_settled == 1, "the extra is not weighed"
    coinbase = block.coinbase
    assert coinbase is not None
    assert coinbase.payload["variant_rewards"] == {asset: TOKEN_SUBSIDY}
    assert coinbase.payload["to"] == standard_proof.winner
    # One proof per opponent per body: an extra against a seat this block has
    # already beaten is passed over, so the sealer never assembles a pair the
    # validator would refuse.
    settle_height = chain.height + 1
    assert pool.select_extras(1, height=settle_height, opponents={token_proof.loser}) == []
    assert pool.select_extras(1, height=settle_height, opponents={standard_proof.loser}) == [
        token_proof
    ]

    minted_before = chain.state.minted
    chain.add_block(block)
    state = chain.state
    settlement = TOKEN_SUBSIDY * params.token_settlement_share_bps // 10_000
    assert 0 < settlement < TOKEN_SUBSIDY
    assert state.minted_assets[asset] == TOKEN_SUBSIDY
    assert state.account(standard_proof.winner).immature_assets[asset] == settlement
    assert state.account(token_proof.winner).immature_assets[asset] == TOKEN_SUBSIDY - settlement
    # Both proofs settled, and the record names the sealer that carried them.
    assert state.proofs[standard_proof.game_hash].miner == standard_proof.winner
    assert state.proofs[token_proof.game_hash].miner == standard_proof.winner
    # A token win counts as a win and nothing more: no finality weight.
    token_stats = state.miner_stats[token_proof.winner]
    assert (token_stats.wins, token_stats.token_wins) == (1, 1)
    sealer_stats = state.miner_stats[standard_proof.winner]
    assert (sealer_stats.wins, sealer_stats.token_wins) == (1, 0)
    # The native subsidy is the sealer's and it paid for the standard proof only.
    assert state.minted - minted_before == params.subsidy + registration.fee


def _node_address(params: NetworkParams) -> str:
    """The node's own address: a key that holds no seat in this epoch's roster."""
    return encode_address(hybrid_keypair_from_seed(bytes([5]) * 32).public_key_bytes, params)


def test_a_token_seat_never_pre_empts_the_weighed_block_a_pool_can_fill(
    live_chain: Any,
) -> None:
    """The node settles the weighed win, not the heartbeat a token seat offers.

    ``NodeMiner._candidates`` tries every pending proof's winner and then the
    node's own address, and ``mine_once`` stops at the first block the node
    adopts. A winner whose only pending proof is a custom token's can build
    nothing but a heartbeat -- always buildable while the pool holds a
    transaction -- so sorted by address alone it starved every weighed proof
    behind it: on the 2026-12-28 testnet one standard seat settled its own wins
    while a Chess960 seat's heartbeats pre-empted the other seat's wins until
    the pool climbed past thirty proofs, the oldest due to expire at height 177.
    The token seats here are seeded to sort below the standard ones, which is
    that same order.
    """
    staged = _staged_variant_proofs(live_chain, token_seeds=(100, 115))
    chain = staged.chain
    standard_proof, token_proof = staged.standard_proof, staged.token_proof
    # The order the address sort alone would have produced: the token's winner
    # first, and its candidate builds a heartbeat.
    assert token_proof.winner < standard_proof.winner

    service = NodeService(params=chain.params, chain=chain, mempool=staged.pool)
    miner = NodeMiner(service, _node_address(chain.params))
    settle_height = chain.height + 1
    assert miner._candidates(settle_height) == (
        standard_proof.winner,
        token_proof.winner,
        miner.address,
    )
    block = miner.mine_once()
    assert block is not None
    assert block.header.miner == standard_proof.winner
    assert block.header.proofs_settled == 1
    assert [proof.proof_id for proof in block.proofs] == sorted(
        [standard_proof.proof_id, token_proof.proof_id]
    )
    assert service.height == settle_height, "the weighed block was this poll's block"
    assert not service.mempool.proofs, "the weighed win and the token extra both settled"
    service.close()
