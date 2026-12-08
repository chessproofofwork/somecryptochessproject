"""Build and publish the bootstrap chain for the four fixed miners of the
six-miner testnet stack.

A fresh testnet cannot mine its first proof: availability is committed two epochs
ahead, so somebody has to build the empty bootstrap blocks, fund the miners,
register them for their variants, and commit/reveal availability before a relay
has a matchable epoch. This script does exactly that once, deterministically,
against a running node, and then writes the relay config from the epoch the
chain opened. The fixed roster has two standard miners and two Chess960 miners,
which is one match per variant per round; the traffic container adds the slow and
GNU Chess role seats after the bootstrap.

It is a testnet convenience, not a miner and not a consensus shortcut. Every
block is built with the same :class:`~sccp.miner.block_builder.BlockBuilder` a
miner uses, submitted through the node's public ``POST /v1/blocks``, and
validated by the node like any other block. The only special input is the
published genesis faucet key, which funds the four fixed miners, the three
clock witnesses and the traffic container's role seats -- the last of which the
fleet registers itself, so seating needs no faucet transaction at run time.

Usage::

    python deploy/bootstrap_testnet_stack.py --stack /stack --node http://node:8645

The node must be at height 0 (a fresh volume) or already past the bootstrap
window. Reset the ``node-data`` volume before a full redeploy.
"""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import httpx

from sccp.chain.block import bootstrap_end_height, expected_drand_round
from sccp.chain.genesis import faucet_keypair, zero_address
from sccp.chain.mempool import Mempool
from sccp.chain.state import epoch_start_height, first_matchable_epoch
from sccp.chess.engines import EngineError, engine_fingerprint
from sccp.config import C960_VARIANT, TESTNET, NetworkParams, coins_to_units
from sccp.crypto.pq import HybridKeypair
from sccp.crypto.wallet import load_wallet
from sccp.errors import SccpError
from sccp.miner.block_builder import BlockBuilder, DrandAttestation
from sccp.node.drand import DEFAULT_DRAND_URL, DrandFeed
from sccp.node.service import NodeService
from sccp.protocol.models import Block, Transaction
from sccp.wallet.service import WalletService

try:  # the tests import this module as ``deploy.bootstrap_testnet_stack``
    from deploy import synthetic_miner_creation as seats
except ImportError:  # pragma: no cover - compose runs the file, not the package
    import synthetic_miner_creation as seats  # type: ignore[no-redef,import-not-found]

BOOTSTRAP_EPOCH: Final = 3
"""The epoch whose roster the relay starts with.

Epoch 2 is the first matchable one. Waiting for epoch 3 also means its proofs are
claimable by the first post-bootstrap block, and gives the deployment one
committed reveal path beyond the minimum.
"""

BOOTSTRAP_HEIGHT: Final = epoch_start_height(BOOTSTRAP_EPOCH + 1, TESTNET) - 1
"""Last bootstrap block: the last height of ``BOOTSTRAP_EPOCH``."""

FUNDING: Final = coins_to_units(100)
"""Coins sent to each stack miner; the minimum bond is ten coins."""

WITNESS_FUNDING: Final = coins_to_units(5)
"""Coins sent to each clock witness: the 1-coin testnet witness bond plus fees."""

SEAT_FUNDING: Final = coins_to_units(seats.GRANT_COINS)
"""Coins sent to each traffic role seat, matching a runtime grant.

The slow and GNU Chess seats used to ask the faucet for this at run time, and on
2026-11-30 neither grant confirmed inside the deploy's 1 800 s: a pool with
nothing to settle drains one transaction per block, so the faucet's transfers
queued behind the wallets' fundings and the roster's availability commitments
until the check gave up. Funding them here is one more transfer in block 1, and
it removes the faucet from the seating path entirely -- a seat then only has to
land its own registration, from its own address and nonce.
"""

DEFAULT_ENGINE_PATH: Final = Path("/usr/games/stockfish")
"""Where Debian's ``stockfish`` package installs the binary in the image."""

ROUND_SECONDS: Final = 60
"""Open a fresh round every minute, up to the epoch's three games."""


class BootstrapError(RuntimeError):
    """The deterministic bootstrap chain could not be built or published."""


@dataclass(frozen=True, slots=True)
class BootstrapMiner:
    """One stack identity, loaded from the keyfile ``init`` wrote."""

    name: str
    variant: str
    address: str
    keypair: HybridKeypair
    nonce_secret: str


