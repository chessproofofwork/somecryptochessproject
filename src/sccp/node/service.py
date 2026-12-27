"""The node: chain, mempool, transcripts and gossip in one object (PROTOCOL.md section 14).

``NodeService`` is the library behind the HTTP API, the CLI and the devnet. It
owns exactly one :class:`~sccp.chain.chain.Chain`, the :class:`~sccp.chain.mempool.Mempool`
re-based on that chain's tip, and an optional :class:`~sccp.chain.storage.Storage`
that every accepted block is written through.

Nothing here opens a socket: the API layer wraps the service in FastAPI, and
:class:`HttpPeerClient` speaks to a peer *through an injected*
``httpx.Client``. That is what lets tests run two nodes in-process and still
exercise the real HTTP routes.
"""

from __future__ import annotations

import json
import logging
import os
import random
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from sccp.bridge.config import EthEnvironment, bridge_environment
from sccp.bridge.eth import EthBridgeError, verify_lock_receipt
from sccp.bridge.orders import (
    Cancel,
    Order,
    OrderBook,
    OrderError,
    Take,
    WithdrawOutcome,
    take_id,
    verify_take,
)
from sccp.chain.block import block_hash, body_merkle_path, body_root
from sccp.chain.chain import Chain, StoredBlock
from sccp.chain.finality import (
    FinalityCheckpoint,
    eligible_weights,
    verify_attestations,
)
from sccp.chain.genesis import load_genesis
from sccp.chain.mempool import Mempool
from sccp.chain.state import (
    ZERO_HASH,
    HtlcRecord,
    HtlcStatus,
    TokenRecord,
)
from sccp.chain.storage import Storage, restore_chain
from sccp.chain.tx import CLOSES_HTLC, onboarding_reserve_address, txid
from sccp.chess.openings import OpeningBook
from sccp.config import NetworkParams, get_network
from sccp.crypto.address import validate_address
from sccp.crypto.pq import require_pq
from sccp.errors import (
    AddressError,
    FaucetDisabledError,
    GenesisError,
    GossipError,
    LedgerError,
    NotFoundError,
    ProtocolError,
    SccpError,
)
from sccp.light.headers import HeaderPage
from sccp.light.proofs import (
    BodyProofView,
    StateProofBranch,
    StateProofLeaf,
    StateProofStep,
    StateProofView,
)
from sccp.node.abuse import MAX_REQUEST_BYTES, RequestGuard, default_read_guard
from sccp.node.drand import DrandFeed
from sccp.node.faucet import Faucet
from sccp.node.finality import CheckpointWalker
from sccp.node.models import (
    AccountView,
    BlockBodyList,
    BlockIngest,
    BlockList,
    BlockView,
    BridgeView,
    DifficultyPoint,
    DifficultyView,
    DrandRound,
    EpochView,
    FaucetView,
    FinalityAttestationAccepted,
    FinalityCheckpointView,
    FinalityView,
    GameList,
    GamePgn,
    GameSummary,
    GameView,
    GossipResult,
    HtlcList,
    HtlcView,
    MatchInfo,
    MempoolStatus,
    MempoolView,
    MinerRatingDetail,
    MinerRatingView,
    NodePolicy,
    NodeStatus,
    OrderAccepted,
    OrderCancelled,
    OrderDetail,
    OrderList,
    OrderView,
    PeerView,
    PoolList,
    PoolView,
    ProofAccepted,
    RatingBucketView,
    RatingDistribution,
    RatingPointView,
    RatingsView,
    SyncReport,
    TakeAccepted,
    TakeView,
    TokenHolderView,
    TokenList,
    TokenMinerView,
    TokenOverview,
    TokenTransactionView,
    TokenView,
    TransactionRecord,
    TxAccepted,
)
from sccp.node.p2p import (
    MAX_FANOUT,
    MAX_SYNC_REQUESTS,
    BroadcastReport,
    GossipCache,
    GossipClient,
    GossipEnvelope,
    GossipKind,
    PeerClient,
    PeerRecord,
    PeerTable,
    broadcast,
    choose_fanout,
    fetch_blocks,
    is_private_host,
    object_id_of,
    plan_sync,
    validate_peer_url,
    verify_envelope,
)
from sccp.node.txindex import TransactionIndex
from sccp.node.views import (
    _before_game_cursor,
    _block_summary,
    _body_index,
    _body_items,
    _pending_summary,
    _proof_in,
    _rounded,
    _rounded_volatility,
    _settled_summary,
    _token_transaction_matches,
)
from sccp.protocol.models import (
    Beacon,
    Block,
    FinalityAttestation,
    FinalitySet,
    Transaction,
    Transcript,
    WinProof,
)
from sccp.ratings import (
    DEFAULT_DEVIATION,
    DEFAULT_RATING,
    DEFAULT_VOLATILITY,
    MinerRating,
    RatingLedger,
    build_ledger,
    rating_buckets,
    rating_mean,
    rating_median,
)
from sccp.version import PROTOCOL_VERSION

GENESIS_DIR_ENV = "SCCP_GENESIS_DIR"
"""Environment variable pointing at a directory of ``<network>.json`` files."""

logger = logging.getLogger(__name__)


def unix_now() -> int:
    """Wall-clock seconds; injected in tests so nothing sleeps."""
    return int(time.time())


def default_genesis_path(network: str) -> Path:
    """Find ``<network>.json`` in ``$SCCP_GENESIS_DIR``, the package or the repo.

    The search order is deliberate: an explicit environment override wins
    (containers and tests), then the files packaged inside the wheel (so
    ``pip install sccp`` followed by ``sccp node run`` works anywhere), then a
    ``genesis/`` directory next to the source checkout.
    """
    candidates: list[Path] = []
    configured = os.environ.get(GENESIS_DIR_ENV)
    if configured:
        candidates.append(Path(configured))
    candidates.append(Path(__file__).resolve().parents[1] / "chain" / "data" / "genesis")
    candidates.append(Path.cwd() / "genesis")
    candidates.append(Path(__file__).resolve().parents[3] / "genesis")
    for directory in candidates:
        path = directory / f"{network}.json"
        if path.is_file():
            return path
    searched = ", ".join(str(path) for path in candidates)
    raise GenesisError(
        f"no genesis document for {network!r}; set {GENESIS_DIR_ENV} or pass an explicit path "
        f"(searched: {searched})"
    )


