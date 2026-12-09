"""A light client's own copy of the chain: verified headers, nothing else.

A light client trusts exactly one 32-byte string -- the genesis hash its network
pins -- and everything after that arrives over a network it does not trust. So
it re-derives what a header can be checked against *without a ledger*:

- shape, network and version;
- height and ``prev_hash`` linkage to the header it verified before;
- ``epoch == height // epoch_length``;
- ``timestamp`` after the median time past of the last
  :data:`~sccp.protocol.beacon.MTP_WINDOW` timestamps -- the client reads no
  clock, so a skewed host cannot make it reject a real chain;
- ``wins_required``/``seal_bits`` against the retarget schedule, replayed from
  the parent's own declared difficulty and the timestamps it has already
  verified. It keeps :func:`sccp.chain.difficulty.recent_timestamp_window`
  timestamps -- the same number a node's ledger keeps -- so a retarget is a
  schedule both sides can compute, never a value taken on faith;
- the seal, against the hash this client computes itself.

What it deliberately cannot check is everything that needs the ledger: the
beacon and roster root, the block body, the state root, and how much chess work
a block actually earned. Those are the checks that make a *full* node
authoritative; a light client replaces them with merkle proofs against the
``state_root`` and ``merkle_root`` of a header it verified (see
:mod:`sccp.light.proofs`).

One consequence is worth stating plainly: the client also cannot *weigh* a
branch, because the work a block earns depends on the proofs its body carries
(:func:`sccp.chain.difficulty.earned_block_work`), and a header does not say.
It therefore follows the single branch it is served, verifies that the branch
is internally consistent from the pinned genesis, and refuses anything that
does not extend the tip. Fork choice is the job of the node it reads from.

The operational rule that follows: **point a light client at a node you trust.**
On mainnet a hostile server can serve an abandoned branch or misdeclare its
difficulty, and the client survives both as liveness problems -- it re-syncs.
On a network whose ``seal_bits`` is ``0`` (testnet and devnet in :mod:`sccp.config`)
it is stronger than that, because there is no seal to check at all: a hostile
server can fabricate a whole chain from genesis with any bodies it likes, and a
headers-only client cannot tell it from the real one. A reader on such a network
is that node's reader and nothing more (PROTOCOL.md 14.7, audit C-05).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import NoReturn

from pydantic import Field

from sccp.chain.block import HEADER_VERSION, block_hash, checkpoint_hash
from sccp.chain.difficulty import (
    Difficulty,
    block_work,
    next_difficulty,
    recent_timestamp_window,
    seal_valid,
)
from sccp.chain.state import ZERO_HASH, epoch_of
from sccp.config import NetworkParams
from sccp.errors import LightClientError
from sccp.light.failures import LightFailure
from sccp.protocol.beacon import MTP_WINDOW, median_time_past
from sccp.protocol.models import BlockHeader, ProtocolModel


def _fail(reason: LightFailure, message: str) -> NoReturn:
    raise LightClientError(reason, message)


class HeaderPage(ProtocolModel):
    """One page of ``GET /v1/headers``: a contiguous run, lowest height first.

    The same model is the response the node serves and the document a client
    parses, so the wire shape cannot drift between the two sides.

    ``genesis_hash`` is informational. A client verifies against the genesis its
    own :class:`~sccp.config.NetworkParams` pins, never against this field, so a
    node that repeats a different one is refused at the first header rather than
    believed here; the field is kept so an operator reading a raw page can see
    which chain answered.
    """

    network: str = Field(min_length=1, max_length=32)
    genesis_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    tip_height: int = Field(ge=0)
    headers: tuple[BlockHeader, ...] = Field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class LightHeader:
    """One verified header, reduced to the fields a client still needs.

    The whole :class:`~sccp.protocol.models.BlockHeader` is not kept: at 50,000
    blocks the difference between a parsed pydantic model and these integers is
    the difference between a wallet that can hold the header chain and one that
    cannot.
    """

    height: int
    block_hash: str
    #: ``checkpoint_hash(header)``: the digest a finality set may name. Equal to
    #: ``block_hash`` unless this very header carries attestations of its own.
    checkpoint_hash: str
    state_root: str
    merkle_root: str
    timestamp: int
    epoch: int
    wins_required: int
    seal_bits: int
    chain_work: int
    #: The checkpoint height this header attested to, or 0 when it carried none.
    attested_height: int = 0


@dataclass(slots=True)
class HeaderChain:
    """A chain of headers verified from a pinned genesis, oldest first."""

    params: NetworkParams
    _headers: list[LightHeader] = field(default_factory=list)
    _timestamps: list[int] = field(default_factory=list)
    _proof_counts: list[int] = field(default_factory=list)
    _last_k_change_height: int | None = None
    _attested_height: int = 0

    # -- accessors ----------------------------------------------------------

    def __len__(self) -> int:
        """How many headers are verified, which is the next height to fetch."""
        return len(self._headers)

    @property
    def height(self) -> int:
        """The verified tip height, or ``-1`` before the genesis header."""
        return len(self._headers) - 1

    @property
    def tip(self) -> LightHeader:
        """The newest verified header."""
        if not self._headers:
            _fail(LightFailure.INCOMPLETE, "no header has been verified yet")
        return self._headers[-1]

    @property
    def attested_height(self) -> int:
        """The newest checkpoint this client checked against its own chain.

        A full node's ``finalized_height`` also weighs finality signatures; a
        light client cannot, so this says only what it verified: a header it
        holds carried attestations naming a checkpoint that *is* the header this
        client independently verified at that height. A set naming a different
        block is refused by :meth:`add`, so the two rules together mean the
        served chain has not rewritten a checkpoint the network signed.
        """
        return self._attested_height

    def header_at(self, height: int) -> LightHeader | None:
        """The verified header at ``height``, if this client has reached it."""
        if 0 <= height < len(self._headers):
            return self._headers[height]
        return None

    # -- validation ---------------------------------------------------------

    def add(self, header: BlockHeader) -> LightHeader:
        """Verify one header and append it; raise :class:`LightClientError` if not.

        Headers are accepted strictly in height order, each naming the previous
        one as its parent, starting at height 0. A reorg is not something this
        object can express: a header that would replace one it already verified
        is a :data:`~sccp.light.failures.LightFailure.LINK` failure, so the
        caller re-syncs from genesis rather than being quietly re-pointed at a
        different history.
        """
        params = self.params
        if header.network != params.network_id:
            _fail(
                LightFailure.NETWORK,
                f"header is for {header.network!r}, this client is on {params.network_id!r}",
            )
        if header.version != HEADER_VERSION:
            _fail(
                LightFailure.VERSION,
                f"header version {header.version} is not {HEADER_VERSION}",
            )
        digest = block_hash(header)
        if not self._headers:
            return self._add_genesis(header, digest)

        parent = self._headers[-1]
        if header.height != parent.height + 1:
            _fail(
                LightFailure.HEIGHT,
                f"header height {header.height} does not follow {parent.height}",
            )
        if header.prev_hash != parent.block_hash:
            _fail(
                LightFailure.LINK,
                f"header names parent {header.prev_hash}, this client verified "
                f"{parent.block_hash} at height {parent.height}",
            )
        if header.epoch != epoch_of(header.height, params):
            _fail(
                LightFailure.EPOCH,
                f"height {header.height} is in epoch {epoch_of(header.height, params)}, "
                f"header declares {header.epoch}",
            )
        self._check_timestamp(header)
        self._check_difficulty(header)
        if not seal_valid(digest, header.seal_bits):
            _fail(
                LightFailure.SEAL,
                f"hash {digest} does not meet the {header.seal_bits}-bit seal target",
            )
        return self._append(header, digest)

    def _add_genesis(self, header: BlockHeader, digest: str) -> LightHeader:
        """Accept height 0 only if it is the anchored block of this network."""
        if header.height != 0:
            _fail(
                LightFailure.HEIGHT,
                f"the first header must be the genesis block, got height {header.height}",
            )
        if header.prev_hash != ZERO_HASH:
            _fail(
                LightFailure.LINK,
                f"the genesis header names a parent ({header.prev_hash})",
            )
        pinned = self.params.genesis_hash
        if pinned is not None and digest != pinned:
            _fail(
                LightFailure.GENESIS,
                f"the height-0 header hashes to {digest}, {self.params.network_id} pins {pinned}",
            )
        return self._append(header, digest)

    def _check_timestamp(self, header: BlockHeader) -> None:
        """``timestamp`` must be strictly after the median time past."""
        if not self._timestamps:
            return
        median = median_time_past(self._timestamps[-MTP_WINDOW:])
        if header.timestamp <= median:
            _fail(
                LightFailure.TIMESTAMP,
                f"timestamp {header.timestamp} is not after the median time past {median}",
            )

    def _check_difficulty(self, header: BlockHeader) -> None:
        """Replay the retarget schedule from what this client already verified."""
        parent = self._headers[-1]
        current = Difficulty(wins_required=parent.wins_required, seal_bits=parent.seal_bits)
        expected = next_difficulty(
            self.params,
            current,
            height=header.height,
            timestamps=self._timestamps,
            last_k_change_height=self._last_k_change_height,
            proof_counts=self._proof_counts,
        )
        declared = (header.wins_required, header.seal_bits)
        if declared != (expected.wins_required, expected.seal_bits):
            _fail(
                LightFailure.DIFFICULTY,
                f"header declares k={header.wins_required} seal_bits={header.seal_bits}, "
                f"the schedule says k={expected.wins_required} "
                f"seal_bits={expected.seal_bits}",
            )

    def _check_finality(self, header: BlockHeader) -> int:
        """Check a carried finality set against this client's own headers.

        The signatures are not weighed here: that needs the finality roster, which
        is ledger state. What *is* checked is the part a client can check by
        itself -- that the checkpoint a set names is the header this client
        verified at that height -- so a node cannot use "finality" to assert a
        history the client never saw.
        """
        finality = header.finality
        if finality is None:
            return 0
        if finality.height >= header.height:
            _fail(
                LightFailure.FINALITY,
                f"height {header.height} attests to checkpoint {finality.height}, "
                "which is not behind it",
            )
        ours = self.header_at(finality.height)
        if ours is None:  # pragma: no cover - headers are only appended in order
            _fail(
                LightFailure.FINALITY,
                f"attestations name height {finality.height}, which this client lacks",
            )
        if ours.checkpoint_hash != finality.block_hash:
            _fail(
                LightFailure.FINALITY,
                f"attestations name {finality.block_hash} at height {finality.height}, "
                f"this client verified {ours.checkpoint_hash}",
            )
        return finality.height

    def _append(self, header: BlockHeader, digest: str) -> LightHeader:
        """Store a header that passed every check and carry the bookkeeping on."""
        parent_k = self._headers[-1].wins_required if self._headers else None
        earned = self._headers[-1].chain_work if self._headers else 0
        attested = self._check_finality(header)
        record = LightHeader(
            height=header.height,
            block_hash=digest,
            checkpoint_hash=checkpoint_hash(header),
            state_root=header.state_root,
            merkle_root=header.merkle_root,
            timestamp=header.timestamp,
            epoch=header.epoch,
            wins_required=header.wins_required,
            seal_bits=header.seal_bits,
            # What the header *declares*: the chess term is only earned by a
            # body, which a light client does not hold (see the module docstring).
            chain_work=earned + block_work(header.seal_bits, header.wins_required),
            attested_height=attested,
        )
        self._headers.append(record)
        self._timestamps.append(header.timestamp)
        self._proof_counts.append(header.proofs_settled)
        keep = recent_timestamp_window(self.params)
        if len(self._timestamps) > keep:
            del self._timestamps[: len(self._timestamps) - keep]
            del self._proof_counts[: len(self._proof_counts) - keep]
        if parent_k is not None and header.wins_required != parent_k:
            self._last_k_change_height = header.height
        if attested:
            self._attested_height = max(self._attested_height, attested)
        return record


__all__ = ["HeaderChain", "HeaderPage", "LightHeader"]
