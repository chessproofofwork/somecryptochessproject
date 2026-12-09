"""The light client: headers verified from genesis, then proofs against them.

Two layers are tested separately, because they fail for different reasons and a
failure should name which one it was. :class:`HeaderChain` is exercised against
headers a test hands it -- one refusal per reason in
:class:`~sccp.light.failures.LightFailure` -- with no node involved at all.
:class:`LightClient` is then exercised end to end against a real node in the
same process (``client_for``), including a node that lies: every answer it gives
is passed through a rewrite, so "the client recomputes it" is tested by breaking
the answer rather than by reading the code.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest
from tests.support import default_params

from sccp.chain.block import HEADER_VERSION, block_hash
from sccp.chain.chain import Chain, StoredBlock
from sccp.chain.difficulty import (
    initial_difficulty,
    next_difficulty,
    recent_timestamp_window,
    seal_valid,
)
from sccp.chain.genesis import faucet_keypair
from sccp.chain.mempool import Mempool
from sccp.chain.state import ZERO_HASH, epoch_of
from sccp.chain.state_tree import PATH_BITS
from sccp.chain.tx import txid
from sccp.config import DEVNET, MAINNET
from sccp.crypto.address import encode_address
from sccp.crypto.pq import hybrid_keypair_from_seed
from sccp.errors import LightClientError
from sccp.light import HeaderChain, HttpLightTransport, LightClient, LightFailure, LightTransport
from sccp.light.proofs import state_proof_from, verify_state_proof
from sccp.node.app import create_app
from sccp.node.service import NodeService
from sccp.protocol.models import Block, BlockHeader, FinalityAttestation, FinalitySet
from sccp.serialization import merkle_leaf
from sccp.transport import client_for
from sccp.wallet.service import WalletService

FAUCET = faucet_keypair("devnet")
FAUCET_ADDRESS = encode_address(FAUCET.public_key_bytes, DEVNET)
MINER = hybrid_keypair_from_seed(bytes([9]) * 32)
STRANGER = hybrid_keypair_from_seed(bytes([7]) * 32)
STRANGER_ADDRESS = encode_address(STRANGER.public_key_bytes, DEVNET)


def _stored(chain: Chain, height: int) -> StoredBlock:
    """The stored block at ``height`` on ``chain``'s adopted branch."""
    return next(entry for entry in chain.main_chain() if entry.height == height)