@dataclass(slots=True)
class NodeService:
    """One node's ledger, pools, peer table and transcript cache."""

    params: NetworkParams
    chain: Chain
    mempool: Mempool
    storage: Storage | None = None
    clock: Callable[[], int] = unix_now
    transcripts: dict[str, Transcript] = field(default_factory=dict)
    """Cached transcripts, keyed by ``match_id``. Guarded by :attr:`write_lock`."""
    beacons: dict[int, Beacon] = field(default_factory=dict)
    """Beacons seeded for epochs this node did not witness (a relay or a test).

    Written by whoever builds the service and only read afterwards, so it needs
    no lock: there is no writer for a reader to race with (audit D-10).
    """
    peers: PeerTable = field(default_factory=PeerTable)
    gossip: GossipCache = field(default_factory=GossipCache)
    relay_client: Callable[[str], GossipClient] | None = None
    """How the relay reaches one peer's ``POST /v1/gossip``, or ``None`` to not relay.

    The process injects a client factory (``node run`` passes one that dials an
    operator-named peer over HTTP); a unit test injects a recording one. ``None``
    is the honest default for an embedded service: a node that was told about no
    outbound transport must not acquire one, and the fanout plan is still
    returned to the caller (audit D-03).
    """
    relay_enabled: bool = True
    """Whether an accepted envelope is pushed to its fanout plan.

    Separate from :attr:`relay_client` so an operator can keep the transport
    configured and turn relaying off (``--no-relay``) without rebuilding the
    service.
    """
    guard: RequestGuard = field(default_factory=RequestGuard)
    """Per-client write limits in front of the expensive routes (node policy)."""
    read_guard: RequestGuard = field(default_factory=default_read_guard)
    """Per-client limits in front of the light-client proof routes.

    Separate from :attr:`guard` on purpose: a wallet that syncs headers and then
    asks for proofs spends tokens here, and a flood of writes cannot close it.
    """
    rng: random.Random = field(default_factory=random.Random)
    faucet: Faucet | None = None
    bridge: EthEnvironment | None = None
    """The Ethereum environment this node advertises; resolved from the process env."""
    drand: DrandFeed | None = None
    """The verified drand round cache behind ``/v1/drand/{round}``.

    Injected by the process that runs the node (``--drand-url``): a node that
    neither mines nor is asked for rounds needs no outbound HTTPS at all, and
    unit tests must not acquire one implicitly.
    """
    orders: OrderBook = field(default_factory=OrderBook)
    """The off-consensus ETH/ZQWX order book and pending takes."""
    write_lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)
    fanout: int = MAX_FANOUT
    max_sync_blocks: int = 512
    max_sync_requests: int = MAX_SYNC_REQUESTS
    """HTTP requests one pull-sync may spend per peer (paged sync, see p2p)."""
    snapshot_keep: int | None = 4
    """How many full-state snapshots the store keeps, newest first (audit D-06).

    A snapshot is a full copy of the ledger, so retention is a disk decision as
    much as a restart-time one. Four is one to start from plus a few to fall
    back on if the newest turns out to be unusable; ``None`` keeps them all.
    """
    syncing: bool = False
    """Whether a pull-sync owns this node. Read unlocked: a bool read is atomic,
    and the flag only coarsens what ``/v1/status`` reports (audit D-10)."""
    approved_tokens: frozenset[str] | None = None
    """Tickets, token ids or internal variant names this operator approved.

    ``None`` approves every chain-registered token. An empty set approves none,
    which leaves them reachable through the manual lookup endpoint only.
    """
    _ratings: tuple[str, RatingLedger] | None = field(default=None, repr=False, compare=False)
    """Cached derived ratings, keyed by the tip hash they were replayed at."""
    _minted_subsidy_cache: tuple[str, int] | None = field(default=None, repr=False, compare=False)
    """Cached fee-excluded native issuance, keyed by the tip hash it was summed at."""
    tx_index: TransactionIndex = field(default_factory=TransactionIndex, repr=False, compare=False)
    """Confirmed-transaction lookup over the adopted branch (see :mod:`sccp.node.txindex`)."""
    checkpoints: CheckpointWalker = field(init=False, repr=False, compare=False)
    """The walk behind :meth:`latest_finality_checkpoint`, and its memo.

    It is the one read here that replays the chain rather than projecting it, so
    the walk and the caches that keep it off the hot path live in
    :class:`sccp.node.finality.CheckpointWalker` instead of in this class.
    """
    _finality_attestations: dict[tuple[int, str], tuple[FinalityAttestation, ...]] = field(
        default_factory=dict, repr=False, compare=False
    )
    """Checkpoint signatures by ``(height, hash)``: one signer-sorted tuple per
    checkpoint, replaced rather than mutated so a lock-free reader holds a
    snapshot."""

    def __post_init__(self) -> None:
        if self.chain.params.network_id != self.params.network_id:
            raise ProtocolError(
                f"chain is on {self.chain.params.network_id!r}, node is {self.params.network_id!r}"
            )
        if (
            self.params.genesis_hash is not None
            and self.chain.genesis_hash != self.params.genesis_hash
        ):
            raise GenesisError(
                f"genesis hash {self.chain.genesis_hash} does not match the pinned "
                f"{self.params.genesis_hash}"
            )
        if self.storage is not None:
            self.storage.bind_network(self.params)
        self.checkpoints = CheckpointWalker(chain=self.chain, params=self.params)
        self.tx_index.sync(self.chain)
        if self.bridge is None:
            self.bridge = bridge_environment(self.params)
        if self.faucet is None and self.params.network_id in ("testnet", "devnet"):
            self.faucet = Faucet(
                params=self.params,
                state=lambda: self.mempool.projection,
                admit=lambda tx: self.mempool.add_transaction(tx),
                clock=self.clock,
            )

    # -- construction -------------------------------------------------------

    @classmethod
    def open(
        cls,
        network: str | NetworkParams,
        *,
        genesis_path: str | Path | None = None,
        storage: Storage | None = None,
        book: OpeningBook | None = None,
        clock: Callable[[], int] = unix_now,
        approved_tokens: Sequence[str] | None = None,
        from_scratch: bool = False,
        snapshot_keep: int | None = 4,
    ) -> NodeService:
        """Open a node, seeding ``storage`` from its newest snapshot.

        ``from_scratch`` replays every block instead of trusting the snapshot
        cache (audit D-06); ``snapshot_keep`` bounds how many full-state
        snapshots the store retains.
        """
        require_pq()
        params = get_network(network)
        path = (
            Path(genesis_path)
            if genesis_path is not None
            else default_genesis_path(params.network_id)
        )
        genesis_block, genesis_state = load_genesis(path, params)
        if storage is not None:
            chain = restore_chain(
                params,
                genesis_block,
                genesis_state,
                storage,
                from_scratch=from_scratch,
                snapshot_keep=snapshot_keep,
            )
        else:
            chain = Chain(params=params, genesis_block=genesis_block, genesis_state=genesis_state)
        chain.book = book
        mempool = Mempool(params=params, tip_state=chain.state, book=book)
        return cls(
            params=params,
            chain=chain,
            mempool=mempool,
            storage=storage,
            clock=clock,
            approved_tokens=(None if approved_tokens is None else frozenset(approved_tokens)),
            snapshot_keep=snapshot_keep,
        )

    def check_startup(self) -> None:
        """Fail fast before serving: network id, pinned genesis and storage.

        The reference-engine policy is intentionally not enforced here: the node
        does not run an engine at startup, and no engine verdict is a consensus
        rule.
        """
        if self.chain.params.network_id != self.params.network_id:
            raise ProtocolError(
                f"chain is on {self.chain.params.network_id!r}, node is {self.params.network_id!r}"
            )
        if (
            self.params.genesis_hash is not None
            and self.chain.genesis_hash != self.params.genesis_hash
        ):
            raise GenesisError(
                f"genesis hash {self.chain.genesis_hash} does not match the pinned "
                f"{self.params.genesis_hash}"
            )
        if self.storage is not None:
            self.storage.bind_network(self.params)

    def close(self) -> None:
        """Snapshot the tip, then release the storage handle on shutdown.

        The snapshot belongs here rather than in every caller: the app's lifespan
        closes the service when uvicorn shuts down, and that happens *before* the
        supervisor's own teardown, so a snapshot taken after it finds a closed
        database. Persisting first also means the last block a node built is on
        disk as a state, so the next start replays from the tip instead of from
        genesis (see :meth:`persist_snapshot`); the write lock is held across the
        close so a miner still finishing a block cannot write into a closed
        handle. The snapshot is a cache, so a failure is logged and the handle is
        released anyway -- including a storage engine that refuses the write,
        which is a ``sqlite3.Error`` and not an ``SccpError``: a full or
        read-only volume must not turn a shutdown into an exception, and a
        blocked ``close`` leaves the database open for as long as the process
        lasts.
        """
        if self.storage is not None:
            with self.write_lock:
                try:
                    self.persist_snapshot()
                except (SccpError, sqlite3.Error) as exc:
                    logger.warning("could not snapshot the tip on shutdown: %s", exc)
                self.storage.close()
                self.storage = None
        if self.drand is not None:
            self.drand.close()

    # -- reads --------------------------------------------------------------

    @property
    def height(self) -> int:
        """The height of the current tip."""
        return self.chain.height

    @property
    def tip_hash(self) -> str:
        """The hash of the current tip."""
        return self.chain.tip_hash

    @property
    def genesis_hash(self) -> str:
        """The hash of the genesis block."""
        return self.chain.genesis_hash

    def _minted_subsidy(self) -> int:
        """Native ZQWX issued by genesis and subsidies, with fees removed.

        ``State.minted`` counts every native coinbase output, including the
        transaction fees folded into it. The dashboard needs actual issuance:
        the genesis premine plus each block's subsidy. Both halves of that are in
        the block body -- validation requires the coinbase to pay exactly
        ``subsidy + fees`` -- so the walk reads bodies and never a state, which
        is what lets it stay correct now that only a window of states is
        retained (audit D-01). The walk is cached by tip hash; a reorg changes
        the key and forces a recount.

        The key is read **before** the walk and stored with the result, so a
        block that lands mid-walk is either counted or not counted under a key
        it cannot be served from again (:meth:`sccp.chain.chain.Chain._adopt`
        publishes the branch before the tip). Reading it twice -- once to check
        the cache, once to store -- let a mid-walk block cache a pre-block total
        under the post-block tip, permanently (audit D-10).
        """
        tip_hash = self.chain.tip_hash
        cached = self._minted_subsidy_cache
        if cached is not None and cached[0] == tip_hash:
            return cached[1]
        total = self.chain.genesis_state.minted
        for stored in self.chain.main_chain()[1:]:
            coinbase = stored.block.coinbase
            amount = None if coinbase is None else coinbase.payload.get("amount")
            paid = amount if isinstance(amount, int) and not isinstance(amount, bool) else 0
            fees = sum(tx.fee for tx in stored.block.transactions)
            total += paid - fees
        self._minted_subsidy_cache = (tip_hash, total)
        return total

    def status(self) -> NodeStatus:
        """Height, tip, peers and pool sizes."""
        return NodeStatus(
            network=self.params.network_id,
            protocol_version=PROTOCOL_VERSION,
            height=self.height,
            tip_hash=self.tip_hash,
            genesis_hash=self.genesis_hash,
            peers=len(self.peers),
            syncing=self.syncing,
            mempool=MempoolStatus(
                transactions=len(self.mempool.transactions),
                proofs=len(self.mempool.proofs),
            ),
            minted=self.chain.state.minted,
            minted_subsidy=self._minted_subsidy(),
            burned=self.chain.state.burned,
            onboarding_reserve_balance=self.chain.state.account(
                onboarding_reserve_address(self.params)
            ).balance,
            minted_assets=dict(sorted(self.chain.state.minted_assets.items())),
            witnesses=len(self.chain.state.active_witnesses(self.chain.state.current_epoch())),
            finalized_height=self.chain.state.finalized_height,
            finalized_hash=self.chain.state.finalized_hash,
            finality_lag=self.chain.height - self.chain.state.finalized_height,
            rules_hash=self.params.rules_hash,
        )

    def latest_finality_checkpoint(self, *, wait: bool = True) -> FinalityCheckpoint | None:
        """The newest epoch-boundary checkpoint this node still needs attestations for.

        It must be on the adopted branch, be newer than the state's finalised
        height, and have an eligible finality roster. Finding it means replaying
        boundaries, so the walk and its caches live in
        :class:`sccp.node.finality.CheckpointWalker`. ``wait=False`` asks only if
        nobody is walking; the read paths use its ``answer``, which never walks.
        """
        return self.checkpoints.latest(wait=wait)

    def _finality_attestations_for(
        self, checkpoint: FinalityCheckpoint
    ) -> tuple[FinalityAttestation, ...]:
        """The collected signatures for ``checkpoint``, in signer order.

        Answered without ``write_lock``: ``ingest_block`` holds that lock for a
        whole block (2-10 s measured on the 2026-12-24 testnet host) and a read
        that queued behind it charged those seconds to a miner's move clock. The
        set is published as one immutable tuple, replaced never mutated, so a
        reader takes a snapshot either side of a write (audit D-10).
        """
        return self._finality_attestations.get((checkpoint.height, checkpoint.block_hash), ())

    def _finality_set(self, checkpoint: FinalityCheckpoint) -> FinalitySet | None:
        """A valid set for ``checkpoint``, or ``None`` when nothing is collected."""
        attestations = self._finality_attestations_for(checkpoint)
        if not attestations:
            return None
        return FinalitySet(
            height=checkpoint.height,
            block_hash=checkpoint.block_hash,
            attestations=attestations,
        )

    def finality_view(self) -> FinalityView:
        """The finalised height and the newest checkpoint the node has walked.

        ``checkpoint`` is the last one the background walk settled: it can trail the
        tip by a block or two (``finality_lag``), and is ``null`` until a walk ends.
        """
        state = self.chain.state
        checkpoint = self.checkpoints.answer()
        view = FinalityView(
            network=self.params.network_id,
            finalized_height=state.finalized_height,
            finalized_hash=state.finalized_hash,
            finality_lag=self.chain.height - state.finalized_height,
        )
        if checkpoint is None:
            return view
        weights = eligible_weights(checkpoint.state, checkpoint.height)
        total = sum(weights.values())
        attestations = self._finality_attestations_for(checkpoint)
        if not attestations:
            return view.model_copy(
                update={
                    "checkpoint": FinalityCheckpointView(
                        height=checkpoint.height,
                        block_hash=checkpoint.block_hash,
                        total_weight=total,
                        attested_weight=0,
                        threshold_met=False,
                    )
                }
            )
        result = verify_attestations(
            checkpoint,
            FinalitySet(
                height=checkpoint.height,
                block_hash=checkpoint.block_hash,
                attestations=attestations,
            ),
            network=self.params.network_id,
            block_height=checkpoint.height + 1,
        )
        return view.model_copy(
            update={
                "checkpoint": FinalityCheckpointView(
                    height=checkpoint.height,
                    block_hash=checkpoint.block_hash,
                    total_weight=result.total_weight,
                    attested_weight=result.attested_weight,
                    threshold_met=result.threshold_met,
                    attestations=attestations,
                )
            }
        )

    def submit_finality_attestation(
        self, attestation: FinalityAttestation
    ) -> FinalityAttestationAccepted:
        """Verify and collect one checkpoint signature.

        A signature is checked against the checkpoint's own roster, so a node
        cannot collect a vote from a seat that was not eligible at that height.
        Re-submitting the same signature is idempotent; a different signature by
        the same signer for the same checkpoint is refused because it is exactly
        the equivocation the slash transaction exists to punish.
        """
        if attestation.network != self.params.network_id:
            raise ProtocolError(
                f"attestation is for {attestation.network!r}, this node is "
                f"{self.params.network_id!r}"
            )
        with self.write_lock:
            checkpoint = self.chain.finality_checkpoint_at(
                attestation.height, attestation.block_hash
            )
            if checkpoint is None:
                raise NotFoundError(
                    f"checkpoint {attestation.height}:{attestation.block_hash} "
                    "is not on this node's adopted chain"
                )
            verify_attestations(
                checkpoint,
                FinalitySet(
                    height=checkpoint.height,
                    block_hash=checkpoint.block_hash,
                    attestations=(attestation,),
                ),
                network=self.params.network_id,
                block_height=checkpoint.height + 1,
            )
            key = (checkpoint.height, checkpoint.block_hash)
            held = self._finality_attestations.get(key, ())
            existing = next((entry for entry in held if entry.signer == attestation.signer), None)
            duplicate = existing is not None
            if existing is not None and existing != attestation:
                raise ProtocolError(
                    f"{attestation.signer} already submitted a different signature "
                    f"for checkpoint {checkpoint.height}"
                )
            # Publish a new tuple: readers take this without the lock, so the set
            # can grow only by replacement, never in place.
            if not duplicate:
                held = tuple(sorted((*held, attestation), key=lambda entry: entry.signer))
            self._finality_attestations[key] = held
            combined = verify_attestations(
                checkpoint,
                FinalitySet(
                    height=checkpoint.height,
                    block_hash=checkpoint.block_hash,
                    attestations=held,
                ),
                network=self.params.network_id,
                block_height=checkpoint.height + 1,
            )
            return FinalityAttestationAccepted(
                network=self.params.network_id,
                height=attestation.height,
                block_hash=attestation.block_hash,
                signer=attestation.signer,
                duplicate=duplicate,
                total_weight=combined.total_weight,
                attested_weight=combined.attested_weight,
                threshold_met=combined.threshold_met,
            )

    def _prune_finality(self) -> None:
        """Drop collected signatures for checkpoints that are already final."""
        cutoff = self.chain.state.finalized_height
        for key in list(self._finality_attestations):
            if key[0] <= cutoff:
                self._finality_attestations.pop(key, None)

    def finality_set_for_next_block(self, height: int) -> FinalitySet | None:
        """The attestations a block at ``height`` should carry, if any.

        Nothing is returned for a checkpoint at or above the block being built;
        a header cannot carry signatures over itself. The builder re-verifies the
        set against this chain and computes the resulting state root. The
        checkpoint comes from the walker's ``answer``, so this never waits for a
        walk: a poll that waits is a block nobody produces.
        """
        checkpoint = self.checkpoints.answer()
        if checkpoint is None or checkpoint.height >= height:
            return None
        return self._finality_set(checkpoint)

    def block(self, reference: str) -> BlockView:
        """Look a block up by height (decimal) or by 64-hex hash."""
        if reference.isdigit():
            stored = self.chain.block_at_height(int(reference))
        else:
            stored = self.chain.get(reference.lower())
        if stored is None:
            raise NotFoundError(f"unknown block {reference!r}")
        return BlockView(
            network=self.params.network_id,
            hash=stored.block_hash,
            parent_hash=stored.parent_hash,
            height=stored.height,
            chain_work=stored.chain_work,
            main_chain=self.chain.is_main_chain(stored.block_hash),
            block=stored.block,
        )

    def blocks(self, *, limit: int = 25, before_height: int | None = None) -> BlockList:
        """The newest ``limit`` blocks on the adopted branch, tip first.

        ``before_height`` is the page cursor: pass the lowest height you already
        have to continue backwards. The list is a projection of the header, so it
        is cheap to poll; a block's body is one ``GET /v1/blocks/{height}`` away.
        """
        main = self.chain.main_chain()
        if before_height is not None:
            main = main[:before_height]
        window = main[-limit:] if limit < len(main) else main
        return BlockList(
            network=self.params.network_id,
            tip_height=self.height,
            blocks=tuple(_block_summary(stored) for stored in reversed(window)),
        )

    def block_bodies(self, *, limit: int = 25, before_height: int | None = None) -> BlockBodyList:
        """The newest ``limit`` whole blocks, tip first, for pull-sync.

        A syncing peer needs bodies, not summaries: this is the paged form of
        ``GET /v1/blocks/{height}``, so catching up 5,000 blocks is ~25 requests
        instead of 5,000. It is the same window as :meth:`blocks`.
        """
        main = self.chain.main_chain()
        if before_height is not None:
            main = main[:before_height]
        window = main[-limit:] if limit < len(main) else main
        return BlockBodyList(
            network=self.params.network_id,
            tip_height=self.height,
            blocks=tuple(stored.block for stored in reversed(window)),
        )

    def _htlc_view(self, record: HtlcRecord) -> HtlcView:
        """Project one consensus HTLC onto the API's nullable-asset shape."""
        return HtlcView(
            htlc_id=record.htlc_id,
            network=self.params.network_id,
            sender=record.sender,
            beneficiary=record.beneficiary,
            hashlock=record.hashlock,
            timelock_height=record.timelock_height,
            amount=record.amount,
            created_at_height=record.created_at_height,
            asset=record.asset or None,
            status=record.status.value,
            closed_at_height=record.closed_at_height,
            preimage=record.preimage,
        )

    def bridge_view(self) -> BridgeView:
        """The Ethereum environment paired with this SCCP network."""
        assert self.bridge is not None  # set in __post_init__
        return BridgeView(
            network=self.bridge.network,
            eth_chain_id=self.bridge.chain_id,
            eth_chain_name=self.bridge.chain_name,
            eth_explorer_url=self.bridge.explorer_url,
            eth_rpc_url=self.bridge.rpc_url,
            eth_htlc_contract=self.bridge.contract,
            eth_confirmations=self.bridge.confirmations,
            sccp_margin=self.bridge.sccp_margin,
            configured=self.bridge.configured,
        )

    @staticmethod
    def _order_view(digest: str, order: Order) -> OrderView:
        return OrderView(order_id=digest, **order.model_dump(mode="json"))

    @staticmethod
    def _take_view(digest: str, take: Take) -> TakeView:
        return TakeView(take_id=digest, **take.model_dump(mode="json"))

    def order_list(
        self,
        *,
        maker_sccp: str | None = None,
        give_asset: str | None = None,
        want_asset: str | None = None,
    ) -> OrderList:
        """Open orders, best ZQWX price first; expired orders are pruned."""
        rows = self.orders.list(
            self.clock(),
            maker_sccp=maker_sccp,
            give_asset=give_asset,
            want_asset=want_asset,
        )
        return OrderList(
            network=self.params.network_id,
            orders=tuple(self._order_view(digest, order) for digest, order in rows),
        )

    def order_detail(self, digest: str) -> OrderDetail:
        """One order and its take, or 404 when it is unknown or expired."""
        order = self.orders.get(digest, self.clock())
        if order is None:
            raise NotFoundError(f"unknown or expired order {digest!r}")
        take = self.orders.take_for(digest)
        return OrderDetail(
            network=self.params.network_id,
            order=self._order_view(digest, order),
            take=None if take is None else self._take_view(take_id(take), take),
        )

    def submit_order(self, order: Order) -> OrderAccepted:
        """Verify and publish a signed order in the in-memory book."""
        digest = self.orders.add(order, self.params, self.clock())
        return OrderAccepted(network=self.params.network_id, order_id=digest)

    def submit_take(self, digest: str, take: Take) -> TakeAccepted:
        """Attach a signed take to an open order.

        Three things happen before the take is recorded, in this order. First its
        own signature and fields, so a junk take is refused before this node
        touches the network. Then the wall-clock safety rule: the SCCP leg must
        expire before the ETH leg with the environment's margin. The maker checks
        that again before locking ZQWX, but rejecting an obviously unsafe take at
        admission keeps a malicious taker from filling the book with traps.
        Then, if this node has an Ethereum endpoint configured, the ETH leg
        itself -- see :meth:`_verify_take_lock`.
        """
        if take.order_id != digest:
            raise ProtocolError(f"take names order {take.order_id!r}, not the route's {digest!r}")
        assert self.bridge is not None  # set in __post_init__
        now = self.clock()
        verify_take(take, self.params, now)
        blocks_until_eth = max(0, (take.eth_timelock - now) // self.params.target_block_seconds)
        if take.sccp_timelock_height <= self.height:
            raise ProtocolError(
                f"SCCP timelock {take.sccp_timelock_height} is not after the tip {self.height}"
            )
        safe_max = self.height + blocks_until_eth - self.bridge.sccp_margin
        if take.sccp_timelock_height > safe_max:
            raise ProtocolError(
                f"SCCP timelock {take.sccp_timelock_height} is not before the ETH timelock; "
                f"the safe maximum is {safe_max}"
            )
        self._verify_take_lock(take, now)
        admitted = self.orders.take(take, self.params, now)
        return TakeAccepted(network=self.params.network_id, take_id=admitted)

    def _verify_take_lock(self, take: Take, now: int) -> None:
        """Check a take's Ethereum leg when this node can reach an endpoint.

        A take is otherwise only a signature: ``eth_tx_hash`` is the taker's
        claim to have locked ``order.want_amount`` wei under ``hashlock``, and
        nothing in the take proves it. A maker that locks ZQWX against a hashlock
        nobody funded has given the ZQWX away, so a node that *can* ask Ethereum
        does: the receipt must be deep enough, from ``taker_eth`` to the contract,
        and the lock it names must read back with the maker as beneficiary and
        the take's terms. The maker's wallet repeats this before locking; this is
        the earlier refusal, so the book does not carry unfunded takes at all.

        With no ``SCCP_ETH_RPC_URL`` (or no contract) this returns without a
        check. Consensus must not depend on a third-party RPC, and a node that
        cannot see Ethereum must still relay what it cannot disprove -- but it is
        then the maker's job to verify, which the wallet and CLI both do.

        Fail-closed by design: a configured endpoint that is unreachable, behind
        or answers something unexpected refuses the take rather than admitting
        it. A taker who is early can ask again.
        """
        assert self.bridge is not None  # set in __post_init__
        rpc_url = self.bridge.rpc_url
        contract = self.bridge.contract
        if rpc_url is None or contract is None:
            return
        order = self.orders.get(take.order_id, now)
        if order is None:
            # Not this method's error to report: ``OrderBook.take`` rejects an
            # unknown order with the message a caller expects.
            return
        try:
            verify_lock_receipt(
                rpc_url,
                contract,
                take.eth_tx_hash,
                confirmations=self.bridge.confirmations,
                depositor=take.taker_eth,
                beneficiary=order.maker_eth,
                hashlock=take.hashlock,
                timelock=take.eth_timelock,
                amount=int(order.want_amount),
            )
        except EthBridgeError as exc:
            raise OrderError(f"the take's Ethereum lock does not check out: {exc}") from exc

    def cancel_order(self, digest: str, cancel: Cancel) -> OrderCancelled:
        """Apply a maker's signed withdrawal to this node's book.

        The signed object is what makes this safe without an operator
        credential: only the maker's hybrid key can produce one for the maker's
        order. An order that already carries a take is refused, because the
        taker's ETH is locked against it -- the swap must finish or expire (see
        :meth:`sccp.bridge.orders.OrderBook.withdraw`).
        """
        if cancel.order_id != digest:
            raise ProtocolError(
                f"cancel names order {cancel.order_id!r}, not the route's {digest!r}"
            )
        outcome = self.orders.withdraw(cancel, self.params, self.clock())
        if outcome is WithdrawOutcome.TAKEN:
            raise OrderError(
                "that order already has a taker; a taken order runs to its claim or its timelock"
            )
        return OrderCancelled(
            network=self.params.network_id,
            order_id=digest,
            removed=outcome is WithdrawOutcome.REMOVED,
        )

    def apply_cancel(self, cancel: Cancel) -> bool:
        """Apply a relayed cancel; return whether this node's book changed.

        Gossip has no useful error channel here: a relayed cancel may name an
        order this node never saw, the maker's own copy may arrive after the
        order was already dropped, or the signature may be junk. All three are
        no-ops. A cancel for a taken order is refused inside the book, which is
        what stops a maker from stranding a taker's locked ETH -- relayed as
        well, because refusing it here would let one bad cancel raise out of
        ``apply_gossip`` and cost every later envelope in the batch.
        """
        try:
            outcome = self.orders.withdraw(cancel, self.params, self.clock())
        except OrderError:
            return False
        return outcome is WithdrawOutcome.REMOVED

    def htlc(self, htlc_id: str) -> HtlcView:
        """One HTLC by id, whether locked, claimed or refunded."""
        record = self.chain.state.htlcs.get(htlc_id)
        if record is None:
            raise NotFoundError(f"unknown htlc {htlc_id!r}")
        return self._htlc_view(record)

    def htlcs(self, address: str | None = None, hashlock: str | None = None) -> HtlcList:
        """HTLCs filtered by participant or hashlock, newest first.

        The wallet uses the account form after reload to find the lock a maker
        created for it; the order book uses the hashlock form to recognise the
        second leg of a take. Both are read-only projections of consensus state.
        """
        if address is not None and not validate_address(address, self.params):
            raise AddressError(f"{address!r} is not a {self.params.network_id} address")
        records = [
            record
            for record in self.chain.state.htlcs.values()
            if (address is None or address in (record.sender, record.beneficiary))
            and (hashlock is None or record.hashlock == hashlock)
        ]
        records.sort(key=lambda record: (record.created_at_height, record.htlc_id), reverse=True)
        return HtlcList(
            network=self.params.network_id,
            htlcs=tuple(self._htlc_view(record) for record in records),
        )

    def account(self, address: str) -> AccountView:
        """Balance, nonce and registration for ``address``."""
        if not validate_address(address, self.params):
            raise AddressError(f"{address!r} is not a {self.params.network_id} address")
        account = self.chain.state.account(address)
        return AccountView(
            network=self.params.network_id,
            address=address,
            balance=account.balance,
            immature=account.immature,
            total=account.total,
            nonce=account.nonce,
            engine=account.engine,
            variant=account.variant,
            assets=dict(sorted(account.assets.items())),
            immature_assets=dict(sorted(account.immature_assets.items())),
            public_key=account.public_key,
            banned_until=account.banned_until,
            clock_witness=address in self.chain.state.witnesses,
            htlcs=self.htlcs(address).htlcs,
        )

    def _pool_view(self, pool_id: str) -> PoolView:
        """Project one ledger pool onto the API's nullable-asset shape."""
        pool = self.chain.state.pools[pool_id]
        return PoolView(
            pool_id=pool.pool_id,
            network=self.params.network_id,
            asset_a=pool.asset_a or None,
            asset_b=pool.asset_b or None,
            reserve_a=pool.reserve_a,
            reserve_b=pool.reserve_b,
            total_shares=pool.total_shares,
            fee_bps=self.params.dex_fee_bps,
            shares=dict(sorted(pool.shares.items())),
        )

    def pools(self) -> PoolList:
        """Every DEX pool, ordered by pool id."""
        return PoolList(
            network=self.params.network_id,
            pools=tuple(self._pool_view(pool_id) for pool_id in sorted(self.chain.state.pools)),
        )

    def pool(self, pool_id: str) -> PoolView:
        """One pool by id, or 404 when the chain has not created it."""
        if pool_id not in self.chain.state.pools:
            raise NotFoundError(f"unknown pool {pool_id!r}")
        return self._pool_view(pool_id)

    def _token_approved(self, record: TokenRecord) -> bool:
        """Whether this node's operator put the token in its approved registry."""
        approved = self.approved_tokens
        if approved is None:
            return True
        return bool(
            {
                record.name,
                record.ticket or "",
                record.token_id,
            }
            & approved
        )

    def _token_view(self, name: str) -> TokenView:
        """Project one registered token and its minted supply onto the API shape."""
        record = self.chain.state.tokens[name]
        variant = record.variant
        assert variant.asset is not None
        return TokenView(
            name=record.name,
            ticket=record.ticket,
            network=self.params.network_id,
            asset=variant.asset,
            token_id=record.token_id,
            approved=self._token_approved(record),
            symbol=variant.symbol,
            display_name=variant.display_name,
            rules=variant.rules,
            ruleset=variant.ruleset,
            start_fen=variant.start_fen,
            decimals=variant.decimals,
            subsidy=variant.subsidy,
            initial_supply=record.initial_supply,
            halving_interval=variant.halving_interval,
            max_supply=variant.max_supply,
            min_plies=variant.min_plies,
            opening_book=variant.opening_book,
            time_control_initial_ms=variant.time_control_initial_ms,
            time_control_increment_ms=variant.time_control_increment_ms,
            time_control_delay_ms=variant.time_control_delay_ms,
            time_control_first_moves=variant.time_control_first_moves,
            time_control_periods=variant.time_control_periods,
            openings=variant.openings,
            owner=record.owner,
            registered_at_height=record.registered_at_height,
            minted=self.chain.state.minted_assets.get(variant.asset, 0),
        )

    def tokens(self) -> TokenList:
        """Every chain-registered token, ordered by variant name."""
        return TokenList(
            network=self.params.network_id,
            tokens=tuple(self._token_view(name) for name in sorted(self.chain.state.tokens)),
        )

    def _token_record(self, reference: str) -> TokenRecord:
        """Resolve a token reference to its consensus record.

        The registration ticket and the network-assigned token id are unique by
        construction, which is what makes the manual lookup in a wallet
        deterministic. Display names and tickers are not unique; a repeated
        name or ticker resolves only when exactly one token on the chain carries
        it, and is otherwise reported as ambiguous. Internal variant names are
        kept for miners and for tokens registered before tickets existed.
        """
        registry = self.chain.state.tokens
        if reference in registry:
            return registry[reference]
        record = self.chain.state.token_by_ticket(reference)
        if record is not None:
            return record
        record = self.chain.state.token_by_id(reference)
        if record is not None:
            return record
        matches = [
            token
            for token in registry.values()
            if token.variant.symbol == reference or token.variant.display_name == reference
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise NotFoundError(
                f"token reference {reference!r} is ambiguous; "
                "use a ticket, token id or the internal variant name"
            )
        raise NotFoundError(f"unknown token {reference!r}")

    def token(self, reference: str) -> TokenView:
        """One token by ticket, token id, internal variant name, name or ticker."""
        return self._token_view(self._token_record(reference).name)

    def token_overview(self, reference: str, *, transaction_limit: int = 50) -> TokenOverview:
        """One token, its largest holders, newest transactions and top miners.

        Holders are read from the adopted state, including immature coinbase
        value because it is already owned. Transactions are scanned from block
        bodies on the adopted branch; a node that has snapshotted bodies away
        reports the chain it still holds. Miners are ranked by the number of
        that token's proofs their blocks carried, then by games they won.
        """
        record = self._token_record(reference)
        view = self._token_view(record.name)
        asset = view.asset
        state = self.chain.state

        all_holders: list[TokenHolderView] = []
        for address, account in state.accounts.items():
            balance = account.assets.get(asset, 0)
            immature = account.immature_assets.get(asset, 0)
            total = balance + immature
            if total > 0:
                all_holders.append(
                    TokenHolderView(
                        address=address,
                        balance=balance,
                        immature=immature,
                        total=total,
                    )
                )
        all_holders.sort(key=lambda holder: (-holder.total, holder.address))

        touches: list[TokenTransactionView] = []
        for stored in reversed(self.chain.main_chain()):
            for tx in reversed(stored.block.transactions):
                if not _token_transaction_matches(tx, record, state):
                    continue
                touches.append(
                    TokenTransactionView.model_validate(
                        {
                            "txid": txid(tx),
                            "height": stored.height,
                            "block_hash": stored.block_hash,
                            "type": tx.type,
                            "from": tx.sender,
                            "fee": tx.fee,
                            "payload": dict(tx.payload),
                        }
                    )
                )
        transaction_total = len(touches)

        proof_counts: dict[str, int] = {}
        win_counts: dict[str, int] = {}
        for proof in state.proofs.values():
            if proof.variant != record.name:
                continue
            miner = proof.miner or proof.winner
            proof_counts[miner] = proof_counts.get(miner, 0) + 1
            win_counts[proof.winner] = win_counts.get(proof.winner, 0) + 1
        miners = [
            TokenMinerView(
                address=address,
                proofs=proof_counts.get(address, 0),
                wins=win_counts.get(address, 0),
            )
            for address in set(proof_counts) | set(win_counts)
        ]
        miners.sort(key=lambda miner: (-miner.proofs, -miner.wins, miner.address))

        return TokenOverview(
            network=self.params.network_id,
            token=view,
            holders=tuple(all_holders[:10]),
            holder_count=len(all_holders),
            transactions=tuple(touches[:transaction_limit]),
            transaction_total=transaction_total,
            miners=tuple(miners[:10]),
        )

    def epoch(self, epoch: int) -> EpochView:
        """The beacon, roster and reveals the chain recorded for ``epoch``.

        A beacon seeded into :attr:`beacons` (by a relay config or a test) is
        served even before the chain opens the epoch, which is what a node that
        follows an external beacon source needs.

        The roster is exactly the chain's roster: every field comes from the
        epoch record, which is consensus state, so a relay that follows this view
        pairs the matchups the chain will settle.
        """
        record = self.chain.state.epochs.get(epoch)
        seeded = self.beacons.get(epoch)
        if record is None and seeded is None:
            raise NotFoundError(f"epoch {epoch} has not been opened by this chain")
        beacon = record.beacon if record is not None and record.beacon is not None else seeded
        roster = dict(record.roster) if record is not None else {}
        return EpochView(
            epoch=epoch,
            network=self.params.network_id,
            beacon=beacon,
            roster_root=record.roster_root if record is not None else "",
            roster=roster,
            availability=dict(record.availability) if record is not None else {},
            quotas=dict(record.quotas) if record is not None else {},
            matchable=record.matchable if record is not None else False,
            ended_at_height=record.ended_at_height if record is not None else None,
        )

    def beacon(self, epoch: int) -> Beacon:
        """Just the beacon for ``epoch`` (404 when the chain has none)."""
        view = self.epoch(epoch)
        if view.beacon is None:
            raise NotFoundError(f"epoch {epoch} has no beacon")
        return view.beacon

    def drand_round(self, round_number: int) -> DrandRound:
        """A verified quicknet round, from cache when this node has fetched it.

        Serving it at all is the point: a miner that cannot reach drand still
        needs the round to build the block that opens an epoch, and trusting a
        peer for it is safe precisely because the node verified the signature
        before it cached the answer.
        """
        if self.drand is None:
            raise NotFoundError(
                f"this node has no drand feed configured, so round {round_number} is unavailable"
            )
        return self.drand.round(round_number)

    def difficulty(self) -> DifficultyView:
        """The tip's target plus the retarget boundary history."""
        current = self.chain.state.difficulty
        wins = current.wins_required if current else self.params.wins_required
        seal = current.seal_bits if current else self.params.seal_bits
        interval = self.params.retarget_interval
        history: list[DifficultyPoint] = []
        for stored in self.chain.main_chain():
            header = stored.header
            boundary = header.height % interval == 0
            changed = bool(history) and (
                history[-1].wins_required != header.wins_required
                or history[-1].seal_bits != header.seal_bits
            )
            if boundary or changed or not history:
                history.append(
                    DifficultyPoint(
                        height=header.height,
                        wins_required=header.wins_required,
                        seal_bits=header.seal_bits,
                    )
                )
        return DifficultyView(
            network=self.params.network_id,
            height=self.height,
            wins_required=wins,
            seal_bits=seal,
            retarget_interval=interval,
            retarget_enabled=self.params.retarget_enabled,
            history=tuple(history[-16:]),
        )

    def _rating_ledger(self) -> RatingLedger:
        """The derived ratings at the tip, replayed only when the tip moves.

        Rebuilding walks every block and is cheap, but the explorer polls this
        route, and a cache keyed by the tip hash cannot go stale: a reorg or a
        new block changes the key, and replaying an unchanged chain is pure.

        The key is read once, before the replay, and stored with the ledger (see
        :meth:`_minted_subsidy`): reading ``tip_hash`` again after the walk could
        cache a pre-block ledger under the post-block tip, which the docstring
        above would then promise cannot happen (audit D-10).
        """
        tip_hash = self.chain.tip_hash
        cached = self._ratings
        if cached is not None and cached[0] == tip_hash:
            return cached[1]
        ledger = build_ledger(self.chain)
        self._ratings = (tip_hash, ledger)
        return ledger

    def _miner_rating_view(self, miner: MinerRating) -> MinerRatingView:
        """Project one ledger row onto the leaderboard shape."""
        return MinerRatingView(
            address=miner.address,
            rank=miner.rank,
            rating=_rounded(miner.rating),
            deviation=_rounded(miner.deviation),
            volatility=_rounded_volatility(miner.volatility),
            games=miner.games,
            wins=miner.wins,
            draws=miner.draws,
            losses=miner.losses,
            variant=self.chain.state.account(miner.address).variant,
            provisional=miner.provisional,
            last_epoch=miner.last_epoch,
            last_height=miner.last_height,
        )

    def ratings(self, *, limit: int = 100) -> RatingsView:
        """Derived Glicko-2 ratings for every rated miner (``GET /v1/ratings``).

        The numbers come from settled proofs only: a miner cannot announce a
        rating, and no transaction or block field carries one. A node that has
        not yet synced a proof simply has a shorter game list to replay.
        """
        ledger = self._rating_ledger()
        current = ledger.ratings
        return RatingsView(
            network=self.params.network_id,
            height=self.height,
            tip_hash=self.tip_hash,
            rated_epochs=ledger.rated_epochs,
            games=ledger.games,
            miners=tuple(self._miner_rating_view(miner) for miner in ledger.miners[:limit]),
            distribution=RatingDistribution(
                buckets=tuple(
                    RatingBucketView(
                        label=bucket.label,
                        low=bucket.low,
                        high=bucket.high,
                        count=bucket.count,
                    )
                    for bucket in rating_buckets(current)
                ),
                rated=len(current),
                mean=_rounded(rating_mean(current)),
                median=_rounded(rating_median(current)),
            ),
        )

    def miner_rating(self, address: str) -> MinerRatingDetail:
        """One miner's rating and its history (``GET /v1/ratings/{address}``).

        An address with no settled game returns the prior rather than a 404, so
        a freshly registered miner's page has something honest to show. The
        history is one point per epoch the miner played in, plus the tip if it
        has been idle since, which is what the explorer plots.
        """
        if not validate_address(address, self.params):
            raise AddressError(f"{address!r} is not a {self.params.network_id} address")
        ledger = self._rating_ledger()
        found = ledger.find(address)
        if found is None:
            return MinerRatingDetail(
                network=self.params.network_id,
                address=address,
                rating=DEFAULT_RATING,
                deviation=DEFAULT_DEVIATION,
                volatility=DEFAULT_VOLATILITY,
                games=0,
                wins=0,
                draws=0,
                losses=0,
                variant=self.chain.state.account(address).variant,
                provisional=True,
            )
        return MinerRatingDetail(
            network=self.params.network_id,
            address=found.address,
            rank=found.rank,
            rating=_rounded(found.rating),
            deviation=_rounded(found.deviation),
            volatility=_rounded_volatility(found.volatility),
            games=found.games,
            wins=found.wins,
            draws=found.draws,
            losses=found.losses,
            variant=self.chain.state.account(found.address).variant,
            provisional=found.provisional,
            last_epoch=found.last_epoch,
            last_height=found.last_height,
            history=tuple(
                RatingPointView(
                    epoch=point.epoch,
                    height=point.height,
                    rating=_rounded(point.rating),
                    deviation=_rounded(point.deviation),
                    volatility=_rounded_volatility(point.volatility),
                    games=point.games,
                    wins=point.wins,
                    draws=point.draws,
                    losses=point.losses,
                )
                for point in found.history
            ),
        )

    def mempool_view(self) -> MempoolView:
        """Pending txids and proof ids, never the bodies."""
        return MempoolView(
            network=self.params.network_id,
            transactions=tuple(sorted(self.mempool.transactions)),
            proofs=tuple(sorted(self.mempool.proofs)),
        )

    def policy_view(self) -> NodePolicy:
        """This node's admission policy: what it holds, and how fast it accepts.

        None of these values are consensus and none are in ``/v1/params``: two
        nodes on one network accept the same blocks while disagreeing about how
        much unconfirmed work to keep or how many writes one client may make.
        """
        return NodePolicy(
            network=self.params.network_id,
            min_fee=self.params.min_fee,
            fee_per_byte=self.mempool.fee_per_byte,
            max_mempool_bytes=self.mempool.max_bytes,
            max_proof_bytes=self.mempool.max_proof_bytes,
            max_pending_per_sender=self.mempool.max_per_sender,
            max_request_bytes=MAX_REQUEST_BYTES,
            write_rate_per_second=self.guard.rate,
            write_burst=self.guard.burst,
            read_rate_per_second=self.read_guard.rate,
            read_burst=self.read_guard.burst,
        )

    def game(self, game_hash: str) -> GameView:
        """The proof status for ``game_hash``."""
        record = self.chain.state.proofs.get(game_hash)
        if record is not None:
            transcript = self._transcript_for_game(game_hash)
            return GameView(
                game_hash=game_hash,
                network=self.params.network_id,
                proof_id=record.proof_id,
                match_id=transcript.certificate.match_id if transcript else None,
                winner=record.winner,
                variant=record.variant,
                height=record.height,
            )
        for proof in self.mempool.proofs.values():
            if proof.game_hash == game_hash:
                return GameView(
                    game_hash=game_hash,
                    network=self.params.network_id,
                    proof_id=proof.proof_id,
                    match_id=proof.match_id,
                    winner=proof.winner,
                    variant=proof.variant,
                    in_mempool=True,
                )
        raise NotFoundError(f"unknown game {game_hash!r}")

    def game_pgn(self, game_hash: str) -> GamePgn:
        """The PGN the proof for ``game_hash`` carries.

        The moves live in the proof body, not in the ledger, so this is the one
        route that can print a game the node has no transcript for. A node that
        snapshotted the block away still knows the game settled but cannot quote
        it, which is a 404 with a reason, never an empty PGN.
        """
        record = self.chain.state.proofs.get(game_hash)
        if record is not None:
            proof = self._proof_for_record(record.height, game_hash)
            if proof is None:
                raise NotFoundError(
                    f"this node no longer holds the block body for game {game_hash!r}"
                )
            return GamePgn(game_hash=game_hash, network=self.params.network_id, pgn=proof.pgn)
        for proof in self.mempool.proofs.values():
            if proof.game_hash == game_hash:
                return GamePgn(game_hash=game_hash, network=self.params.network_id, pgn=proof.pgn)
        raise NotFoundError(f"unknown game {game_hash!r}")

    def games(
        self,
        *,
        limit: int = 25,
        before_height: int | None = None,
        before_game_hash: str | None = None,
    ) -> GameList:
        """Recent settled games, newest first, preceded by the proofs in the pool.

        ``before_height`` pages backwards from a settle height. A block can hold
        more than one proof, so ``before_game_hash`` is the tie-break: pass the
        last row's height and hash together and a page boundary inside a block
        cannot repeat or skip a game. Either cursor on its own still works,
        which is what keeps older clients and links valid.

        Pending proofs only appear on the first page because they have no
        height to page by, but ``total`` and ``pending`` count them on every
        page: they describe the whole chain, not the rows returned by this
        call. Each row is described from the proof itself when this node still
        holds the block, which is what lets an explorer show result,
        termination and ply count without a second request.
        """
        by_height = {stored.height: stored for stored in self.chain.main_chain()}
        # A block that is being ingested is in the ledger before the mempool has
        # forgotten its proofs, so for that window a proof is both settled and
        # pending. The ledger wins: a game that has settled is not also waiting
        # (audit D-10).
        settled_games = self.chain.state.proofs
        live_pending = [
            proof for proof in self.mempool.proofs.values() if proof.game_hash not in settled_games
        ]
        pending_count = len(live_pending)
        pending: list[GameSummary] = []
        if before_height is None:
            pending = [_pending_summary(proof) for proof in live_pending]
        settled: list[GameSummary] = []
        for record in sorted(
            self.chain.state.proofs.values(), key=lambda item: (-item.height, item.game_hash)
        ):
            if before_height is not None and not _before_game_cursor(
                record.height, record.game_hash, before_height, before_game_hash
            ):
                continue
            if len(settled) >= limit:
                break
            settled.append(
                _settled_summary(
                    record,
                    _proof_in(by_height.get(record.height), record.game_hash),
                )
            )
        return GameList(
            network=self.params.network_id,
            total=len(self.chain.state.proofs) + pending_count,
            pending=pending_count,
            wins_only=True,
            games=(*pending, *settled),
        )

    def _proof_for_record(self, height: int, game_hash: str) -> WinProof | None:
        """Find the full proof in its block, if this node still has that block."""
        stored = self.chain.block_at_height(height)
        if stored is None:
            return None
        for proof in stored.block.proofs:
            if proof.game_hash == game_hash:
                return proof
        return None

    def match(self, match_id: str) -> MatchInfo:
        """Transcript metadata for ``match_id``, from the chain or the cache."""
        transcript = self._cached_transcript(match_id)
        record = self.chain.state.matches.get(match_id)
        if record is None and transcript is None:
            raise NotFoundError(f"unknown match {match_id!r}")
        certificate = transcript.certificate if transcript is not None else None
        if record is not None:
            epoch, round_number, seats = record.epoch, record.round, record.seats
        else:
            if certificate is None:  # pragma: no cover - guarded above
                raise NotFoundError(f"unknown match {match_id!r}")
            epoch, round_number = certificate.epoch, certificate.round
            seats = (certificate.white, certificate.black)
        return MatchInfo(
            match_id=match_id,
            network=self.params.network_id,
            epoch=epoch,
            round=round_number,
            seats=seats,
            variant=certificate.variant if certificate is not None else "standard",
            certificate=certificate,
            transcript=transcript,
        )

    def transaction(self, digest: str) -> TransactionRecord:
        """Where a transaction is, and what it said.

        The record carries the decoded ``body`` -- the transaction's own payload
        -- because a wallet reconciling its history would otherwise need the block
        or the pool entry for a second request. A transaction the pool still holds
        is answered from the pool (``in_mempool`` true, no height); one that is
        only in a block is answered with its height and block hash, from the
        per-node :class:`~sccp.node.txindex.TransactionIndex` rather than by
        hashing a whole chain per request.
        """
        entry = self.mempool.transactions.get(digest)
        if entry is not None:
            return TransactionRecord(
                txid=digest,
                network=self.params.network_id,
                type=entry.tx.type,
                in_mempool=True,
                body=dict(entry.tx.payload),
            )
        location = self.tx_index.locate(self.chain, digest)
        if location is None:
            raise NotFoundError(f"unknown transaction {digest!r}")
        item = location.transaction
        return TransactionRecord(
            txid=digest,
            network=self.params.network_id,
            type=item.type,
            height=location.height,
            block_hash=location.block_hash,
            body=dict(item.payload),
        )

    # -- light client -------------------------------------------------------

    def headers(self, *, from_height: int = 0, limit: int = 500) -> HeaderPage:
        """A contiguous run of headers, lowest first (``GET /v1/headers``).

        This route decides *which* headers to hand over; it does not ask the
        caller to trust them. The client verifies each one against the network's
        pinned genesis and the header before it, so a node that serves a wrong
        header costs the client one refused page, not a wrong answer. A
        ``from_height`` past the tip is an empty page that still reports the real
        ``tip_height``, which is how a client learns it is caught up.

        ``genesis_hash`` repeats the network's anchored block on every page. It
        is informational: the client's own pinned genesis is what it verifies
        against, so this field can only help an operator notice it is talking to
        the wrong chain, never convince a client of one.
        """
        main = self.chain.main_chain()
        window = main[from_height : from_height + limit]
        return HeaderPage(
            network=self.params.network_id,
            genesis_hash=main[0].block_hash if main else ZERO_HASH,
            tip_height=self.height,
            headers=tuple(stored.block.header for stored in window),
        )

    def state_proof(self, key: str) -> StateProofView:
        """A membership or absence proof for one ledger key.

        Taken against the tip's state root and the tip itself, so the root and
        the block hash in the document are the pair a client checks against the
        header it verified. The value is sent as the JSON the leaf commits to,
        and the client re-canonicalises it before hashing: this route never gets
        to say what the bytes were.
        """
        stored = self.chain.tip
        value, proof, root = self.chain.state.state_proof(key)
        if root != stored.block.header.state_root:
            raise SccpError(
                f"the state root for {key!r} is {root}, the tip header commits to "
                f"{stored.block.header.state_root}"
            )
        leaf = None
        if proof.leaf is not None:
            leaf = StateProofLeaf(
                key=proof.leaf.key.decode("utf-8"),
                value=json.loads(proof.leaf.value),
                path=proof.leaf.path.hex(),
                digest=proof.leaf.digest.hex(),
            )
        branch = None
        if proof.branch is not None:
            nbits, prefix, left, right = proof.branch
            branch = StateProofBranch(
                nbits=nbits,
                prefix_hex=prefix.to_bytes((nbits + 7) // 8, "big").hex(),
                left=left.hex(),
                right=right.hex(),
            )
        return StateProofView(
            network=self.params.network_id,
            key=key,
            height=stored.height,
            block_hash=stored.block_hash,
            state_root=root,
            value=None if value is None else json.loads(value),
            leaf=leaf,
            branch=branch,
            steps=tuple(
                StateProofStep(nbits=nbits, sibling=sibling.hex()) for nbits, sibling in proof.steps
            ),
        )

    def body_proof(self, digest: str) -> BodyProofView:
        """Where ``digest`` sits in the body of the block that carries it.

        ``digest`` is a transaction id or a proof id; both are body items, in the
        order ``[coinbase_txid, txids..., proof_ids...]`` that ``merkle_root``
        commits to. The root is recomputed here and checked against the header
        before it is sent, so the document cannot disagree with the header the
        client is about to verify it against.

        The scan compares ids as it goes and hashes nothing until it has a hit:
        one body per request, not one body per scanned block. That bound is what
        keeps this route cheap enough to sit behind the read guard rather than
        being the way *around* it.
        """
        for stored in reversed(self.chain.main_chain()):
            index = _body_index(stored.block, digest)
            if index is None:
                continue
            items = _body_items(stored.block)
            root = body_root(items)
            if root != stored.block.header.merkle_root:
                raise SccpError(
                    f"the body of block {stored.height} hashes to {root}, the header "
                    f"commits to {stored.block.header.merkle_root}"
                )
            return BodyProofView(
                network=self.params.network_id,
                txid=digest,
                height=stored.height,
                block_hash=stored.block_hash,
                merkle_root=root,
                index=index,
                count=len(items),
                path=body_merkle_path(items, index),
            )
        raise NotFoundError(f"unknown transaction or proof {digest!r}")

    def peers_view(self) -> tuple[PeerView, ...]:
        """Every known peer, sorted by URL."""
        return tuple(
            PeerView(
                network=self.params.network_id,
                url=record.url,
                address=record.address,
                height=record.height,
                failures=record.failures,
                banned_until=record.banned_until,
                last_seen=record.last_seen,
                trusted=record.trusted,
            )
            for record in self.peers.snapshot()
        )

    def add_peer(self, url: str, *, trusted: bool = False) -> PeerRecord:
        """Add a peer to the table, optionally as one the operator named.

        ``trusted=True`` is what ``sccp node run --peer`` passes: that peer is
        exempt from the private-address rule, is never aged out and is the only
        kind of peer gossip is relayed to.
        """
        return self.peers.add(url, now=self.clock(), trusted=trusted)

    def transcript(self, match_id: str) -> Transcript:
        """The full transcript for ``match_id``, when the node has seen it."""
        transcript = self._cached_transcript(match_id)
        if transcript is None:
            raise NotFoundError(f"no transcript for match {match_id!r}")
        return transcript

    def _cached_transcript(self, match_id: str) -> Transcript | None:
        """The cached transcript for ``match_id``, read under the write lock.

        ``add_transcript`` can insert from a request thread while this runs
        (audit D-10); a single ``get`` is atomic even unlocked, but taking the
        lock costs nothing here and keeps every reader of the dict identical.
        """
        with self.write_lock:
            return self.transcripts.get(match_id)

    def _transcript_for_game(self, game_hash: str) -> Transcript | None:
        """The cached transcript for ``game_hash``, if one was added for it.

        The dict is copied before the scan: ``add_transcript`` can insert from a
        request thread, and iterating a dict that grows is a ``RuntimeError``,
        not a stale read (audit D-10).
        """
        with self.write_lock:
            candidates = list(self.transcripts.values())
        for transcript in candidates:
            if transcript.result.game_hash == game_hash:
                return transcript
        return None

    # -- writes -------------------------------------------------------------

    def submit_transaction(self, tx: Transaction) -> TxAccepted:
        """Admit a signed transaction and return its txid."""
        if tx.network != self.params.network_id:
            raise ProtocolError(
                f"transaction is for {tx.network!r}, this node is {self.params.network_id!r}"
            )
        with self.write_lock:
            digest = self.mempool.add_transaction(tx)
        return TxAccepted(network=self.params.network_id, txid=digest)

    def faucet_request(self, address: str, *, client: str, amount: int | None = None) -> FaucetView:
        """Dispense one faucet grant and admit its transfer to the mempool."""
        if self.faucet is None:
            raise FaucetDisabledError(f"the faucet is disabled on {self.params.network_id}")
        with self.write_lock:
            tx = self.faucet.request(address, client=client, amount=amount)
        return FaucetView(
            network=self.params.network_id,
            address=address,
            amount=self.faucet.policy.amount_coins if amount is None else amount,
            txid=txid(tx),
        )

    def announce_proof(self, proof: WinProof) -> ProofAccepted:
        """Admit a win proof after the same checks a block would apply.

        The chess replay is the expensive half of admission -- hundreds of
        milliseconds for a large PGN, and it is the caller's CPU, not ours --
        so it runs *outside* :attr:`write_lock` (audit S-01): the lock is taken
        only long enough to snapshot the pool's projection, released for the
        replay, then taken again for the cheap uniqueness re-check and the
        insert. Ingesting a peer's block while a proof is being replayed
        therefore waits for a dict lookup, not for a whole game. The window that
        opens -- a proof valid against height *h* inserted after a block landed
        -- is one admission already tolerates, because a proof is judged against
        the pool's projection rather than the tip; what the second lock keeps
        true is that one game never enters the pool twice.
        """
        if proof.network != self.params.network_id:
            raise ProtocolError(
                f"proof is for {proof.network!r}, this node is {self.params.network_id!r}"
            )
        with self.write_lock:
            view = self.mempool.proof_view()
        # Expensive, and deliberately unlocked. ``check_proof`` includes the cheap
        # checks, so a duplicate or an over-full pool is refused before the replay
        # rather than after it.
        self.mempool.check_proof(proof, view)
        with self.write_lock:
            proof_id = self.mempool.admit_proof(proof)
        return ProofAccepted(network=self.params.network_id, proof_id=proof_id)

    def add_transcript(self, transcript: Transcript) -> None:
        """Cache a transcript so ``/v1/matches`` can serve it."""
        certificate = transcript.certificate
        if certificate.network != self.params.network_id:
            raise ProtocolError(
                f"transcript is for {certificate.network!r}, "
                f"this node is {self.params.network_id!r}"
            )
        with self.write_lock:
            self.transcripts[certificate.match_id] = transcript

    def ingest_block(self, block: Block, *, now: int | None = None) -> BlockIngest:
        """Validate, store and persist ``block``; re-base the pool on a reorg."""
        with self.write_lock:
            return self._ingest_block(block, now=now)

    def _retire_settled_takes(self, block: Block) -> None:
        """Forget takes whose SCCP leg this block claimed or refunded.

        The book expires a take with its ETH leg, which is the right backstop but
        the wrong lifetime once the swap has settled: a maker whose ZQWX was
        claimed (or whose lock expired unused) would otherwise wait up to a week
        to withdraw or re-post. Consensus is authoritative, so the record's status
        after the block is what decides -- a claim and a refund are told apart
        here, because a filled order must leave the book while a refunded one may
        stay.

        A reorg does not resurrect a retired take. The book is off-consensus and
        the maker can re-post; the ETH leg's own expiry is still the outer bound.
        """
        claimed: set[str] = set()
        refunded: set[str] = set()
        for transaction in block.transactions:
            if transaction.type not in CLOSES_HTLC:
                continue
            record = self.chain.state.htlcs.get(str(transaction.payload.get("htlc_id")))
            if record is None:
                continue
            # The book keys a take by the hash lock the taker named, because that
            # is the only part of the lock the two chains share.
            target = claimed if record.status is HtlcStatus.CLAIMED else refunded
            target.add(record.hashlock)
        self.orders.retire_swaps(claimed=claimed, refunded=refunded)

    def _already_ingested(self, digest: str) -> bool:
        """Whether this node holds ``digest`` *and* has persisted it.

        Every peer that has a block sends it, so four miners on one height are
        four copies of the same block. ``chain.has`` alone is not the answer: a block
        reached through the orphan pool is connected by its parent's ingest and
        never persisted itself, and that write is still owing when its duplicate
        arrives.
        """
        if not self.chain.has(digest):
            return False
        storage = self.storage
        return storage is None or storage.has_block(digest)

    def _ingest_block(self, block: Block, *, now: int | None = None) -> BlockIngest:
        if block.header.network != self.params.network_id:
            raise ProtocolError(
                f"block is for {block.header.network!r}, this node is {self.params.network_id!r}"
            )
        digest = block_hash(block.header)
        if self._already_ingested(digest):
            # Everything below is what a *new* block needs -- the write, the pool
            # re-base and its projection copy, the index sync, the side tables --
            # and seconds of ``write_lock`` that every reader queues behind.
            return BlockIngest(
                hash=digest,
                height=block.header.height,
                accepted=True,
                duplicate=True,
            )
        duplicate = self.chain.has(digest)
        reorg = self.chain.add_block(block, now=now)
        stored = self.chain.get(digest)
        if stored is None:
            # The parent is unknown, so the block waits in the orphan pool and
            # the peer is not penalised: gossip order is not a promise.
            return BlockIngest(
                hash=digest,
                height=block.header.height,
                accepted=False,
                duplicate=duplicate,
            )
        if reorg is not None:
            self._finality_attestations.clear()
        # Persist before reconciling the off-chain side tables: the block is the
        # authoritative change, everything below is derived from it, and a crash
        # in between must not leave the disk behind the ledger (audit D-10,
        # which is also the disk-side half of D-02).
        self._persist(stored)
        self.tx_index.sync(self.chain)
        if reorg is not None:
            self.mempool.rebroadcast(
                reorg.orphaned_transactions,
                reorg.orphaned_proofs,
                tip_state=self.chain.state,
            )
        else:
            self.mempool.reset(self.chain.state)
        # ``reset`` keeps proofs that are still inside their claim window, and a
        # transaction can survive if the same sender has a later pending nonce.
        # Anything this block already included is settled, so drop it explicitly.
        for transaction in block.transactions:
            self.mempool.remove_transaction(txid(transaction))
        for proof in block.proofs:
            self.mempool.remove_proof(proof.proof_id)
        self.mempool.prune(self.height)
        self._prune_finality()
        self._retire_settled_takes(block)
        return BlockIngest(
            hash=digest,
            height=stored.height,
            accepted=True,
            duplicate=duplicate,
            reorged=reorg is not None,
        )

    def persist_snapshot(self) -> int | None:
        """Write the tip state as a snapshot; return its height, or ``None``.

        Snapshots are written in ``_persist`` every ``snapshot_interval`` blocks
        (audit D-06), which on a young or stalled chain can be longer than the
        chain: the node then replays every block on each start, and a
        ``state_of`` for an epoch boundary below the resident window replays from
        genesis. Both are CPU-bound, both hold the GIL, and on a small host both
        starve the request loop long enough for a health check to fail -- so a
        node that is restarted for being unresponsive spends its first half
        minute unable to answer. Writing one on the way out bounds that: the
        snapshot is a cache, checked against the replayed state root on load
        (``restore_chain``), never trusted.
        """
        storage = self.storage
        if storage is None:
            return None
        # Against ingest: the tip state and the height it belongs to have to be
        # the same block's, and the miner may be mid-block in another thread.
        with self.write_lock:
            stored = self.chain.block_at_height(self.chain.height)
            if stored is None:
                return None
            # The tip's state is normally resident, but only a window of states
            # is (audit D-01), and a node that has been mining or serving finality
            # walks has evicted older ones; reconnecting is what ``state_of`` is
            # for and ``save_snapshot`` takes the result as an override.
            storage.save_snapshot(
                stored, state=self.chain.state_of(stored), keep=self.snapshot_keep
            )
        logger.info("wrote a state snapshot at height %d", stored.height)
        return stored.height

    def _persist(self, stored: StoredBlock) -> None:
        if self.storage is None:
            return
        self.storage.save_block(stored, tip=True)
        if stored.height % self.params.snapshot_interval == 0:
            self.storage.save_snapshot(stored, keep=self.snapshot_keep)

    # -- gossip and sync ----------------------------------------------------

    def known_public_key(self, address: str) -> str | None:
        """The registered public key for ``address``, if the ledger knows one."""
        account = self.chain.state.accounts.get(address)
        return account.public_key if account is not None else None

    def apply_gossip(self, envelope: GossipEnvelope, *, signer_key: str | None = None) -> None:
        """Route one verified envelope to the ledger operation it names.

        A ``peer`` envelope is the one kind whose payload has no signature of its
        own -- the URL is only as trustworthy as the sender -- so it is accepted
        only from an identity this node can verify: ``signer_key`` from the
        transport, or the key the ledger registered for the sender. Blocks,
        proofs, transactions and order cancels carry their own signatures and are
        revalidated by the ledger or the book, so an unknown sender may still
        relay those.
        """
        payload = envelope.payload
        if envelope.kind is GossipKind.TRANSACTION:
            self.submit_transaction(Transaction.model_validate(payload.get("transaction")))
        elif envelope.kind is GossipKind.PROOF:
            self.announce_proof(WinProof.model_validate(payload.get("proof")))
        elif envelope.kind is GossipKind.BLOCK:
            self.ingest_block(Block.model_validate(payload.get("block")))
        elif envelope.kind is GossipKind.CANCEL:
            self.apply_cancel(Cancel.model_validate(payload.get("cancel")))
        else:
            if (signer_key or self.known_public_key(envelope.sender)) is None:
                raise GossipError(
                    f"peer envelope from {envelope.sender} is unverifiable: this node has "
                    "no public key for that address"
                )
            url = payload.get("url")
            if not isinstance(url, str) or not url:
                raise GossipError("a peer envelope needs a url")
            self.peers.add(url, address=envelope.sender, now=self.clock())

    def handle_gossip(
        self,
        envelope: GossipEnvelope,
        *,
        peer: str | None = None,
        public_key: str | None = None,
    ) -> GossipResult:
        """Verify, apply and relay an envelope; return the fanout plan.

        The signature is checked whenever the sender's public key is known
        (passed in, or registered in the ledger). Unknown senders may still
        relay blocks, proofs and transactions because those carry their own
        signatures and are re-validated by the ledger; their identity only
        feeds the abuse score. A ``peer`` envelope is the exception: it is only
        accepted from a sender this node can verify, and the URL it names is
        validated before it enters the peer table.

        An object's id is recorded only once this node has applied it. A
        rejected envelope leaves the cache untouched, so the same id can still
        arrive later from a sender whose copy is valid: an id remembered for a
        forgery would make the node drop the genuine article as a duplicate,
        which is a suppression primitive any client can reach through
        ``POST /v1/gossip``.

        Fanout goes to trusted peers only, so a gossiped URL is never a target
        this node pushes traffic at.

        Having computed the plan, this node actually dials it: :func:`broadcast`
        delivers the envelope to those peers, verbatim, concurrently and under
        ``MAX_BROADCAST_CONCURRENCY``. Only an object this node newly applied is
        relayed -- a duplicate is not -- so two nodes that both know an object
        cannot echo it back and forth: each relays an id at most once. Delivery
        failures are recorded against the peer and never raised, because the
        object is already applied here and the client that sent it is owed a
        success, not a report about a third party.
        """
        if envelope.network != self.params.network_id:
            raise GossipError(
                f"envelope is for {envelope.network!r}, this node is {self.params.network_id!r}"
            )
        key = public_key or self.known_public_key(envelope.sender)
        if key is not None:
            verify_envelope(envelope, network=self.params.network_id, public_key=key)
        object_id = object_id_of(envelope.kind, envelope.payload)
        duplicate = not self.gossip.check_and_add(envelope.kind, object_id, now=self.clock())
        if not duplicate:
            try:
                self.apply_gossip(envelope, signer_key=key)
            except (SccpError, ValueError):
                # Whatever the ledger or the book objected to, this node has not
                # applied the object, so the id is not its to remember. Both the
                # node's own errors (SccpError) and a pydantic validation error
                # (ValueError) count as a refusal.
                self.gossip.forget(envelope.kind, object_id)
                raise
        exclude = (peer,) if peer is not None else ()
        targets = choose_fanout(
            self.peers.eligible(now=self.clock()),
            rng=self.rng,
            count=self.fanout,
            exclude=exclude,
        )
        if not duplicate:
            self._relay(envelope, targets)
        return GossipResult(
            network=self.params.network_id,
            kind=str(envelope.kind),
            object_id=object_id,
            duplicate=duplicate,
            fanout=targets,
        )

    def _relay(self, envelope: GossipEnvelope, targets: tuple[str, ...]) -> BroadcastReport | None:
        """Push an applied envelope to ``targets``; ``None`` when nothing was sent.

        The peers in the plan are the only ones dialled, so this cannot be used
        to make the node POST a URL of the caller's choosing: a gossiped peer URL
        is never eligible for fanout (see :meth:`PeerTable.eligible`).
        """
        factory = self.relay_client
        if factory is None or not self.relay_enabled or not targets:
            return None
        report = broadcast(envelope, fanout=targets, client_for=factory)
        now = self.clock()
        for url in report.sent:
            self.peers.record_success(url, now=now)
        for url, _reason in report.failed:
            self.peers.record_failure(url, now=now)
        return report

    def sync_from(self, peer: PeerClient, *, url: str) -> SyncReport:
        """Pull every missing block from ``peer`` and adopt the heavier branch."""
        try:
            document = peer.status()
            if document.get("network") != self.params.network_id:
                raise GossipError(
                    f"peer {url} is on {document.get('network')!r}, "
                    f"this node is {self.params.network_id!r}"
                )
            remote_height = document.get("height")
            if not isinstance(remote_height, int) or isinstance(remote_height, bool):
                raise GossipError(f"peer {url} reported a bad height {remote_height!r}")
            # A pull from a peer on another rule set cannot converge: the first
            # block at an activation height would be rejected, and the node would
            # have spent a sync window learning what status already said
            # (audit D-14). Both checks are refusals *before* planning a pull.
            remote_rules = document.get("rules_hash")
            if (
                isinstance(remote_rules, str)
                and remote_rules
                and remote_rules != self.params.rules_hash
            ):
                raise GossipError(
                    f"peer {url} runs rule set {remote_rules}, this node runs "
                    f"{self.params.rules_hash}; the chains diverge from genesis"
                )
            remote_version = document.get("protocol_version")
            if isinstance(remote_version, int) and remote_version != PROTOCOL_VERSION:
                raise GossipError(
                    f"peer {url} speaks protocol {remote_version}, this node speaks "
                    f"{PROTOCOL_VERSION}; upgrade one of them before syncing"
                )
        except GossipError:
            self.peers.record_failure(url, now=self.clock())
            raise
        start_height = self.height
        start, end = plan_sync(start_height, remote_height, max_blocks=self.max_sync_blocks)
        requested = max(0, end - start + 1)
        adopted = 0
        orphaned = 0
        self.syncing = True
        try:
            blocks = (
                fetch_blocks(
                    peer,
                    start_height=start,
                    end_height=end,
                    max_requests=self.max_sync_requests,
                )
                if requested
                else []
            )
            for block in blocks:
                before = self.height
                try:
                    result = self.ingest_block(block)
                except LedgerError:
                    self.peers.record_failure(url, now=self.clock())
                    raise
                if self.height > before:
                    adopted += 1
                elif not result.accepted:
                    orphaned += 1
        except GossipError:
            self.peers.record_failure(url, now=self.clock())
            raise
        finally:
            self.syncing = False
        self.peers.record_success(url, height=remote_height, now=self.clock())
        return SyncReport(
            peer=url,
            start_height=start_height,
            requested=requested,
            adopted=adopted,
            orphaned=orphaned,
            height=self.height,
            tip_hash=self.tip_hash,
        )


class HttpPeerClient:
    """``PeerClient`` over HTTP, using an injected ``httpx.Client``.

    Passing ``httpx.Client(transport=sccp.transport.ASGITransport(app))`` makes
    the same code talk to an in-process node, which is how the sync tests run
    without opening a port (httpx's own ``ASGITransport`` is async-only).
    """

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.Client | None = None,
        timeout: float = 10.0,
        pinned_address: str | None = None,
        trust_env: bool = True,
    ) -> None:
        # The URL this node is about to fetch is re-checked here, not only when
        # it was learned: a base URL that is not http(s) with a host is refused
        # before a request is made. A private address is allowed at this point
        # because the only way a URL gets here is the operator naming it
        # (``--peer http://127.0.0.1:8645`` is a legitimate replica); gossip
        # URLs are refused earlier, by ``PeerTable.add``.
        self.base_url = validate_peer_url(base_url, allow_private=True)
        if pinned_address is not None and is_private_host(pinned_address):
            raise GossipError(
                f"refusing to pin {self.base_url} to the non-global address {pinned_address}"
            )
        self.pinned_address = pinned_address
        """When set, every request dials this vetted address, not the name."""
        self._client = (
            client
            if client is not None
            else httpx.Client(timeout=timeout, trust_env=trust_env, follow_redirects=False)
        )
        self._owns_client = client is None

    def status(self) -> Mapping[str, object]:
        """Fetch the peer's status document."""
        return self._get_json("/v1/status")

    def block(self, reference: str) -> Mapping[str, object]:
        """Fetch one block by height or hash."""
        return self._get_json(f"/v1/blocks/{reference}")

    def blocks(self, *, limit: int, before_height: int | None = None) -> Mapping[str, object]:
        """Fetch a page of whole blocks, newest first, below ``before_height``."""
        query = f"?limit={limit}"
        if before_height is not None:
            query += f"&before_height={before_height}"
        return self._get_json(f"/v1/blocks/bodies{query}")

    def gossip(self, envelope: Mapping[str, object]) -> Mapping[str, object]:
        """Push one envelope to the peer's ``/v1/gossip``.

        This is the transport the relay uses: one ``POST`` per peer in the
        fanout plan, and the peer's own ``GossipResult`` comes back (audit D-03).
        """
        return self._request_json("POST", "/v1/gossip", body=dict(envelope))

    def _pinned(self, url: str) -> tuple[str, dict[str, str], dict[str, Any]]:
        """Rewrite ``url`` to the pinned address, keeping Host and TLS SNI.

        A discovered peer is dialled by the address this node vetted, not by
        the name it resolved: a second DNS answer cannot move the request.
        ``Host`` carries the original authority so a virtual host still routes,
        and ``sni_hostname`` keeps certificate verification on the name.
        """
        address = self.pinned_address
        assert address is not None
        parts = urlsplit(url)
        netloc = f"[{address}]" if ":" in address else address
        if parts.port is not None:
            netloc = f"{netloc}:{parts.port}"
        rewritten = urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))
        headers = {"host": parts.netloc}
        extensions: dict[str, Any] = {"sni_hostname": parts.hostname}
        return rewritten, headers, extensions

    def _get_json(self, path: str) -> Mapping[str, object]:
        return self._request_json("GET", path)

    def _request_json(
        self, method: str, path: str, *, body: Mapping[str, object] | None = None
    ) -> Mapping[str, object]:
        """One request to ``path``, returning its JSON object.

        Both halves of the peer protocol go through here so the pinned-address
        rewriting and the error mapping are applied once: a push to
        ``/v1/gossip`` is dialled by the vetted address exactly like a pull of
        ``/v1/status``.
        """
        url = f"{self.base_url}{path}"
        verb = "fetch" if method == "GET" else "post"
        headers: dict[str, str] = {}
        extensions: dict[str, Any] = {}
        if self.pinned_address is not None:
            url, headers, extensions = self._pinned(url)
        try:
            response = self._client.request(
                method, url, headers=headers, extensions=extensions, json=body
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise GossipError(f"cannot {verb} {path} from {self.base_url}: {exc}") from exc
        document = response.json()
        if not isinstance(document, Mapping):
            raise GossipError(f"{path} did not return a JSON object")
        return document

    def close(self) -> None:
        """Close the underlying HTTP client when this object created it."""
        if self._owns_client:
            self._client.close()


def sync_peers(
    service: NodeService,
    urls: Sequence[str],
    *,
    client_factory: Callable[[str], HttpPeerClient] = HttpPeerClient,
) -> tuple[SyncReport, ...]:
    """Pull-sync from each peer in turn, skipping peers that are down.

    ``sccp node run --peer URL`` is a best-effort bootstrap: a peer that is
    unreachable when the node starts must not stop the node from serving. The
    peer table already records the failure (and bans a peer that keeps failing),
    so this returns only the reports that completed and lets the caller decide
    what to log.
    """
    reports: list[SyncReport] = []
    for url in urls:
        client = client_factory(url)
        try:
            reports.append(service.sync_from(client, url=url))
        except GossipError:
            continue
        finally:
            client.close()
    return tuple(reports)


__all__ = [
    "GENESIS_DIR_ENV",
    "HttpPeerClient",
    "NodeService",
    "default_genesis_path",
    "sync_peers",
    "unix_now",
]
