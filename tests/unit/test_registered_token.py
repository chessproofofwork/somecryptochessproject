"""Chain-registered variants settle proofs and mint their own token.

A registration is ordinary consensus state: a certificate, a PGN and a win
proof for a token that did not exist at the parent tip must verify exactly like
a built-in variant's, and a block may carry the registration and the proof that
depends on it in the same body.

What a token's proofs cannot do, from ``token_isolation_height``, is buy the
network anything: no quota slot, no chain work, no subsidy, no finality weight
(see :meth:`sccp.chain.state.State.is_network_variant`).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from tests.support import default_params

from sccp.chain.block import BlockFailure, connect_block, qualifying_proofs
from sccp.chain.mempool import Mempool
from sccp.chain.tx import txid
from sccp.chess.openings import OpeningBook
from sccp.chess.pgn import validate_pgn
from sccp.chess.rulesets import ruleset_for
from sccp.chess.variants import board_for_variant
from sccp.config import NetworkParams, VariantParams, derive_token_asset_id, derive_variant_asset_id
from sccp.errors import BlockValidationError, ProofVerificationError, RelayError
from sccp.miner.block_builder import BlockBuilder
from sccp.miner.matchmaker import Matchmaker
from sccp.protocol.models import OpeningRef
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
from sccp.wallet.service import WalletService

TOKEN = "dragonchess"
SYMBOL = "DRG"
DISPLAY_NAME = "Dragon Chess"
TOKEN_MIN_PLIES = 4
TOKEN_SUBSIDY = 40

#: The rule set of a chain whose token-isolation upgrade is still ahead of it.
#: Every block below ``token_isolation_height`` was built and validated under
#: the pre-isolation rule, where a token's proofs filled quota slots; pinning
#: the height above anything these tests reach is how that history replays.
PRE_ISOLATION = default_params().model_copy(update={"token_isolation_height": 10**6})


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


@pytest.mark.parametrize("protocol_params", [PRE_ISOLATION], indirect=True)
def test_a_registration_and_its_proof_settle_in_the_same_block(
    live_chain: Any,
) -> None:
    """A chain whose upgrade is still ahead of the block: the old rule replays.

    ``PRE_ISOLATION`` pins ``token_isolation_height`` above every height this
    test reaches, which is what a running chain's own history looks like: every
    block below the upgrade height was built and validated with a token's proofs
    filling quota slots.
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
    assert block.proofs == (proof,)
    assert block.header.proofs_settled == 1
    coinbase = block.coinbase
    assert coinbase is not None
    assert coinbase.payload["variant_rewards"] == {asset: TOKEN_SUBSIDY}
    assert coinbase.payload["to"] == proof.winner

    # Dropping the registration invalidates the proof that depended on it, so a
    # later block can never be offered a proof the chain could not settle.
    staged.pool.remove_transaction(txid(registration))
    assert not staged.pool.proofs

    chain.add_block(block)
    state = chain.state
    assert state.tokens[token.name].variant.asset == asset
    assert state.variant(token.name).min_plies == TOKEN_MIN_PLIES
    assert state.variant_for_asset(asset) == token
    assert state.minted_assets[asset] == TOKEN_SUBSIDY
    assert state.account(proof.winner).immature_assets[asset] == TOKEN_SUBSIDY


@pytest.mark.parametrize("protocol_params", [PRE_ISOLATION], indirect=True)
def test_the_upgrade_height_rejects_the_body_it_inherited(live_chain: Any) -> None:
    """The activation height is a rule change, not a re-reading of the past.

    The body built for the chain below the upgrade settles a token's proof as
    its whole quota, which is exactly what that chain's rule says it is. The
    same body offered to a node that has activated isolation is refused: the
    token proof fills no slot and the header's ``proofs_settled`` overstates
    what the block settled. Nothing is retroactive -- the history below the
    height replays as validated, from it the rule is different.
    """
    chain = live_chain.chain
    staged = _stage_a_token_proof(live_chain)
    block = staged.builder.build(timestamp=chain.state.timestamps[-1] + 1)
    assert block is not None
    assert len(block.proofs) == 1 and block.header.proofs_settled == 1

    with pytest.raises(BlockValidationError) as refused:
        connect_block(
            block,
            params=default_params(),
            parent_state=chain.state,
            parent_hash=chain.tip_hash,
            book=chain.book,
        )
    assert refused.value.reason is BlockFailure.PROOFS
    assert "0 of the network's own variants" in str(refused.value)


def test_an_isolated_chain_will_not_fill_its_quota_with_a_token(
    live_chain: Any,
) -> None:
    """From ``token_isolation_height`` the same body is only a heartbeat.

    Devnet isolates from genesis, so the registration and the proof that depends
    on it cannot be settled together: the token is registered, the proof is not
    settled, no quota slot was filled, no subsidy was minted and no chain work
    credited. A mate-in-one token registered for one fee buys the chain nothing.
    """
    chain = live_chain.chain
    assert chain.params.token_isolation_active(chain.height + 1)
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
    # games stay settlable. Only the proof's *value* to the network is gone.
    assert state.tokens[token.name].variant.asset == asset
    assert state.variant_for_asset(asset) == token
    assert not state.is_network_variant(token.name)
    assert state.minted - minted_before == registration.fee, "a heartbeat mints no subsidy"
    assert state.minted_assets.get(asset, 0) == 0
    assert proof.game_hash not in state.proofs
    assert state.miner_stats.get(proof.winner) is None
    # It is still pending, to ride along as an extra beside a later block's full
    # quota of the network's own proofs -- and in no other way.
    assert proof.proof_id in staged.pool.proofs
    next_height = chain.height + 1
    quota_half = staged.pool.select_proofs(
        proof.winner, 1, height=next_height, network_variants=True
    )
    extra_half = staged.pool.select_proofs(
        proof.winner, 1, height=next_height, network_variants=False
    )
    assert quota_half == []
    assert extra_half == [proof]
    # One predicate answers the quota, the chain work and ``proofs_settled``: the
    # same proof is a qualifying proof below the upgrade height and none above it.
    assert qualifying_proofs(state, chain.params, (proof,), next_height) == 0
    assert qualifying_proofs(state, PRE_ISOLATION, (proof,), next_height) == 1