def test_importing_the_light_client_does_not_import_the_server() -> None:
    """``import sccp.light`` must not load ``sccp.node`` or its FastAPI tree (D-08).

    The client needs one URL rule, and while that rule lived in
    :mod:`sccp.node.p2p` importing the client imported the whole server --
    FastAPI, Starlette, the node service -- so a wallet or an explorer backend
    paid a server's import cost to verify a proof. The rule moved to
    :mod:`sccp.peer_url`; this keeps it out of the client (audit D-08).
    """
    probe = (
        "import sys, sccp.light; "
        "print(int('fastapi' in sys.modules), int('sccp.node' in sys.modules))"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    assert result.stdout.split() == ["0", "0"], result.stdout + result.stderr


@dataclass(slots=True)
class Rewrite:
    """A transport that answers like a real node but with one field rewritten.

    ``rewrite`` gets the route name and the JSON document the node would have
    sent, and may return anything that still parses: the point of the tests that
    use it is that a *plausible* answer is still refused.
    """

    inner: LightTransport
    fields: Callable[[str, dict[str, Any]], dict[str, Any]]
    calls: list[str] = field(default_factory=list)

    def headers(self, *, from_height: int, limit: int) -> Mapping[str, object]:
        self.calls.append(f"headers:{from_height}")
        return self._rewrite("headers", self.inner.headers(from_height=from_height, limit=limit))

    def state_proof(self, key: str) -> Mapping[str, object]:
        self.calls.append(f"state:{key}")
        return self._rewrite("state", self.inner.state_proof(key))

    def body_proof(self, txid: str) -> Mapping[str, object]:
        self.calls.append(f"body:{txid}")
        return self._rewrite("body", self.inner.body_proof(txid))

    def _rewrite(self, route: str, document: Mapping[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = dict(document)
        if route == "headers":
            payload["headers"] = list(document["headers"])  # a page of headers
        if route == "body":
            payload["path"] = list(document["path"])  # sibling digests, leaf first
        return self.fields(route, payload)


@contextmanager
def _light(
    service: NodeService,
    *,
    page: int = 500,
    rewrite: Callable[[str, dict[str, object]], dict[str, object]] | None = None,
) -> Iterator[tuple[LightClient, Rewrite]]:
    """A light client talking to ``service`` in the same process."""
    with client_for(create_app(service)) as http:
        wire = Rewrite(HttpLightTransport("http://inproc", client=http), rewrite or _same)
        yield LightClient(params=service.params, transport=wire, page=page), wire


def _same(route: str, document: dict[str, object]) -> dict[str, object]:
    """The identity rewrite: a node that answers honestly."""
    return document


def _node(chain: Chain | None = None) -> NodeService:
    """A node over the pinned devnet genesis, or over ``chain`` when given."""
    if chain is None:
        return NodeService.open(DEVNET)
    return NodeService(
        params=chain.params,
        chain=chain,
        mempool=Mempool(params=chain.params, tip_state=chain.state, book=chain.book),
    )


def _reason(error: pytest.ExceptionInfo[LightClientError]) -> LightFailure:
    """The stable code a refusal carries."""
    return error.value.reason


class _Unused:
    """A transport that must never be asked anything."""

    def headers(self, *, from_height: int, limit: int) -> Mapping[str, object]:
        raise AssertionError("the client asked for headers it should not have")

    def state_proof(self, key: str) -> Mapping[str, object]:
        raise AssertionError("the client asked for a state proof it should not have")

    def body_proof(self, txid: str) -> Mapping[str, object]:
        raise AssertionError("the client asked for a body proof it should not have")


def _header(chain: Chain, height: int) -> BlockHeader:
    """The header at ``height`` on ``chain``'s adopted branch."""
    return _stored(chain, height).block.header


@pytest.fixture()
def mined(devnet_chain: Chain, mine_block: Callable[..., Any]) -> Chain:
    """The devnet chain with two blocks mined on it (heights 1 and 2)."""
    mine_block(devnet_chain, MINER)
    mine_block(devnet_chain, MINER)
    return devnet_chain


def test_header_chain_accepts_the_pinned_genesis(devnet_chain: Chain) -> None:
    chain = HeaderChain(params=default_params())
    header = chain.add(_header(devnet_chain, 0))
    assert header.block_hash == devnet_chain.genesis_hash
    assert (chain.height, len(chain)) == (0, 1)
    assert header.state_root == devnet_chain.state.state_root()


def test_the_genesis_hash_is_the_only_thing_taken_on_faith() -> None:
    """A height-0 header that is not the pinned block is refused, not adopted."""
    from tests.support import GENESIS_DIR, load_test_genesis

    block, _state = load_test_genesis(GENESIS_DIR / "devnet.json", DEVNET)
    forged = block.header.model_copy(update={"state_root": "11" * 32})
    with pytest.raises(LightClientError) as caught:
        HeaderChain(params=DEVNET).add(forged)
    assert _reason(caught) is LightFailure.GENESIS


def test_a_header_from_another_network_is_refused(devnet_chain: Chain) -> None:
    foreign = _header(devnet_chain, 0).model_copy(update={"network": "testnet"})
    with pytest.raises(LightClientError) as caught:
        HeaderChain(params=default_params()).add(foreign)
    assert _reason(caught) is LightFailure.NETWORK


def test_an_unknown_header_version_is_refused(devnet_chain: Chain) -> None:
    future = _header(devnet_chain, 0).model_copy(update={"version": HEADER_VERSION + 1})
    with pytest.raises(LightClientError) as caught:
        HeaderChain(params=default_params()).add(future)
    assert _reason(caught) is LightFailure.VERSION


def test_a_header_that_skips_a_height_is_refused(mined: Chain) -> None:
    chain = HeaderChain(params=default_params())
    chain.add(_header(mined, 0))
    with pytest.raises(LightClientError) as caught:
        chain.add(_header(mined, 2))
    assert _reason(caught) is LightFailure.HEIGHT
    assert chain.height == 0


def test_a_header_that_names_the_wrong_parent_is_refused(mined: Chain) -> None:
    """A reorg cannot be expressed: the parent must be the header just verified."""
    chain = HeaderChain(params=default_params())
    chain.add(_header(mined, 0))
    spliced = _header(mined, 1).model_copy(update={"prev_hash": "22" * 32})
    with pytest.raises(LightClientError) as caught:
        chain.add(spliced)
    assert _reason(caught) is LightFailure.LINK


def test_a_header_in_the_wrong_epoch_is_refused(mined: Chain) -> None:
    chain = HeaderChain(params=default_params())
    chain.add(_header(mined, 0))
    wrong = _header(mined, 1).model_copy(update={"epoch": epoch_of(1, DEVNET) + 1})
    with pytest.raises(LightClientError) as caught:
        chain.add(wrong)
    assert _reason(caught) is LightFailure.EPOCH


def test_a_timestamp_the_median_time_past_forbids_is_refused(mined: Chain) -> None:
    chain = HeaderChain(params=default_params())
    genesis = chain.add(_header(mined, 0))
    stale = _header(mined, 1).model_copy(update={"timestamp": genesis.timestamp})
    with pytest.raises(LightClientError) as caught:
        chain.add(stale)
    assert _reason(caught) is LightFailure.TIMESTAMP


def test_a_difficulty_the_schedule_did_not_authorise_is_refused(mined: Chain) -> None:
    """The retarget is replayed from this client's own headers, not taken on faith."""
    chain = HeaderChain(params=default_params())
    genesis = chain.add(_header(mined, 0))
    inflated = _header(mined, 1).model_copy(update={"wins_required": genesis.wins_required + 1})
    with pytest.raises(LightClientError) as caught:
        chain.add(inflated)
    assert _reason(caught) is LightFailure.DIFFICULTY


def test_finality_that_contradicts_the_clients_own_headers_is_refused(mined: Chain) -> None:
    """A set naming a block this client did not verify is a rewrite, not finality."""
    chain = HeaderChain(params=default_params())
    chain.add(_header(mined, 0))
    chain.add(_header(mined, 1))
    forged = FinalitySet(
        height=0,
        block_hash="33" * 32,
        attestations=(
            FinalityAttestation(
                network="devnet",
                height=0,
                block_hash="33" * 32,
                signer=STRANGER_ADDRESS,
                signature="00" * 3374,
            ),
        ),
    )
    lying = _header(mined, 2).model_copy(update={"finality": forged})
    with pytest.raises(LightClientError) as caught:
        chain.add(lying)
    assert _reason(caught) is LightFailure.FINALITY
    assert chain.attested_height == 0


def test_a_seal_is_accepted_only_if_the_hash_meets_its_target(devnet_chain: Chain) -> None:
    """Devnet seals are free (0 bits), so the seal rule needs a synthetic pair.

    Both headers declare the same target, so the retarget replay agrees with
    them; the only thing separating the accepted header from the refused one is
    whether the hash this client computes itself falls under that target.
    """
    seal_bits = 12
    params = DEVNET.model_copy(update={"genesis_hash": None})
    genesis = _header(devnet_chain, 0).model_copy(update={"seal_bits": seal_bits})
    base = genesis.model_copy(
        update={
            "height": 1,
            "epoch": epoch_of(1, DEVNET),
            "prev_hash": block_hash(genesis),
            "timestamp": genesis.timestamp + 1,
        }
    )
    good = base
    for nonce in range(1 << 20):
        good = base.model_copy(update={"seal_nonce": nonce})
        if seal_valid(block_hash(good), seal_bits):
            break
    else:  # pragma: no cover - 2 ** 20 nonces always find one
        pytest.fail(f"no nonce met the {seal_bits}-bit target")

    accepted = HeaderChain(params=params)
    accepted.add(genesis)
    assert accepted.add(good).block_hash == block_hash(good)

    refused = HeaderChain(params=params)
    refused.add(genesis)
    bad = base.model_copy(update={"seal_nonce": (good.seal_nonce + 1) % (1 << 20)})
    assert not seal_valid(block_hash(bad), seal_bits)
    with pytest.raises(LightClientError) as caught:
        refused.add(bad)
    assert _reason(caught) is LightFailure.SEAL
    assert refused.height == 0


def _sealed(header: BlockHeader) -> BlockHeader:
    """The same header with the lowest nonce that meets its own seal target."""
    for nonce in range(1 << 20):
        candidate = header.model_copy(update={"seal_nonce": nonce})
        if seal_valid(block_hash(candidate), header.seal_bits):
            return candidate
    raise AssertionError("no nonce met the seal target")  # pragma: no cover


def test_mainnet_retargets_and_a_light_client_replays_it() -> None:
    """The ledger's window and a client's window are the same size (audit H-01).

    Mainnet retargets every 40 blocks, so its schedule needs 40 timestamps. The
    ledger used to keep 11 -- the median-time-past window -- and hand
    ``next_difficulty`` a list too short to retarget, which it silently ignored:
    the node's difficulty froze while a light client, keeping its own 40, moved
    at height 40 and refused the node's next header. This replays the difficulty
    a node now derives, block by block, into a :class:`HeaderChain` and asserts
    the client accepts every header through the first five mainnet retargets.
    """
    params = MAINNET.model_copy(update={"genesis_hash": None, "seal_bits": 0})
    miner = encode_address(MINER.public_key_bytes, MAINNET)
    chain = HeaderChain(params=params)
    keep = recent_timestamp_window(params)
    timestamps: list[int] = []
    proof_counts: list[int] = []
    parent_hash = ZERO_HASH
    difficulty = initial_difficulty(params)
    stamp = 1_700_000_000
    for height in range(0, 201):
        if height:
            stamp += 1
            difficulty = next_difficulty(
                params,
                difficulty,
                height=height,
                timestamps=timestamps,
                proof_counts=proof_counts,
            )
        # A healthy chain fills every block's proof quota, so the proof-starvation
        # branch never fires here and only the spacing retarget moves the schedule.
        settled = difficulty.wins_required
        header = BlockHeader(
            version=HEADER_VERSION,
            network=params.network_id,
            height=height,
            prev_hash=parent_hash,
            merkle_root=ZERO_HASH,
            state_root=ZERO_HASH,
            roster_root=ZERO_HASH,
            timestamp=stamp,
            epoch=epoch_of(height, params),
            beacon_hash=ZERO_HASH,
            wins_required=difficulty.wins_required,
            seal_bits=difficulty.seal_bits,
            seal_nonce=0,
            proofs_settled=settled,
            miner=miner,
        )
        sealed = _sealed(header)
        chain.add(sealed)
        parent_hash = block_hash(sealed)
        timestamps = [*timestamps, stamp][-keep:]
        proof_counts = [*proof_counts, settled][-keep:]

    assert chain.height == 200
    assert chain.tip.seal_bits > initial_difficulty(params).seal_bits, "no retarget happened"
    assert chain.tip.wins_required > MAINNET.wins_required, "k never moved"


# --- the client against a live node -------------------------------------------


def test_a_light_client_syncs_a_live_node(mined: Chain) -> None:
    """Paging, one header at a time, ends at the node's own tip."""
    service = _node(mined)
    try:
        with _light(service, page=1) as (client, _wire):
            client.sync()
            assert client.chain.height == 2
            assert client.chain.tip.block_hash == service.chain.tip.block_hash
            assert client.chain.tip.state_root == _header(mined, 2).state_root
            heights = [client.chain.header_at(0), client.chain.header_at(2)]
            assert [header.height if header else None for header in heights] == [0, 2]
            # One page per header; the last page already passes the tip.
            assert _wire.calls == ["headers:0", "headers:1", "headers:2"]
    finally:
        service.close()


def test_sync_stops_at_the_first_header_it_cannot_verify(mined: Chain) -> None:
    """A bad header costs the client that page, not the pages already verified."""
    service = _node(mined)
    genesis_stamp = _header(mined, 0).timestamp

    def stale_at_two(route: str, document: dict[str, object]) -> dict[str, object]:
        if route != "headers":
            return document
        headers = document["headers"]
        assert isinstance(headers, list)
        for header in headers:
            if header["height"] == 2:
                header["timestamp"] = genesis_stamp
        return document

    try:
        with client_for(create_app(service)) as http:
            honest = Rewrite(HttpLightTransport("http://inproc", client=http), _same)
            client = LightClient(
                params=service.params, transport=Rewrite(honest, stale_at_two), page=1
            )
            with pytest.raises(LightClientError) as caught:
                client.sync()
            assert _reason(caught) is LightFailure.TIMESTAMP
            assert client.chain.height == 1

            # The same client, pointed at an honest node, resumes where it stopped.
            client.transport = honest
            client.sync()
            assert client.chain.height == 2
    finally:
        service.close()


def test_a_node_that_switches_branch_mid_sync_is_refused(mined: Chain) -> None:
    """A self-consistent forged header is accepted; the next link exposes it.

    This is the limit a header chain has: it cannot tell a rewritten
    ``state_root`` from a real one, because nothing in a header commits to the
    ledger except that root. What it *can* do is refuse to build on a story the
    node then changes, which is what this asserts -- the client holds the fork
    it was given and then stops, rather than following the switch.
    """
    service = _node(mined)

    def fork_at_one(route: str, document: dict[str, object]) -> dict[str, object]:
        if route != "headers":
            return document
        headers = document["headers"]
        assert isinstance(headers, list)
        for header in headers:
            if header["height"] == 1:
                header["state_root"] = "44" * 32
        return document

    try:
        with _light(service, page=1, rewrite=fork_at_one) as (client, _wire):
            with pytest.raises(LightClientError) as caught:
                client.sync()
            assert _reason(caught) is LightFailure.LINK
            assert client.chain.height == 1
    finally:
        service.close()


def test_sync_reports_a_node_that_claims_a_height_it_will_not_serve(mined: Chain) -> None:
    service = _node(mined)

    def nothing_from_two(route: str, document: dict[str, object]) -> dict[str, object]:
        if route == "headers" and document["headers"]:
            headers = document["headers"]
            assert isinstance(headers, list)
            if headers[0]["height"] == 2:
                document["headers"] = []
        return document

    try:
        with _light(service, page=1, rewrite=nothing_from_two) as (client, _wire):
            with pytest.raises(LightClientError) as caught:
                client.sync()
            assert _reason(caught) is LightFailure.INCOMPLETE
            assert client.chain.height == 1
    finally:
        service.close()


def test_sync_gives_up_after_the_page_budget(mined: Chain) -> None:
    """A node that never catches up costs a bounded number of requests."""
    service = _node(mined)
    try:
        with _light(service, page=1) as (client, _wire):
            with pytest.raises(LightClientError) as caught:
                client.sync(max_pages=2)
            assert _reason(caught) is LightFailure.INCOMPLETE
            assert client.chain.height == 1
    finally:
        service.close()


def test_a_page_must_ask_for_at_least_one_header() -> None:
    """A page size of zero is refused when the client is built, not per request."""
    with pytest.raises(LightClientError) as caught:
        LightClient(params=default_params(), transport=_Unused(), page=0)
    assert _reason(caught) is LightFailure.TRANSPORT


def test_a_node_on_another_network_is_refused(mined: Chain) -> None:
    service = _node(mined)

    def foreign(route: str, document: dict[str, object]) -> dict[str, object]:
        if route == "headers":
            document["network"] = "testnet"
        return document

    try:
        with _light(service, page=1, rewrite=foreign) as (client, _wire):
            with pytest.raises(LightClientError) as caught:
                client.sync()
            assert _reason(caught) is LightFailure.NETWORK
            assert len(client.chain) == 0
    finally:
        service.close()


# --- state proofs -------------------------------------------------------------


def test_the_account_proof_verifies_the_faucet_balance() -> None:
    service = _node()
    expected = service.account(FAUCET_ADDRESS)
    try:
        with _light(service) as (client, _wire):
            client.sync()
            value = client.account(FAUCET_ADDRESS)
    finally:
        service.close()
    assert isinstance(value, dict)
    assert value["balance"] == expected.balance > 0
    assert value["public_key"] == FAUCET.public_key_hex


def test_the_account_proof_proves_an_address_is_absent() -> None:
    """An absent key is a proof, not a missing answer."""
    service = _node()
    try:
        with _light(service) as (client, _wire):
            client.sync()
            assert client.account(STRANGER_ADDRESS) is None
    finally:
        service.close()


def test_a_forged_balance_is_refused() -> None:
    """The value travels as JSON; the bytes the tree committed to are re-hashed."""
    service = _node()

    def richer(route: str, document: dict[str, Any]) -> dict[str, Any]:
        if route == "state" and isinstance(document.get("value"), dict):
            value: dict[str, Any] = dict(document["value"])
            value["balance"] = int(value["balance"]) + 1
            document["value"] = value
        return document

    try:
        with _light(service, rewrite=richer) as (client, _wire):
            client.sync()
            with pytest.raises(LightClientError) as caught:
                client.account(FAUCET_ADDRESS)
            assert _reason(caught) is LightFailure.PROOF
    finally:
        service.close()


def test_a_proof_about_another_block_is_refused() -> None:
    """The height and the block hash must be the client's own verified header."""
    service = _node()

    def elsewhere(route: str, document: dict[str, object]) -> dict[str, object]:
        if route == "state":
            document["block_hash"] = "55" * 32
        return document

    try:
        with _light(service, rewrite=elsewhere) as (client, _wire):
            client.sync()
            with pytest.raises(LightClientError) as caught:
                client.account(FAUCET_ADDRESS)
            assert _reason(caught) is LightFailure.PROOF
    finally:
        service.close()


def test_a_proof_above_the_verified_height_is_refused(mined: Chain) -> None:
    service = _node(mined)
    try:
        with _light(service) as (client, _wire):
            client.sync()
            client.chain = HeaderChain(params=default_params())
            client.chain.add(_header(mined, 0))
            with pytest.raises(LightClientError) as caught:
                client.account(FAUCET_ADDRESS)
            assert _reason(caught) is LightFailure.INCOMPLETE
    finally:
        service.close()


def test_a_key_that_is_not_an_address_on_this_network_is_refused(mined: Chain) -> None:
    """``account`` only accepts keys this network could actually hold.

    The check is the shape and the prefix, not a second network's answer: devnet
    and testnet share an HRP, so a caller that means "testnet" must open a
    testnet client rather than be told apart here.
    """
    service = _node(mined)
    try:
        with _light(service) as (client, _wire):
            client.sync()
            for key in ("sccpt1nope", "", "not-an-address"):
                with pytest.raises(LightClientError) as caught:
                    client.account(key)
                assert _reason(caught) is LightFailure.NETWORK
    finally:
        service.close()


def test_a_proof_step_that_leaves_no_bit_to_turn_on_is_refused(mined: Chain) -> None:
    """An over-long prefix is a refusal, never a crash (audit M-02).

    A step's branch sits at ``depth + nbits`` and the walk still needs the one
    bit that turns, so a single step may skip at most ``PATH_BITS - 1`` bits and
    two steps may not add up to the whole path. The wire model refuses the first
    at parse time; the trie verifier refuses the running total, which the model
    cannot see.
    """
    service = _node(mined)
    try:
        with _light(service) as (client, _wire):
            client.sync()
            document = dict(client.transport.state_proof(FAUCET_ADDRESS))
            malformed = dict(document)
            malformed["steps"] = [{"nbits": PATH_BITS, "sibling": "00" * 32}]
            with pytest.raises(LightClientError) as caught:
                state_proof_from(malformed)
            assert _reason(caught) is LightFailure.TRANSPORT

            overflow = dict(document)
            overflow["steps"] = [
                {"nbits": PATH_BITS - 1, "sibling": "00" * 32},
                {"nbits": 1, "sibling": "00" * 32},
            ]
            proof = state_proof_from(overflow)
            with pytest.raises(LightClientError) as caught:
                verify_state_proof(proof, state_root=client.chain.tip.state_root)
            assert _reason(caught) is LightFailure.PROOF
    finally:
        service.close()


# --- body proofs --------------------------------------------------------------


def _body_of(block: Block) -> list[str]:
    """The body items of a block, in the order ``merkle_root`` commits to."""
    items = [] if block.coinbase is None else [txid(block.coinbase)]
    items.extend(txid(transaction) for transaction in block.transactions)
    return items


def test_a_body_proof_places_a_transfer_in_its_block(
    devnet_chain: Chain, mine_block: Callable[..., Any]
) -> None:
    """A three-item body: two transfers and a coinbase, one node promoted."""
    pool = Mempool(params=DEVNET, tip_state=devnet_chain.state, book=devnet_chain.book)
    wallet = WalletService(DEVNET, pool.projection)
    first = wallet.build_transfer(FAUCET, STRANGER_ADDRESS, 1_000_000)
    pool.add_transaction(first)
    second = wallet.build_transfer(FAUCET, STRANGER_ADDRESS, 2_000_000)
    pool.add_transaction(second)
    block = mine_block(devnet_chain, MINER, mempool=pool)
    items = _body_of(block)
    assert len(items) == 3

    service = _node(devnet_chain)
    try:
        with _light(service) as (client, _wire):
            client.sync()
            tip = client.chain.tip.block_hash
            proofs = {digest: client.transaction(digest) for digest in items}
    finally:
        service.close()

    assert [proof.index for proof in proofs.values()] == [0, 1, 2]
    assert {proof.count for proof in proofs.values()} == {3}
    assert {proof.height for proof in proofs.values()} == {1}
    assert {proof.block_hash for proof in proofs.values()} == {tip}
    # The odd body is promoted, not duplicated: the last item has no sibling.
    assert proofs[items[2]].path[0] is None
    assert proofs[items[0]].path[0] == merkle_leaf("1", items[1]).hex()
    # Both transfers are index 1 or 2, whichever order the mempool built them.
    assert {proofs[txid(first)].index, proofs[txid(second)].index} == {1, 2}


def test_a_rewritten_body_is_refused(devnet_chain: Chain, mine_block: Callable[..., Any]) -> None:
    """A body size the root does not imply gives a path that cannot fold to it."""
    block = mine_block(devnet_chain, MINER)
    coinbase = _body_of(block)[0]
    service = _node(devnet_chain)

    def longer(route: str, document: dict[str, Any]) -> dict[str, Any]:
        if route == "body":
            document["count"] = int(document["count"]) + 1
        return document

    try:
        with _light(service, rewrite=longer) as (client, _wire):
            client.sync()
            with pytest.raises(LightClientError) as caught:
                client.transaction(coinbase)
            assert _reason(caught) is LightFailure.PROOF
    finally:
        service.close()


def test_an_unknown_body_id_is_not_found() -> None:
    """A mempool-only or unknown id is a 404, and the client says so."""
    service = _node()
    try:
        with _light(service) as (client, _wire):
            client.sync()
            with pytest.raises(LightClientError) as caught:
                client.transaction("00" * 32)
            assert _reason(caught) is LightFailure.TRANSPORT
    finally:
        service.close()


# --- the HTTP transport -------------------------------------------------------


class _Answer:
    """The one response shape :meth:`HttpLightTransport._get_json` reads."""

    def __init__(self, payload: object) -> None:
        self.payload = payload

    def raise_for_status(self) -> None:
        """Nothing failed: the recorder has no status to report."""

    def json(self) -> object:
        """The body this recorder was given."""
        return self.payload


class _Recorder:
    """An ``httpx.Client`` stand-in that records the URLs it was asked for."""

    def __init__(self, payload: object = None) -> None:
        self.payload = {"ok": True} if payload is None else payload
        self.urls: list[str] = []

    def get(self, url: str, params: object = None) -> _Answer:
        """Record ``url`` and answer with the canned payload."""
        self.urls.append(url)
        return _Answer(self.payload)


def test_the_transport_keeps_a_key_inside_one_path_segment() -> None:
    """Keys are pasted into a URL by callers, so they are escaped, not trusted."""
    recorder = _Recorder()
    transport = HttpLightTransport("http://example.test", client=recorder)  # type: ignore[arg-type]
    transport.state_proof("pool:aa/bb")
    transport.body_proof("../v1/status")
    assert recorder.urls == [
        "http://example.test/v1/state/proof/pool%3Aaa%2Fbb",
        "http://example.test/v1/body/proof/..%2Fv1%2Fstatus",
    ]


class _HtmlAnswer:
    """A response whose status is fine and whose body is not JSON."""

    def raise_for_status(self) -> None:
        """The status was fine; the body is what is wrong."""

    def json(self) -> object:
        """Fail the way ``httpx``'s ``json()`` fails on an HTML error page."""
        raise json.JSONDecodeError("Expecting value", "<html>", 0)


class _Html:
    """An ``httpx.Client`` stand-in for a proxy that answers ``200`` with HTML."""

    def get(self, url: str, params: object = None) -> _HtmlAnswer:
        """Answer every request with the same non-JSON body."""
        return _HtmlAnswer()


class _WrongShape:
    """A transport that answers the headers route with the wrong document."""

    def headers(self, *, from_height: int, limit: int) -> Mapping[str, object]:
        """Return a page that is missing every field :class:`HeaderPage` needs."""
        return {"hello": "world"}

    def state_proof(self, key: str) -> Mapping[str, object]:
        raise AssertionError("this test never asks for a state proof")

    def body_proof(self, txid: str) -> Mapping[str, object]:
        raise AssertionError("this test never asks for a body proof")


def test_a_body_that_is_not_json_is_reported_by_the_transport() -> None:
    """A ``200`` with HTML is the node's failure, and says so (audit L-04).

    ``response.json()`` raises ``json.JSONDecodeError``, a ``ValueError``, which
    used to escape this transport and be relabelled a "malformed header page" by
    :meth:`LightClient._page`. Reading the body inside the ``try`` keeps the
    failure where it belongs.
    """
    transport = HttpLightTransport("http://example.test", client=_Html())  # type: ignore[arg-type]
    with pytest.raises(LightClientError) as caught:
        transport.headers(from_height=0, limit=1)
    assert _reason(caught) is LightFailure.TRANSPORT
    assert "did not return JSON" in str(caught.value)


def test_a_page_that_is_not_a_header_page_is_the_transports_failure() -> None:
    """A wrong shape is parsed where it arrives: ``_page`` only reports parsing."""
    client = LightClient(params=default_params(), transport=_WrongShape(), page=1)
    with pytest.raises(LightClientError) as caught:
        client.sync()
    assert _reason(caught) is LightFailure.TRANSPORT
    assert "malformed header page" in str(caught.value)
    assert client.chain.height == -1