@dataclass(frozen=True, slots=True)
class BootstrapWitness:
    """One stack clock witness, loaded from the keyfile ``init`` wrote."""

    name: str
    address: str
    keypair: HybridKeypair
    public_key: str
    endpoint: str


def _stack_document(directory: Path) -> tuple[Mapping[str, object], str]:
    """Read ``stack.json`` and the stack passphrase."""
    summary_path = directory / "stack.json"
    passphrase_path = directory / "passphrase"
    try:
        document = json.loads(summary_path.read_text(encoding="utf-8"))
        passphrase = passphrase_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise BootstrapError(f"cannot read the stack in {directory}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise BootstrapError(f"{summary_path} is not valid JSON: {exc}") from exc
    if not isinstance(document, Mapping):
        raise BootstrapError(f"{summary_path} must contain an object")
    if document.get("network") != TESTNET.network_id:
        raise BootstrapError(f"{summary_path} is not a {TESTNET.network_id} stack")
    if not passphrase:
        raise BootstrapError(f"{passphrase_path} is empty")
    return document, passphrase


def load_witnesses(directory: Path) -> tuple[BootstrapWitness, ...]:
    """Read the clock witnesses ``init`` wrote, if the stack has any.

    A stack without a ``witnesses`` list predates the witness role: the bootstrap
    then builds no ``register_witness`` transaction and the relay runs without a
    signing key, which is a valid (unattested) testnet.
    """
    document, passphrase = _stack_document(directory)
    raw_witnesses = document.get("witnesses")
    if raw_witnesses is None:
        return ()
    if not isinstance(raw_witnesses, list) or not raw_witnesses:
        raise BootstrapError("the stack's witnesses entry must be a non-empty list")
    witnesses: list[BootstrapWitness] = []
    for raw in raw_witnesses:
        if not isinstance(raw, Mapping):
            raise BootstrapError("each stack witness must be an object")
        name = raw.get("name")
        address = raw.get("address")
        keyfile = raw.get("keyfile")
        public_key = raw.get("public_key")
        endpoint = raw.get("endpoint")
        fields = (name, address, keyfile, public_key, endpoint)
        if not all(isinstance(item, str) and item for item in fields):
            raise BootstrapError(
                "each stack witness needs a name, address, keyfile, public key and endpoint"
            )
        assert isinstance(name, str)
        assert isinstance(address, str)
        assert isinstance(keyfile, str)
        assert isinstance(public_key, str)
        assert isinstance(endpoint, str)
        try:
            wallet = load_wallet(Path(keyfile), passphrase)
        except SccpError as exc:
            raise BootstrapError(f"cannot unlock {keyfile}: {exc}") from exc
        if wallet.address != address:
            raise BootstrapError(f"{keyfile} holds {wallet.address}, stack.json says {address}")
        if wallet.signer.public_key_hex != public_key:
            raise BootstrapError(f"{keyfile}'s public key does not match stack.json")
        witnesses.append(
            BootstrapWitness(
                name=name,
                address=address,
                keypair=wallet.signer,
                public_key=public_key,
                endpoint=endpoint,
            )
        )
    return tuple(witnesses)


def seat_addresses_for(count: int, directory: Path) -> tuple[str, ...]:
    """The role seats' addresses, derived from the fleet's published seeds.

    ``synthetic_miner_creation.extra_miner`` is the one place that maps a seat
    index to a key, and the traffic container builds its keyfiles from it at
    start-up. Only the address is taken here: the bootstrap funds the seat and
    the fleet registers it, so the two never share a nonce. ``directory`` is
    where the fleet would keep the keyfile; it is not created or read.
    """
    if count < 0:
        raise BootstrapError("a seat count cannot be negative")
    if count > seats.MAX_EXTRA_MINERS:
        raise BootstrapError(
            f"{count} role seats were asked for, but the pool defines {seats.MAX_EXTRA_MINERS}"
        )
    return tuple(seats.extra_miner(index, directory).address for index in range(count))


def load_stack(directory: Path) -> tuple[BootstrapMiner, ...]:
    """Read ``stack.json`` and unlock each keyfile with the stack passphrase."""
    summary_path = directory / "stack.json"
    passphrase_path = directory / "passphrase"
    try:
        document = json.loads(summary_path.read_text(encoding="utf-8"))
        passphrase = passphrase_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise BootstrapError(f"cannot read the stack in {directory}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise BootstrapError(f"{summary_path} is not valid JSON: {exc}") from exc
    if not isinstance(document, Mapping):
        raise BootstrapError(f"{summary_path} must contain an object")
    if document.get("network") != TESTNET.network_id:
        raise BootstrapError(f"{summary_path} is not a {TESTNET.network_id} stack")
    raw_miners = document.get("miners")
    if not isinstance(raw_miners, list) or len(raw_miners) != 4:
        raise BootstrapError("the stack must contain exactly four miners")
    if not passphrase:
        raise BootstrapError(f"{passphrase_path} is empty")

    miners: list[BootstrapMiner] = []
    for raw in raw_miners:
        if not isinstance(raw, Mapping):
            raise BootstrapError("each stack miner must be an object")
        name = raw.get("name")
        variant = raw.get("variant", "standard")
        address = raw.get("address")
        keyfile = raw.get("keyfile")
        nonce_secret = raw.get("nonce_secret")
        fields = (name, variant, address, keyfile, nonce_secret)
        if not all(isinstance(item, str) and item for item in fields):
            raise BootstrapError(
                "each stack miner needs a name, variant, address, keyfile and nonce"
            )
        assert isinstance(name, str)
        assert isinstance(variant, str)
        assert isinstance(address, str)
        assert isinstance(keyfile, str)
        assert isinstance(nonce_secret, str)
        try:
            if variant != C960_VARIANT:
                TESTNET.variant(variant)
        except SccpError as exc:
            raise BootstrapError(f"{name}: {exc}") from exc
        try:
            wallet = load_wallet(Path(keyfile), passphrase)
        except SccpError as exc:
            raise BootstrapError(f"cannot unlock {keyfile}: {exc}") from exc
        if wallet.address != address:
            raise BootstrapError(f"{keyfile} holds {wallet.address}, stack.json says {address}")
        miners.append(
            BootstrapMiner(
                name=name,
                variant=variant,
                address=address,
                keypair=wallet.signer,
                nonce_secret=nonce_secret,
            )
        )
    return tuple(miners)


def _tip_timestamp(service: NodeService, *, height: int) -> int:
    """The next block's timestamp: the wall clock, but always after the tip.

    Walking forward from the tip alone is what a simulated devnet does, and it dates every
    bootstrap block from the genesis document's pinned stamp (2023-11-14 on testnet). A
    stack deployed today would then mine a full bootstrap window in 2023 and leave a
    two-year hole at the bottom of an otherwise current chain, which the analysis notebook
    and the explorer both have to explain away.

    The walk is backdated by the blocks still to come, so the window *ends* at the wall
    clock: block ``height`` is stamped ``now - (BOOTSTRAP_HEIGHT - height) * target``.
    Stamping block 1 at ``now`` instead would put the last bootstrap block a whole window
    ahead of the clock (nine minutes on testnet), and the node's settler paces itself with
    ``clock() - tip_timestamp >= mine_interval``: it could not build the first real block
    until that window had elapsed, so a fresh deploy would sit at ``BOOTSTRAP_HEIGHT``
    with registrations and proofs queued in the mempool and no block to include them.
    Backdating keeps the target spacing the retarget reads -- every gap is still exactly
    ``target_block_seconds`` -- and never dates a block before the genesis stamp.
    """
    tip = service.chain.state.timestamps[-1]
    params = service.params
    ahead = max(0, BOOTSTRAP_HEIGHT - height)
    return max(service.clock() - ahead * params.target_block_seconds, tip + 1)


def _add(pool: Mempool, tx: Transaction) -> None:
    """Admit ``tx`` to the temporary block pool, preserving nonce order."""
    try:
        pool.add_transaction(tx)
    except SccpError as exc:
        raise BootstrapError(f"the bootstrap transaction was refused: {exc}") from exc


def _transactions_for(
    height: int,
    *,
    service: NodeService,
    pool: Mempool,
    miners: Sequence[BootstrapMiner],
    faucet: HybridKeypair,
    engine: str,
    witnesses: Sequence[BootstrapWitness] = (),
    seat_addresses: Sequence[str] = (),
) -> list[Transaction]:
    """The deterministic transactions that belong in bootstrap block ``height``."""
    params = service.params
    transactions: list[Transaction] = []

    def wallet() -> WalletService:
        return WalletService(params, pool.projection)

    def transfer() -> None:
        for miner in miners:
            tx = wallet().build_transfer(faucet, miner.address, FUNDING, fee=params.min_fee)
            _add(pool, tx)
            transactions.append(tx)
        for witness in witnesses:
            tx = wallet().build_transfer(
                faucet, witness.address, WITNESS_FUNDING, fee=params.min_fee
            )
            _add(pool, tx)
            transactions.append(tx)
        for address in seat_addresses:
            # The role seats are only funded: the traffic container registers
            # them from their own keyfiles once it starts, so the bootstrap
            # neither needs their keys nor may claim their nonce.
            tx = wallet().build_transfer(faucet, address, SEAT_FUNDING, fee=params.min_fee)
            _add(pool, tx)
            transactions.append(tx)

    def register() -> None:
        for miner in miners:
            tx = wallet().build_register(
                miner.keypair,
                engine=engine,
                variant=miner.variant,
            )
            _add(pool, tx)
            transactions.append(tx)

    def availability() -> None:
        for miner in miners:
            tx = wallet().build_availability(
                miner.keypair,
                nonce_secret=miner.nonce_secret,
                max_games=params.rounds_per_epoch,
            )
            _add(pool, tx)
            transactions.append(tx)

    def reveal() -> None:
        for miner in miners:
            tx = wallet().build_reveal(miner.keypair, miner.nonce_secret)
            _add(pool, tx)
            transactions.append(tx)

    def register_witnesses() -> None:
        """Register the clock witnesses now that block 1 funded them.

        The chain records each witness's hybrid public key, which is what a
        timeout claim verifies receipts and checkpoints against. A witness seat
        is standing and bond-free (docs/design/NO_BOND.md §3), so this locks no
        capital and costs only the fee; running ``sccp witness register`` again
        refreshes an existing seat the same way. A re-run of this bootstrap
        against an existing chain posts no blocks at all.
        """
        for witness in witnesses:
            tx = wallet().build_register_witness(
                witness.keypair,
                fee=params.min_fee,
            )
            _add(pool, tx)
            transactions.append(tx)

    actions = {
        1: transfer,
        2: register,
        3: availability,
        4: register_witnesses,
        5: reveal,
        6: availability,
        10: reveal,
        11: availability,
        15: reveal,
        16: availability,
    }
    action = actions.get(height)
    if action is not None:
        action()
    return transactions


def _boundary_attestation(
    service: NodeService, height: int, *, drand: DrandFeed | None
) -> DrandAttestation | None:
    """The attestation the bootstrap block at ``height`` needs, if any.

    The same rule the node's settlement miner applies: only the block that opens
    a beacon-carrying epoch carries one, the round comes from median time past,
    and a drand network cannot build that block without it.
    """
    params = service.params
    if not params.drand_required or height % params.epoch_length != 0:
        return None
    epoch = height // params.epoch_length
    if epoch < first_matchable_epoch(params):
        return None
    expected = expected_drand_round(params, service.chain.state)
    if expected is None:
        return None
    if drand is None:
        raise BootstrapError(
            f"bootstrap height {height} opens epoch {epoch} on a drand network and "
            f"needs round {expected}: pass --drand-url, or bootstrap a network without drand"
        )
    round_number, signature = drand.attestation(expected)
    return DrandAttestation(round=round_number, signature=signature)


def build_chain(
    miners: Sequence[BootstrapMiner],
    *,
    engine: str,
    params: NetworkParams = TESTNET,
    witnesses: Sequence[BootstrapWitness] = (),
    seat_addresses: Sequence[str] = (),
    drand: DrandFeed | None = None,
) -> tuple[NodeService, tuple[Block, ...], dict[str, object]]:
    """Build the bootstrap blocks offline and return the relay config they imply.

    A drand network's epoch boundaries need the pinned round before the block
    that opens them can exist, so ``drand`` is the feed those rounds come from.
    Without one the bootstrap stops at its first boundary with a clear error
    rather than building a chain that no node on that network would accept.

    ``seat_addresses`` are the traffic container's role miners (see
    :func:`seat_addresses_for`): funding them in block 1 means seating them needs
    no faucet transaction at run time.

    The scripted chain stops at the last block of ``BOOTSTRAP_EPOCH``, which is
    what the relay config below assumes, so it requires a network whose proof
    requirement starts exactly there. That is testnet and devnet, both of which
    fund the genesis faucet and therefore keep the epoch-schedule-only window; a
    network that funds nobody at genesis stretches its window to
    ``coinbase_maturity + 1`` instead (``bootstrap_covers_maturity``) and cannot be
    handed over at the first matchable epoch, because the chain has to keep mining
    until its own first coin is spendable.
    """
    if bootstrap_end_height(params) != BOOTSTRAP_HEIGHT:
        raise BootstrapError(
            f"this scripted bootstrap stops at {BOOTSTRAP_HEIGHT} (the last block of "
            f"epoch {BOOTSTRAP_EPOCH}) but {params.network_id} owes proofs from "
            f"{bootstrap_end_height(params) + 1}; its genesis has to fund the fees it spends"
        )
    service = NodeService.open(params)
    faucet = faucet_keypair(params.network_id)
    blocks: list[Block] = []
    for height in range(1, BOOTSTRAP_HEIGHT + 1):
        pool = Mempool(params=params, tip_state=service.chain.state)
        transactions = _transactions_for(
            height,
            service=service,
            pool=pool,
            miners=miners,
            faucet=faucet,
            engine=engine,
            witnesses=witnesses,
            seat_addresses=seat_addresses,
        )
        if not transactions and height in (1, 2, 3, 5, 6, 10, 11, 15, 16):
            raise BootstrapError(f"bootstrap height {height} produced no transactions")
        block = BlockBuilder(
            params=params,
            chain=service.chain,
            mempool=pool,
            miner_address=zero_address(params),
        ).build(
            timestamp=_tip_timestamp(service, height=height),
            drand=_boundary_attestation(service, height, drand=drand),
        )
        if block is None:
            raise BootstrapError(f"no block could be built at bootstrap height {height}")
        result = service.ingest_block(block)
        if not result.accepted or result.height != height:
            raise BootstrapError(f"bootstrap height {height} did not ingest as the new tip")
        blocks.append(block)

    record = service.chain.state.epochs.get(BOOTSTRAP_EPOCH)
    if record is None or record.beacon is None:
        raise BootstrapError(f"epoch {BOOTSTRAP_EPOCH} was never opened")
    roster: dict[str, dict[str, object]] = {}
    for address, member in sorted(record.roster.items()):
        roster[address] = {
            "public_key": member.public_key,
            "engine": member.engine,
            "variant": member.variant,
            "max_games": member.max_games,
        }
    if len(roster) != len(miners):
        raise BootstrapError(
            f"epoch {BOOTSTRAP_EPOCH} has {len(roster)} roster entries, expected {len(miners)}"
        )
    relay: dict[str, object] = {
        "network": params.network_id,
        "beacon": record.beacon.model_dump(mode="json"),
        "roster": roster,
        "timeout_seconds": 900,
        "round_seconds": ROUND_SECONDS,
        "open_round": 0,
    }
    if witnesses:
        relay["witnesses"] = {
            witness.address: {
                "public_key": witness.public_key,
                "endpoint": witness.endpoint,
            }
            for witness in witnesses
        }
    return service, tuple(blocks), relay


def _node_height(client: httpx.Client, *, wait_seconds: float) -> int:
    """Wait for the node to answer ``/v1/status`` and return its height."""
    deadline = time.monotonic() + wait_seconds
    last_error = "no response"
    while time.monotonic() < deadline:
        try:
            response = client.get("/v1/status")
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, Mapping):
                raise BootstrapError("/v1/status did not return an object")
            height = payload.get("height")
            if not isinstance(height, int) or isinstance(height, bool) or height < 0:
                raise BootstrapError("/v1/status returned an invalid height")
            return height
        except (httpx.HTTPError, ValueError, BootstrapError) as exc:
            last_error = str(exc)
            time.sleep(2)
    raise BootstrapError(f"node did not become ready within {wait_seconds:g}s: {last_error}")


def publish_blocks(
    blocks: Sequence[Block],
    *,
    base_url: str,
    wait_seconds: float = 180.0,
) -> bool:
    """Submit ``blocks`` to a fresh node; ``False`` if it already has the chain.

    The return value matters: a re-run builds the bootstrap blocks again *in
    memory*, and their timestamps come from the wall clock, so the second build's
    beacons are not the ones the live chain opened. The caller must keep the
    published relay config rather than overwrite it with a config for a chain that
    does not exist.
    """
    with httpx.Client(base_url=base_url, timeout=30) as client:
        height = _node_height(client, wait_seconds=wait_seconds)
        if height >= BOOTSTRAP_HEIGHT:
            print(f"node is already at height {height}; bootstrap blocks are in place")
            return False
        if height != 0:
            raise BootstrapError(
                f"node is at height {height}; reset the node-data volume before bootstrapping"
            )
        for block in blocks:
            response = client.post("/v1/blocks", json=block.model_dump(mode="json"))
            if response.status_code >= 300:
                raise BootstrapError(
                    f"block {block.header.height} was refused: "
                    f"HTTP {response.status_code} {response.text}"
                )
            if block.header.height % 5 == 0:
                print(f"published bootstrap height {block.header.height}/{BOOTSTRAP_HEIGHT}")
        final = _node_height(client, wait_seconds=30)
        if final != BOOTSTRAP_HEIGHT:
            raise BootstrapError(f"node ended at height {final}, expected {BOOTSTRAP_HEIGHT}")
    return True


def write_relay(document: Mapping[str, Any], path: Path) -> None:
    """Write the relay config derived from the published chain."""
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main() -> None:
    """Parse arguments, build the chain and publish it unless ``--dry-run``."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stack", type=Path, default=Path("/stack"), help="Stack directory.")
    parser.add_argument(
        "--node",
        default="http://node:8645",
        help="Base URL of the node that receives the bootstrap blocks.",
    )
    parser.add_argument(
        "--engine-path",
        type=Path,
        default=DEFAULT_ENGINE_PATH,
        help="Engine binary whose fingerprint the miners register.",
    )
    parser.add_argument(
        "--relay-out",
        type=Path,
        default=None,
        help="Relay config path (default: <stack>/relay.json).",
    )
    parser.add_argument(
        "--wait-seconds",
        type=float,
        default=180.0,
        help="How long to wait for the node to answer before giving up.",
    )
    parser.add_argument(
        "--seat-count",
        type=int,
        default=seats.MAX_EXTRA_MINERS,
        help=(
            "Role seats to fund from the faucet in block 1 (default: every seat the "
            "pool defines). The traffic container registers them at run time, so "
            "seating needs no faucet transaction of its own."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Build the chain in memory and print its summary; publish nothing.",
    )
    parser.add_argument(
        "--drand-url",
        default=DEFAULT_DRAND_URL,
        help=(
            "drand endpoint for the epoch beacons' rounds (a template containing "
            "'{round}' also works). Empty string only on a network without drand: an "
            "epoch boundary cannot be built without its round."
        ),
    )
    arguments = parser.parse_args()
    if arguments.wait_seconds <= 0:
        parser.error("--wait-seconds must be positive")
    try:
        engine = engine_fingerprint(arguments.engine_path)
    except EngineError as exc:
        raise SystemExit(str(exc)) from exc
    miners = load_stack(arguments.stack)
    witnesses = load_witnesses(arguments.stack)
    seats_funded = seat_addresses_for(arguments.seat_count, arguments.stack)
    drand = (
        None
        if not arguments.drand_url
        else DrandFeed(network=TESTNET.network_id, base_url=arguments.drand_url)
    )
    service, blocks, relay = build_chain(
        miners,
        engine=engine,
        witnesses=witnesses,
        seat_addresses=seats_funded,
        drand=drand,
    )
    try:
        print(
            f"built {len(blocks)} bootstrap blocks: height {service.height}, tip {service.tip_hash}"
        )
        beacon = relay["beacon"]
        assert isinstance(beacon, Mapping)
        roster = relay["roster"]
        assert isinstance(roster, Mapping)
        print(f"relay epoch {beacon['epoch']} with {len(roster)} roster entries")
        if witnesses:
            print(f"registered {len(witnesses)} clock witnesses")
        if seats_funded:
            print(f"funded {len(seats_funded)} traffic seat(s)")
        if arguments.dry_run:
            return
        relay_out = (
            arguments.relay_out
            if arguments.relay_out is not None
            else arguments.stack / "relay.json"
        )
        published = publish_blocks(
            blocks, base_url=arguments.node, wait_seconds=arguments.wait_seconds
        )
        if not published and relay_out.is_file():
            # The live chain was built by an earlier run. Its beacons come from
            # that run's timestamps, so this run's config describes a chain that
            # does not exist; overwriting the file would point the relay at
            # epochs the node will reject every proof from.
            print(f"relay config kept: {relay_out} already describes this chain")
            return
        write_relay(relay, relay_out)
        print(f"relay config written to {relay_out}")
    finally:
        service.close()


if __name__ == "__main__":
    main()
