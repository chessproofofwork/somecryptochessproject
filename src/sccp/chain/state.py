"""Ledger state: accounts, bonds, registries, epochs and snapshots (plan 5.11).

The state is a plain Python object with ``snapshot``/``restore`` so it can be
persisted, cloned for speculative validation and rebuilt on a reorg. Every field
is deterministic and integer-valued: nothing here reads a clock, a random source
or the network.

Public keys
-----------
An address is ``bech32(0x00 || H("sccp/v1/address", {network, public_key})[:20])``
and Ed25519 is not key-recoverable, so a spend from an address needs that
address's public key from somewhere. Two places supply it: a genesis allocation
declares the key, and a miner's ``register`` transaction stores it. An account
that has neither (a plain recipient) must include a ``public_key`` in its first
transaction payload; consensus then checks that the key re-encodes to the sender
address before storing it. That is the standard first-use key reveal and it keeps
transfers verifiable without a separate key registry.
"""

from __future__ import annotations

import copy as _copy
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Final

from sccp.chain.difficulty import Difficulty, initial_difficulty
from sccp.chain.state_tree import StateProof, StateTree
from sccp.chain.timeout_record import TimeoutClaimRecord
from sccp.config import NetworkParams, VariantParams
from sccp.errors import ConfigError, StateError
from sccp.protocol.models import Availability, Beacon, RosterMember
from sccp.serialization import canonical_json, merkle_root_hex

ZERO_HASH: Final = "00" * 32
"""Parent of the genesis block: a digest of 32 zero bytes."""

FINALITY_LEAF: Final = "finality"
"""Leaf key holding the finalised checkpoint; present only once one is final."""

POOL_LEAF: Final = "pool:"
HTLC_LEAF: Final = "htlc:"
SWAP_COMMIT_LEAF: Final = "swap_commit:"
TOKEN_LEAF: Final = "token:"
"""Namespace prefixes keeping each kind of leaf from colliding with an address."""


def epoch_of(height: int, params: NetworkParams) -> int:
    """The epoch that contains ``height`` (``height // epoch_length``)."""
    if height < 0:
        raise StateError(f"height must be non-negative, got {height}")
    return height // params.epoch_length


def epoch_start_height(epoch: int, params: NetworkParams) -> int:
    """First height of ``epoch``."""
    if epoch < 0:
        raise StateError(f"epoch must be non-negative, got {epoch}")
    return epoch * params.epoch_length


def epoch_end_height(epoch: int, params: NetworkParams) -> int:
    """Last height of ``epoch`` (``(epoch + 1) * epoch_length - 1``)."""
    return epoch_start_height(epoch, params) + params.epoch_length - 1


def first_matchable_epoch(params: NetworkParams) -> int:
    """Availability is committed ``availability_lead`` epochs ahead, so 2 is first."""
    return params.availability_lead


def reveal_deadline_tip(epoch: int, params: NetworkParams) -> int:
    """The last tip at which a reveal for ``epoch`` can still be built.

    Consensus accepts a reveal only in a block of the epoch before the one it
    targets (``epoch(block) + 1``), and a block built on tip ``t`` has height
    ``t + 1``. The last usable tip is therefore one below the last height of
    ``epoch - 1``. Missing it voids the commitment for that epoch: there is no
    later window, because the following epoch is already outside the range.
    """
    if epoch < 1:
        raise StateError(f"epoch must be at least 1, got {epoch}")
    return epoch_end_height(epoch - 1, params) - 1


@dataclass(slots=True)
class Account:
    """One account's balances, nonce and registration metadata.

    ``balance`` is the native ZQWX coin. ``assets`` holds custom token balances
    keyed by their derived asset id; both have a matching ``immature`` counter for
    coinbase rewards that have not matured yet.
    """

    balance: int = 0
    """Spendable native balance in base units."""
    immature: int = 0
    """Native coinbase value that has not reached ``coinbase_maturity`` yet."""
    assets: dict[str, int] = field(default_factory=dict)
    """Spendable variant-token balances keyed by asset id."""
    immature_assets: dict[str, int] = field(default_factory=dict)
    """Variant-token coinbase value still waiting for maturity."""
    nonce: int = 0
    """Next valid transaction nonce."""
    engine: str | None = None
    """Engine fingerprint declared at registration."""
    variant: str = "standard"
    """Chess variant this miner registered for; standard is native ZQWX."""
    public_key: str | None = None
    """Ed25519 public key (hex), set by genesis, ``register`` or first reveal."""
    banned_until: int = 0
    """Height until which the account is excluded from the roster."""
    coinbase_queue: list[tuple[int, int]] = field(default_factory=list)
    """Native ``(credit_height, amount)`` pairs waiting for maturity, oldest first."""
    asset_coinbase_queue: list[tuple[int, int, str]] = field(default_factory=list)
    """Variant ``(credit_height, amount, asset_id)`` rewards waiting for maturity."""

    def __post_init__(self) -> None:
        for name in ("balance", "immature", "nonce"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise StateError(f"account {name} must be a non-negative integer")
        for label, mapping in (("assets", self.assets), ("immature_assets", self.immature_assets)):
            for asset, amount in mapping.items():
                if not isinstance(asset, str) or not asset:
                    raise StateError(f"account {label} keys must be asset ids")
                if not isinstance(amount, int) or isinstance(amount, bool) or amount < 0:
                    raise StateError(f"account {label} amounts must be non-negative integers")

    @property
    def total(self) -> int:
        """Everything the account owns: spendable plus immature."""
        return self.balance + self.immature

    def clone(self) -> Account:
        """A copy that shares nothing mutable with this account.

        ``State.copy`` needs every account to be independent of the state it
        came from, and this is the hot path: at 50,000 accounts the snapshot
        round-trip costs ~290 ms per connected block and ``deepcopy`` is slower
        still, while assigning the eleven fields directly costs ~78 ms. Going
        through ``__init__`` is what makes the naive version slow, and
        re-validating a value that was already validated buys nothing, so the
        clone is built empty and filled. Every mutable field -- the asset maps
        and both coinbase queues -- is copied, or two states would share one.
        """
        cloned = object.__new__(Account)
        cloned.balance = self.balance
        cloned.immature = self.immature
        cloned.assets = dict(self.assets)
        cloned.immature_assets = dict(self.immature_assets)
        cloned.nonce = self.nonce
        cloned.engine = self.engine
        cloned.variant = self.variant
        cloned.public_key = self.public_key
        cloned.banned_until = self.banned_until
        cloned.coinbase_queue = list(self.coinbase_queue)
        cloned.asset_coinbase_queue = list(self.asset_coinbase_queue)
        return cloned

    def as_dict(self) -> dict[str, object]:
        """Canonical mapping used by ``state_root`` and snapshots.

        Empty asset fields and the default variant are omitted, so a
        standard-only account has exactly the protocol-v1 leaf and existing
        state roots stay stable.
        """
        document: dict[str, object] = {
            "balance": self.balance,
            "immature": self.immature,
            "nonce": self.nonce,
            "engine": self.engine,
            "public_key": self.public_key,
            "banned_until": self.banned_until,
            "coinbase_queue": [[height, amount] for height, amount in self.coinbase_queue],
        }
        if self.variant != "standard":
            document["variant"] = self.variant
        if self.assets:
            document["assets"] = dict(sorted(self.assets.items()))
        if self.immature_assets:
            document["immature_assets"] = dict(sorted(self.immature_assets.items()))
        if self.asset_coinbase_queue:
            document["asset_coinbase_queue"] = [
                [height, amount, asset] for height, amount, asset in self.asset_coinbase_queue
            ]
        return document

    @classmethod
    def from_dict(cls, document: Mapping[str, object]) -> Account:
        """Rebuild an account from :meth:`as_dict` output."""

        def _int(key: str, default: int = 0) -> int:
            value = document.get(key, default)
            if not isinstance(value, int) or isinstance(value, bool):
                raise StateError(f"account field {key!r} must be an integer")
            return value

        def _optional_str(key: str) -> str | None:
            value = document.get(key)
            if value is None:
                return None
            if not isinstance(value, str):
                raise StateError(f"account field {key!r} must be a string or null")
            return value

        queue_raw = document.get("coinbase_queue", [])
        if not isinstance(queue_raw, list):
            raise StateError("account field 'coinbase_queue' must be a list")
        queue: list[tuple[int, int]] = []
        for item in queue_raw:
            if (
                not isinstance(item, list)
                or len(item) != 2
                or not all(isinstance(part, int) and not isinstance(part, bool) for part in item)
            ):
                raise StateError("coinbase_queue entries must be [height, amount] pairs")
            queue.append((item[0], item[1]))

        def _assets(key: str) -> dict[str, int]:
            raw = document.get(key, {})
            if raw is None:
                return {}
            if not isinstance(raw, Mapping):
                raise StateError(f"account field {key!r} must be an object")
            balances: dict[str, int] = {}
            for asset, amount in raw.items():
                if not isinstance(asset, str) or not asset:
                    raise StateError(f"account field {key!r} keys must be asset ids")
                if not isinstance(amount, int) or isinstance(amount, bool) or amount < 0:
                    raise StateError(f"account field {key!r} amounts must be non-negative")
                balances[asset] = amount
            return balances

        asset_queue_raw = document.get("asset_coinbase_queue", [])
        if not isinstance(asset_queue_raw, list):
            raise StateError("account field 'asset_coinbase_queue' must be a list")
        asset_queue: list[tuple[int, int, str]] = []
        for item in asset_queue_raw:
            if (
                not isinstance(item, list)
                or len(item) != 3
                or not isinstance(item[0], int)
                or isinstance(item[0], bool)
                or not isinstance(item[1], int)
                or isinstance(item[1], bool)
                or not isinstance(item[2], str)
            ):
                raise StateError("asset_coinbase_queue entries must be [height, amount, asset]")
            asset_queue.append((item[0], item[1], item[2]))

        return cls(
            balance=_int("balance"),
            immature=_int("immature"),
            assets=_assets("assets"),
            immature_assets=_assets("immature_assets"),
            nonce=_int("nonce"),
            engine=_optional_str("engine"),
            variant=_optional_str("variant") or "standard",
            public_key=_optional_str("public_key"),
            banned_until=_int("banned_until"),
            coinbase_queue=queue,
            asset_coinbase_queue=asset_queue,
        )


@dataclass(slots=True)
class Pool:
    """One constant-product liquidity pool, including its LP share ledger.

    ``asset_a`` is the empty string for native ZQWX and a 64-hex asset id
    otherwise. The pair is ordered, so a pool has exactly one representation and
    :func:`sccp.chain.dex.pool_id` can be derived from either side order.

    ``total_shares`` counts every share that exists, including the
    ``dex.MINIMUM_LIQUIDITY`` locked at creation; ``shares`` is the ledger of who
    owns what, and its sum is at most the total by exactly that locked amount.
    """

    pool_id: str
    asset_a: str
    asset_b: str
    reserve_a: int
    reserve_b: int
    total_shares: int
    shares: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if len(self.pool_id) != 64 or self.pool_id != self.pool_id.lower():
            raise StateError("pool id must be a 32-byte lowercase hex digest")
        try:
            bytes.fromhex(self.pool_id)
        except ValueError:
            raise StateError("pool id must be hex") from None
        if not self.asset_b or self.asset_a == self.asset_b:
            raise StateError("a pool needs two different assets")
        if self.asset_a > self.asset_b:
            raise StateError("pool assets must be ordered")
        for label, asset in (("asset_a", self.asset_a), ("asset_b", self.asset_b)):
            if asset and (len(asset) != 64 or asset != asset.lower()):
                raise StateError(f"pool {label} must be an asset id")
        for label in ("reserve_a", "reserve_b", "total_shares"):
            value = getattr(self, label)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise StateError(f"pool {label} must be a non-negative integer")
        for address, amount in self.shares.items():
            if not isinstance(address, str) or not address:
                raise StateError("pool share addresses must be non-empty strings")
            if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
                raise StateError("pool share amounts must be positive integers")
        # Ownership may be *less* than the total but never more: the difference
        # is the liquidity locked when the pool was created
        # (``dex.MINIMUM_LIQUIDITY``), which no address holds and no redemption
        # can name. A ledger that credits more shares than exist is the bug this
        # invariant exists for.
        attributed = sum(self.shares.values())
        if attributed > self.total_shares:
            raise StateError(
                "pool LP shares must not exceed total_shares "
                f"({attributed} attributed of {self.total_shares})"
            )

    def as_dict(self) -> dict[str, object]:
        """Canonical mapping committed by ``state_root`` and written to snapshots."""
        return {
            "asset_a": self.asset_a,
            "asset_b": self.asset_b,
            "reserve_a": self.reserve_a,
            "reserve_b": self.reserve_b,
            "total_shares": self.total_shares,
            "shares": dict(sorted(self.shares.items())),
        }

    @classmethod
    def from_dict(cls, pool_id: str, document: Mapping[str, object]) -> Pool:
        """Rebuild a pool from :meth:`as_dict` output."""

        def _int(key: str) -> int:
            value = document.get(key)
            if not isinstance(value, int) or isinstance(value, bool):
                raise StateError(f"pool field {key!r} must be an integer")
            return value

        raw_shares = document.get("shares", {})
        if not isinstance(raw_shares, Mapping):
            raise StateError("pool field 'shares' must be a mapping")
        asset_a = document.get("asset_a", "")
        asset_b = document.get("asset_b", "")
        if not isinstance(asset_a, str) or not isinstance(asset_b, str):
            raise StateError("pool assets must be strings")
        shares: dict[str, int] = {}
        for address, amount in raw_shares.items():
            if not isinstance(address, str) or not address:
                raise StateError("pool share addresses must be non-empty strings")
            if not isinstance(amount, int) or isinstance(amount, bool):
                raise StateError("pool share amounts must be integers")
            shares[address] = amount
        return cls(
            pool_id=pool_id,
            asset_a=asset_a,
            asset_b=asset_b,
            reserve_a=_int("reserve_a"),
            reserve_b=_int("reserve_b"),
            total_shares=_int("total_shares"),
            shares=shares,
        )


@dataclass(frozen=True, slots=True)
class SwapCommitment:
    """One ``swap_commit`` record (PROTOCOL.md section 10.8).

    The record is the *only* thing the chain learns from a commit: who committed
    and how long the salt stays usable. The pool, the side, the size, the floor
    and the deadline live in the digest, so a block that carries a commitment
    reveals none of them.

    ``expires_at_height`` is the last height at which a matching reveal may be
    mined; :meth:`State.expire_swap_commits` drops the record after it, which is
    what keeps a stream of commitments from growing state without bound. There is
    no refund and nothing escrowed: a commitment costs its fee and buys the right
    to reveal one salt.
    """

    sender: str
    expires_at_height: int
    committed_at_height: int

    def __post_init__(self) -> None:
        if not isinstance(self.sender, str) or not self.sender:
            raise StateError("a swap commitment needs a sender address")
        for label in ("expires_at_height", "committed_at_height"):
            value = getattr(self, label)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise StateError(f"a swap commitment {label} must be a non-negative integer")
        if self.expires_at_height < self.committed_at_height:
            raise StateError("a swap commitment cannot expire before it is committed")

    def as_dict(self) -> dict[str, object]:
        """Canonical mapping committed by ``state_root`` and written to snapshots."""
        return {
            "sender": self.sender,
            "expires_at_height": self.expires_at_height,
            "committed_at_height": self.committed_at_height,
        }

    @classmethod
    def from_dict(cls, commitment: str, document: Mapping[str, object]) -> SwapCommitment:
        """Rebuild a commitment record from :meth:`as_dict` output."""
        if len(commitment) != 64 or commitment != commitment.lower():
            raise StateError("a swap commitment id must be a 32-byte lowercase hex digest")
        try:
            bytes.fromhex(commitment)
        except ValueError:
            raise StateError("a swap commitment id must be hex") from None
        sender = document.get("sender")
        if not isinstance(sender, str) or not sender:
            raise StateError("a swap commitment needs a sender address")

        def _int(key: str) -> int:
            value = document.get(key)
            if not isinstance(value, int) or isinstance(value, bool):
                raise StateError(f"swap commitment field {key!r} must be an integer")
            return value

        return cls(
            sender=sender,
            expires_at_height=_int("expires_at_height"),
            committed_at_height=_int("committed_at_height"),
        )


def _check_swap_commitment(commitment: str, record: object) -> None:
    """Require one well-formed ``swap_commits`` entry.

    Kept beside :class:`SwapCommitment` rather than in ``State.__post_init__`` so
    that constructor stays readable, and checked on restore as well as on
    construction: a snapshot is data from disk, not a trusted object.
    """
    if not isinstance(commitment, str) or len(commitment) != 64:
        raise StateError("swap commitments must be keyed by a 32-byte hex digest")
    if commitment != commitment.lower():
        raise StateError("swap commitments must be keyed by a 32-byte hex digest")
    try:
        bytes.fromhex(commitment)
    except ValueError:
        raise StateError("swap commitments must be keyed by a hex digest") from None
    if not isinstance(record, SwapCommitment):
        raise StateError("swap commitment values must be SwapCommitment records")


class HtlcStatus(StrEnum):
    """The three states an HTLC can be in.

    A closed record is kept for :data:`sccp.chain.tx.HTLC_CLOSE_RETENTION_BLOCKS`
    blocks so an explorer can show the preimage that settled an atomic swap and
    the node can tell a claimed take from a refunded one at the closing block.
    After that the block-connect sweep deletes it, because an immortal leaf is
    unbounded trie growth (audit L-04). ``locked`` funds live in consensus
    escrow, not in an account.
    """

    LOCKED = "locked"
    CLAIMED = "claimed"
    REFUNDED = "refunded"


@dataclass(slots=True)
class HtlcRecord:
    """One hash time-locked contract held by consensus (PROTOCOL.md section 10).

    ``asset`` is the empty string for native ZQWX and a 64-hex asset id for a
    variant token. Native and token amounts are mutually exclusive by keeping one
    ``amount`` beside one ``asset`` name, exactly as the DEX pool sides do.
    """

    htlc_id: str
    sender: str
    beneficiary: str
    hashlock: str
    timelock_height: int
    amount: int
    created_at_height: int
    asset: str = ""
    status: HtlcStatus = HtlcStatus.LOCKED
    closed_at_height: int | None = None
    preimage: str | None = None
    """The 32-byte secret a claim revealed; ``None`` until claimed.

    This is public by construction: the claim transaction carries it, and the
    maker needs it to claim the Ethereum leg. A refund never has one.
    """

    def __post_init__(self) -> None:
        if len(self.htlc_id) != 64 or self.htlc_id != self.htlc_id.lower():
            raise StateError("htlc id must be a 32-byte lowercase hex digest")
        try:
            bytes.fromhex(self.htlc_id)
            bytes.fromhex(self.hashlock)
        except ValueError:
            raise StateError("htlc id and hashlock must be hex") from None
        if len(self.hashlock) != 64 or self.hashlock != self.hashlock.lower():
            raise StateError("htlc hashlock must be a 32-byte lowercase hex digest")
        if not self.sender or not self.beneficiary:
            raise StateError("an htlc needs a sender and a beneficiary")
        if not isinstance(self.timelock_height, int) or self.timelock_height < 0:
            raise StateError("an htlc timelock must be a non-negative height")
        if not isinstance(self.amount, int) or isinstance(self.amount, bool) or self.amount <= 0:
            raise StateError("an htlc amount must be a positive integer")
        if not isinstance(self.created_at_height, int) or self.created_at_height < 0:
            raise StateError("an htlc creation height must be non-negative")
        if self.asset and (len(self.asset) != 64 or self.asset != self.asset.lower()):
            raise StateError("an htlc asset must be empty or a 32-byte hex asset id")
        if not isinstance(self.status, HtlcStatus):
            raise StateError("an htlc status must be locked, claimed or refunded")
        if self.preimage is not None:
            if len(self.preimage) != 64 or self.preimage != self.preimage.lower():
                raise StateError("an htlc preimage must be 32-byte lowercase hex")
            try:
                bytes.fromhex(self.preimage)
            except ValueError:
                raise StateError("an htlc preimage must be hex") from None
        if self.status is HtlcStatus.LOCKED:
            if self.closed_at_height is not None:
                raise StateError("a locked htlc cannot have a closing height")
            if self.preimage is not None:
                raise StateError("a locked htlc has no revealed preimage")
        elif self.closed_at_height is None or self.closed_at_height < self.created_at_height:
            raise StateError("a closed htlc needs a closing height at or after creation")
        if self.status is HtlcStatus.REFUNDED and self.preimage is not None:
            raise StateError("a refunded htlc has no revealed preimage")
        if self.status is HtlcStatus.CLAIMED and self.preimage is None:
            raise StateError("a claimed htlc must record the revealed preimage")

    def as_dict(self) -> dict[str, object]:
        """Canonical mapping committed by ``state_root`` and snapshots."""
        return {
            "sender": self.sender,
            "beneficiary": self.beneficiary,
            "hashlock": self.hashlock,
            "timelock_height": self.timelock_height,
            "amount": self.amount,
            "created_at_height": self.created_at_height,
            "asset": self.asset or None,
            "status": self.status.value,
            "closed_at_height": self.closed_at_height,
            "preimage": self.preimage,
        }

    @classmethod
    def from_dict(cls, htlc_id: str, document: Mapping[str, object]) -> HtlcRecord:
        """Rebuild an HTLC from :meth:`as_dict` output."""

        def _int(key: str) -> int:
            value = document.get(key)
            if not isinstance(value, int) or isinstance(value, bool):
                raise StateError(f"htlc field {key!r} must be an integer")
            return value

        def _text(key: str) -> str:
            value = document.get(key)
            if not isinstance(value, str):
                raise StateError(f"htlc field {key!r} must be text")
            return value

        asset = document.get("asset")
        if asset is None:
            asset = ""
        if not isinstance(asset, str):
            raise StateError("htlc field 'asset' must be text or null")
        status_raw = document.get("status", HtlcStatus.LOCKED.value)
        if not isinstance(status_raw, str):
            raise StateError("htlc field 'status' must be text")
        try:
            status = HtlcStatus(status_raw)
        except ValueError:
            raise StateError(f"unknown htlc status {status_raw!r}") from None
        closed = document.get("closed_at_height")
        if closed is not None and (not isinstance(closed, int) or isinstance(closed, bool)):
            raise StateError("htlc field 'closed_at_height' must be an integer or null")
        preimage = document.get("preimage")
        if preimage is not None and not isinstance(preimage, str):
            raise StateError("htlc field 'preimage' must be text or null")
        return cls(
            htlc_id=htlc_id,
            sender=_text("sender"),
            beneficiary=_text("beneficiary"),
            hashlock=_text("hashlock"),
            timelock_height=_int("timelock_height"),
            amount=_int("amount"),
            created_at_height=_int("created_at_height"),
            asset=asset,
            status=status,
            closed_at_height=closed,
            preimage=preimage,
        )


@dataclass(slots=True)
class ProofRecord:
    """A proof accepted into the chain, keyed by its game hash."""

    proof_id: str
    game_hash: str
    height: int
    winner: str
    miner: str = ""
    """Who announced the proof, recorded for audit."""
    variant: str = "standard"
    """The variant the game was played under."""


@dataclass(slots=True)
class MatchRecord:
    """A match the chain has seen a proof for, used for duplicate detection."""

    epoch: int
    round: int
    seats: tuple[str, str]


@dataclass(slots=True)
class MinerStats:
    """Per-miner win and game counters."""

    wins: int = 0
    games: int = 0
    token_wins: int = 0
    """How much of :attr:`wins` was won in a chain-registered token.

    A token registered by a transaction settles its games like any other
    variant, so its wins belong in :attr:`wins` -- a leaderboard keeps one
    number. They buy nothing the network's own variants buy, though: from
    ``token_isolation_height`` a win in a token fills no proof quota, earns no
    chain work and carries no finality weight, and
    :func:`sccp.chain.finality.eligible_weights` therefore reads
    ``wins - token_wins``. Without the split a rigged token's free wins were
    finality votes and fork-choice credit for every other variant.
    """


@dataclass(slots=True)
class WitnessRecord:
    """A registered clock witness: a standing seat with no bond or expiry."""

    public_key: str
    registered_at_height: int


@dataclass(slots=True)
class TokenRecord:
    """A chain-registered variant token and the ruleset it settles under.

    Registration is permissionless: any funded account can claim an unused
    ticket, choose display metadata, name a ruleset the verifier already knows,
    and fix the token's issuance and clock parameters. The record is consensus
    state (it is committed in :meth:`State.state_root` and in snapshots) and
    immutable once created. Display names and tickers are not unique;
    ``token_id`` is the identity.
    """

    name: str
    variant: VariantParams
    owner: str
    registered_at_height: int
    initial_supply: int = 0

    @property
    def ticket(self) -> str | None:
        """The registration serial this token was registered under."""
        return self.variant.ticket

    @property
    def token_id(self) -> str:
        """The network-assigned id (the variant's immutable asset id)."""
        assert self.variant.asset is not None
        return self.variant.asset

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise StateError("a token needs a variant name")
        if self.variant.name != self.name:
            raise StateError("a token record's variant name must match its key")
        if self.variant.native:
            raise StateError("a registered token needs a derived asset id")
        if not isinstance(self.owner, str) or not self.owner:
            raise StateError("a token needs an owner address")
        for label in ("registered_at_height", "initial_supply"):
            value = getattr(self, label)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise StateError(f"token {label} must be a non-negative integer")

    def as_dict(self) -> dict[str, object]:
        """Canonical mapping committed by ``state_root`` and snapshots.

        ``start_fen`` is omitted when the ruleset owns the start, so a token
        registered before pinned positions existed keeps the exact leaf and a
        pinned genesis hash stays stable.
        """
        variant = self.variant.model_dump(mode="json")
        if self.variant.start_fen is None:
            variant.pop("start_fen", None)
        return {
            "name": self.name,
            "variant": variant,
            "owner": self.owner,
            "registered_at_height": self.registered_at_height,
            "initial_supply": self.initial_supply,
        }

    @classmethod
    def from_dict(cls, document: Mapping[str, object]) -> TokenRecord:
        """Rebuild a token record from :meth:`as_dict` output."""
        name = document.get("name")
        variant = document.get("variant")
        owner = document.get("owner")
        if not isinstance(name, str) or not isinstance(owner, str):
            raise StateError("token record name and owner must be text")
        if not isinstance(variant, Mapping):
            raise StateError("token record variant must be an object")
        try:
            params = VariantParams.model_validate(variant)
        except ValueError as exc:
            raise StateError(f"token record variant is invalid: {exc}") from None
        return cls(
            name=name,
            variant=params,
            owner=owner,
            registered_at_height=_as_int(
                document.get("registered_at_height"), "registered_at_height"
            ),
            initial_supply=_as_int(document.get("initial_supply", 0), "initial_supply"),
        )


def _as_int(value: object, name: str) -> int:
    """Coerce a snapshot field to ``int`` or raise :class:`StateError`.

    Snapshots round-trip through JSON, whose object keys are always strings, so a
    decimal ``str`` is accepted where the in-memory form holds an ``int``.
    """
    if isinstance(value, bool):
        raise StateError(f"{name} must be an integer in a state snapshot")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            pass
    raise StateError(f"{name} must be an integer in a state snapshot")


def _roster_member_document(member: RosterMember) -> dict[str, object]:
    """Serialize a roster entry, omitting the standard variant's default.

    Existing standard-only snapshots therefore keep the exact document they had
    before variant support; only non-standard members gain a ``variant`` key.
    """
    document = member.model_dump(mode="json")
    if member.variant == "standard":
        document.pop("variant", None)
    return document


@dataclass(slots=True)
class EpochRecord:
    """Everything the chain knows about one epoch (PROTOCOL.md section 6).

    Created when the epoch's first block is applied, from the reveal set
    collected during the previous epoch and the roster registered at ``H_e``.
    Proofs that reference the epoch are verified against this record, which is
    why it is part of the state root rather than a cache.
    """

    epoch: int
    beacon: Beacon | None = None
    roster: dict[str, RosterMember] = field(default_factory=dict)
    availability: dict[str, str] = field(default_factory=dict)
    quotas: dict[str, int] = field(default_factory=dict)
    roster_root: str = ""
    ended_at_height: int | None = None
    matchable: bool = False

    def as_dict(self) -> dict[str, object]:
        """Canonical mapping for snapshots."""
        return {
            "epoch": self.epoch,
            "beacon": self.beacon.model_dump(mode="json") if self.beacon is not None else None,
            "roster": {
                address: _roster_member_document(member)
                for address, member in sorted(self.roster.items())
            },
            "availability": dict(sorted(self.availability.items())),
            "quotas": dict(sorted(self.quotas.items())),
            "roster_root": self.roster_root,
            "ended_at_height": self.ended_at_height,
            "matchable": self.matchable,
        }

    @classmethod
    def from_dict(cls, document: Mapping[str, object]) -> EpochRecord:
        """Rebuild an epoch record from :meth:`as_dict` output."""
        beacon_raw = document.get("beacon")
        roster_raw = document.get("roster") or {}
        availability_raw = document.get("availability") or {}
        quotas_raw = document.get("quotas") or {}
        if not isinstance(roster_raw, Mapping) or not isinstance(availability_raw, Mapping):
            raise StateError("epoch record rosters must be mappings")
        if not isinstance(quotas_raw, Mapping):
            raise StateError("epoch record quotas must be a mapping")
        return cls(
            epoch=_as_int(document.get("epoch"), "epoch"),
            beacon=Beacon.model_validate(beacon_raw) if beacon_raw is not None else None,
            roster={
                str(address): RosterMember.model_validate(member)
                for address, member in roster_raw.items()
            },
            availability={str(key): str(value) for key, value in availability_raw.items()},
            quotas={str(key): _as_int(value, "quota") for key, value in quotas_raw.items()},
            roster_root=str(document.get("roster_root") or ""),
            ended_at_height=(
                None
                if document.get("ended_at_height") is None
                else _as_int(document.get("ended_at_height"), "ended_at_height")
            ),
            matchable=bool(document.get("matchable", False)),
        )

    def clone(self) -> EpochRecord:
        """A copy that owns this epoch's own fields and shares its sealed tables.

        The one field a later epoch writes is ``ended_at_height``, an assignment
        on the record; the roster, the commitments, the quotas and the beacon are
        built once where the epoch opens and never edited again (the beacon is a
        frozen protocol model). A shallow copy therefore gives the second state
        everything it needs without re-copying a roster per epoch per block --
        which is what ``State.copy`` paid for every one of the chain's epochs on
        each connected block.
        """
        return replace(self)


@dataclass(slots=True)
class State:
    """The complete ledger state after applying a block.

    ``snapshot`` produces a canonical JSON tree and ``restore`` rebuilds it, so
    persistence and reorgs use exactly the same code path as tests.
    """

    params: NetworkParams
    height: int = 0
    tip_hash: str = ZERO_HASH
    finalized_height: int = 0
    """Highest epoch-boundary block with 2/3 finality-weight attestations."""
    finalized_hash: str = ZERO_HASH
    """The checkpoint hash that was finalised, excluding its finality set."""
    accounts: dict[str, Account] = field(default_factory=dict)
    proofs: dict[str, ProofRecord] = field(default_factory=dict)
    """``game_hash -> ProofRecord`` for every proof accepted into the chain."""
    proof_ids: dict[str, str] = field(default_factory=dict)
    """``proof_id -> game_hash``, so a proof id cannot be reused."""
    matches: dict[str, MatchRecord] = field(default_factory=dict)
    miner_stats: dict[str, MinerStats] = field(default_factory=dict)
    epochs: dict[int, EpochRecord] = field(default_factory=dict)
    availability: dict[int, dict[str, Availability]] = field(default_factory=dict)
    """``epoch -> {miner: availability tx}`` committed ``availability_lead`` ahead."""
    reveals: dict[int, dict[str, str]] = field(default_factory=dict)
    """``epoch -> {miner: nonce}`` revealed during the previous epoch."""
    witnesses: dict[str, WitnessRecord] = field(default_factory=dict)
    timeout_claims: dict[str, TimeoutClaimRecord] = field(default_factory=dict)
    timeout_claim_attempts: dict[str, str] = field(default_factory=dict)
    """``match_id -> claim_id`` for every match that ever opened a timeout claim.

    A claim record is pruned after its settlement horizon, but re-claiming the
    same match is never allowed: this map is the durable one-attempt marker.
    """
    difficulty: Difficulty | None = None
    last_k_change_height: int | None = None
    timestamps: list[int] = field(default_factory=list)
    """The tail of the chain's block timestamps, oldest first.

    Every writer truncates to
    :func:`sccp.chain.difficulty.recent_timestamp_window`, which is the larger
    of the median-time-past window and the retarget interval: the retarget rule
    must be able to read a full interval of samples, so a shorter list is a
    network that cannot retarget at all (PROTOCOL.md sections 12-13).
    """
    proof_counts: list[int] = field(default_factory=list)
    """The proofs each recent block settled, parallel to :attr:`timestamps`.

    The proof-aware retarget reads this to tell a proof-starved roster (heartbeat
    blocks only) from a chain that is genuinely on schedule
    (:func:`sccp.chain.difficulty.next_difficulty`). It is derived from the chain
    and rebuilt on replay, so it is persisted in snapshots but is not a leaf of
    ``state_root``.
    """
    minted: int = 0
    """Total native subsidy ever created, for the ``max_supply`` clamp."""
    burned: int = 0
    """Total native ZQWX destroyed by slashes and the ``fee_burn_bps`` fee slice.

    Every burn -- a forfeited coinbase on a slash, or the ``fee_burn_bps`` slice of
    a block's fees -- is already committed through the reduced balances in
    ``state_root``. This counter records what those reductions removed, including
    integer-division dust, and is persisted in snapshots; it is not consensus
    state, so a snapshot written before the counter existed restores it as zero.
    """
    minted_assets: dict[str, int] = field(default_factory=dict)
    """Total variant-token supply ever created, keyed by asset id."""
    burned_assets: dict[str, int] = field(default_factory=dict)
    """Total variant-token supply destroyed by slashes, keyed by asset id.

    The token half of :attr:`burned`: a slashed seat forfeits its variant
    coinbase as well as its native coinbase. It is a bookkeeping total committed
    through the reduced account fields in ``state_root``, not a leaf of it, so an
    older snapshot restores it as empty.
    """
    pools: dict[str, Pool] = field(default_factory=dict)
    """``pool_id -> Pool`` for every DEX pair the chain has created."""
    htlcs: dict[str, HtlcRecord] = field(default_factory=dict)
    """``htlc_id -> HtlcRecord`` for every live hash lock.

    A record is created ``LOCKED`` and leaves the mapping in one of two ways: it
    is closed (``CLAIMED``/``REFUNDED``) and then reclaimed by
    :meth:`reclaim_closed_htlcs` once it is buried, or it is never closed and
    stays. The mapping is therefore bounded by the locks opened but not yet
    closed plus those closed within ``HTLC_CLOSE_RETENTION_BLOCKS`` blocks.
    """
    swap_commits: dict[str, SwapCommitment] = field(default_factory=dict)
    """``commitment -> SwapCommitment`` for every live commit-reveal order.

    A commitment is keyed by its own digest, so the state names no order terms:
    the pool, side, size, floor and deadline are only in the preimage the reveal
    supplies. Entries leave the state when they are revealed or when
    :meth:`expire_swap_commits` drops them, so the mapping is bounded by the
    commitments made in the last ``MAX_SWAP_DEADLINE_BLOCKS`` blocks.
    """
    tokens: dict[str, TokenRecord] = field(default_factory=dict)
    """``internal variant name -> TokenRecord`` for every registered token.

    The internal name is ``token-<ticket>`` and is unique; user-facing display
    names and tickers may repeat. Balances and pools use the token id.
    """
    _tree: StateTree = field(default_factory=StateTree, repr=False, compare=False)
    """The committed leaves. Immutable, so copies share it (see :meth:`copy`)."""

    _dirty: set[str] = field(default_factory=set, repr=False, compare=False)
    """Leaf keys changed since ``_tree`` was last brought up to date.

    Every mutation of a committed leaf must record its key here: that is what
    turns ``state_root`` from "re-serialise the ledger" into "re-serialise what
    changed". :meth:`state_root` flushes the set, so the root is always exact
    when it is read, and a missed key would leave a stale root behind -- which
    the tests in ``tests/unit/test_chain_state.py`` check by rebuilding the root
    from scratch after every transaction type.
    """

    def __post_init__(self) -> None:
        if self.difficulty is None:
            self.difficulty = initial_difficulty(self.params)
        if self.height < 0:
            raise StateError("state height must be non-negative")
        if self.finalized_height < 0 or self.finalized_height > self.height:
            raise StateError("finalized_height must be between 0 and the tip height")
        if self.minted < 0:
            raise StateError("minted supply must be non-negative")
        if self.burned < 0:
            raise StateError("burned supply must be non-negative")
        _checked_asset_totals(self.minted_assets, "minted_assets")
        _checked_asset_totals(self.burned_assets, "burned_assets")
        for pool_id, pool in self.pools.items():
            if not isinstance(pool_id, str) or pool_id != pool.pool_id:
                raise StateError("pools must be keyed by their pool id")
        for htlc_id, htlc in self.htlcs.items():
            if not isinstance(htlc_id, str) or htlc_id != htlc.htlc_id:
                raise StateError("htlcs must be keyed by their htlc id")
        for commitment, record in self.swap_commits.items():
            _check_swap_commitment(commitment, record)
        for name, token in self.tokens.items():
            if not isinstance(name, str) or name != token.name:
                raise StateError("tokens must be keyed by their variant name")
        built_in = set(self.params.variant_names())
        reserved_assets = {
            candidate.asset for candidate in self.params.variants if candidate.asset is not None
        }
        for name, token in self.tokens.items():
            if name in built_in:
                raise StateError(f"a registered token cannot redefine built-in variant {name!r}")
            token_asset = token.variant.asset
            if token_asset is None:
                raise StateError(f"registered token {name!r} has no asset id")
            if token_asset in reserved_assets:
                raise StateError(f"registered token {name!r} reuses asset id {token_asset}")
            reserved_assets.add(token_asset)

    # -- accessors ----------------------------------------------------------

    @property
    def network(self) -> str:
        """The network id this state belongs to."""
        return self.params.network_id

    def account(self, address: str) -> Account:
        """The account at ``address``, or a zeroed one that is not yet stored."""
        return self.accounts.get(address, Account())

    def ensure(self, address: str) -> Account:
        """The stored account at ``address``, created on first use.

        The leaf is marked dirty whether or not the account existed, because
        this is the one door every balance, bond and registration change comes
        through: creating an account is itself a state change, and a caller that
        takes the returned object almost always writes to it. Marking
        unconditionally is what makes a missed hook impossible here, at the cost
        of re-serialising an unchanged leaf, which produces the same bytes.
        """
        existing = self.accounts.get(address)
        if existing is None:
            existing = Account()
            self.accounts[address] = existing
        self._dirty.add(address)
        return existing

    def variant(self, name: str) -> VariantParams:
        """Resolve a variant by name, including chain-registered tokens.

        Built-in variants win a name collision. Registration validation rejects a
        token whose name is already built in, so the order only matters for a
        snapshot written by a buggy node.
        """
        try:
            return self.params.variant(name)
        except ConfigError:
            token = self.tokens.get(name)
            if token is not None:
                return token.variant
            known = ", ".join(self.variant_names())
            raise ConfigError(f"unknown variant {name!r}; this chain has: {known}") from None

    def variant_names(self) -> tuple[str, ...]:
        """Every variant this chain settles: built-ins first, then tokens."""
        return self.params.variant_names() + tuple(
            name for name in sorted(self.tokens) if name not in self.params.variant_names()
        )

    def is_network_variant(self, name: str) -> bool:
        """Whether ``name`` is a variant the network itself installs.

        The network's own variants are its built-in ones (standard chess and
        :attr:`NetworkParams.variants`) and the tokens its genesis document
        installs -- ``registered_at_height`` 0, in a document the pinned
        genesis hash commits. A token registered by a transaction is its
        registrant's rules, not the network's: it settles its own games, but
        from ``token_isolation_height`` its proofs fill no proof quota, earn no
        chain work and carry no finality weight. ``False`` for a variant this
        chain does not know at all, which is what a token registered later in
        the same block is.
        """
        if name in self.params.variant_names():
            return True
        token = self.tokens.get(name)
        return token is not None and token.registered_at_height == 0

    def token_tickets(self) -> frozenset[str]:
        """Every ticket already claimed on this chain."""
        return frozenset(
            token.variant.ticket
            for token in self.tokens.values()
            if token.variant.ticket is not None
        )

    def token_by_ticket(self, ticket: str) -> TokenRecord | None:
        """Resolve a registered token by its registration ticket."""
        for token in self.tokens.values():
            if token.variant.ticket == ticket:
                return token
        return None

    def token_by_id(self, token_id: str) -> TokenRecord | None:
        """Resolve a registered token by the network-assigned asset id."""
        for token in self.tokens.values():
            if token.variant.asset == token_id:
                return token
        return None

    def variant_for_asset(self, asset: str) -> VariantParams:
        """Resolve the variant that mints ``asset`` (native ZQWX is standard)."""
        if asset == "ZQWX":
            return self.params.variant("standard")
        for candidate in self.params.variants:
            if candidate.asset == asset:
                return candidate
        for token in self.tokens.values():
            if token.variant.asset == asset:
                return token.variant
        raise ConfigError(f"unknown asset id {asset!r}")

    def variant_params(self) -> dict[str, VariantParams]:
        """``name -> VariantParams`` for every built-in variant and token."""
        resolved = {candidate.name: candidate for candidate in self.params.variants}
        for name, token in self.tokens.items():
            resolved.setdefault(name, token.variant)
        return resolved

    def stats(self, address: str) -> MinerStats:
        """The miner counters for ``address``, created on first use."""
        existing = self.miner_stats.get(address)
        if existing is None:
            existing = MinerStats()
            self.miner_stats[address] = existing
        return existing

    def current_epoch(self) -> int:
        """The epoch of the current tip."""
        return epoch_of(self.height, self.params)

    def epoch_record(self, epoch: int) -> EpochRecord | None:
        """The stored record for ``epoch``, if the epoch has opened."""
        return self.epochs.get(epoch)

    def roster_for(self, epoch: int) -> dict[str, RosterMember]:
        """The matchable roster of ``epoch`` (empty when unmatched or unknown)."""
        record = self.epochs.get(epoch)
        if record is None or not record.matchable:
            return {}
        return dict(record.roster)

    def public_keys(self) -> dict[str, str]:
        """``address -> hybrid public key hex`` for every address the chain trusts.

        The map holds the full 1985-byte blob exactly as it was registered; the
        per-stream verifiers project the Ed25519 half when they check a move or a
        clock receipt. Keeping one authoritative representation is what removes
        the "which scheme is this key?" question from the ledger.
        """
        keys: dict[str, str] = {}
        for address, account in self.accounts.items():
            if account.public_key:
                keys[address] = account.public_key
        for address, witness in self.witnesses.items():
            keys.setdefault(address, witness.public_key)
        return keys

    def known_game_hashes(self) -> frozenset[str]:
        """Every game hash already accepted into the chain."""
        return frozenset(self.proofs)

    def known_proof_ids(self) -> frozenset[str]:
        """Every proof id already accepted into the chain."""
        return frozenset(self.proof_ids)

    def matchable(self, address: str, epoch: int) -> bool:
        """Whether ``address`` may be matched as a miner in ``epoch``.

        A seat is **standing**, not leased (docs/design/NO_BOND.md §3): it is
        matchable whenever it has a registered key and is not banned. There is no
        bond to hold and no ``registered_until_epoch`` to renew -- the epoch
        roster is built from the availability a miner commits
        ``availability_lead`` epochs ahead, so retirement is implicit in no longer
        committing availability. No capital is locked, so nothing gates matching
        on a balance.
        """
        del epoch  # standing registration: eligibility no longer depends on epoch
        account = self.accounts.get(address)
        if account is None or account.public_key is None:
            return False
        return self.height >= account.banned_until

    def active_witnesses(self, epoch: int) -> dict[str, str]:
        """``address -> public key`` for every seat that may witness ``epoch``.

        Clock-witness duty is **folded into the miner set** (docs/design/NO_BOND.md
        §6): a clock receipt is valid when its signer is either a registered clock
        witness *or* a miner on the epoch's roster. There is no separate role to
        lease, bond or renew -- any miner that committed availability for the
        epoch can sign, and a dedicated ``register_witness`` key still works. The
        roster is the epoch snapshot stored when the epoch opened, so the answer
        is deterministic and epoch-stable; registered witnesses are standing
        (no expiry), so a lapsed lease can never empty this set again.

        Standing means no expiry, not that a seat counts for every epoch: a
        registration counts for ``epoch`` only if it was already in the ledger
        when the epoch opened -- ``registered_at_height < epoch_start_height(epoch)``
        -- so a seat bought *inside* the epoch whose match it signs for is worth
        nothing there (audit H-06). The rule adds no parameter and no params-hash
        term; genesis-state registrations (height 0) count from epoch 0.

        This is the *whole* set, which is what a node reports as coverage
        (``/v1/status``). Evidence about a match is checked against it minus the
        match's own two seats (:func:`sccp.protocol.clocks.independent_witness_keys`)
        -- a seat can never witness its own match (audit H-03).
        """
        cutoff = max(epoch_start_height(epoch, self.params), 1)
        keys: dict[str, str] = {
            address: witness.public_key
            for address, witness in self.witnesses.items()
            if witness.public_key and witness.registered_at_height < cutoff
        }
        record = self.epochs.get(epoch)
        if record is not None:
            for address, member in record.roster.items():
                if member.public_key:
                    keys.setdefault(address, member.public_key)
        return keys

    # -- commitments --------------------------------------------------------

    def state_root(self) -> str:
        """Merkle root over account, DEX-pool, HTLC, swap-commitment, token and finality leaves.

        Account keys are bech32 addresses; pools, hash locks, commit-reveal
        records, registered tokens and the finalised checkpoint are prefixed with
        ``pool:``, ``htlc:``, ``swap_commit:``, ``token:`` and ``finality`` so the
        namespaces cannot collide.

        The root is a binary radix trie over ``sha256(key)``
        (:mod:`sccp.chain.state_tree`), so this costs one leaf serialisation per
        *changed* key rather than one per ledger entry: the trie is carried
        across blocks and across :meth:`copy`, and only the dirty set has to be
        re-hashed. Reading the root is therefore exact at any moment.
        """
        self._flush_dirty()
        if len(self._tree) != self.leaf_count():
            # A leaf was added or removed without going through the door that
            # marks it -- a direct ``state.tokens[...] = record`` in a test, say.
            # Counting is O(1) and the count cannot lie, so rather than commit a
            # stale root we rebuild from the leaves that exist. This is the slow
            # path and it never runs for code that uses ``ensure`` and the
            # ``mark_*`` methods, but a wrong root is a consensus failure while a
            # rebuild is only slow.
            self.mark_all_dirty()
            self._flush_dirty()
        return self._tree.root_hex

    def state_proof(self, key: str) -> tuple[bytes | None, StateProof, str]:
        """The bytes committed for ``key``, a proof for them, and the root.

        The root is returned here rather than left to a second call because a
        proof is only meaningful against the root of the state it was taken
        from: a caller that read the root first and the proof afterwards could
        pair a root with a path from a different moment, and a light client has
        nothing to compare against except the header it verified.

        An absent key is a proof too: the returned value is ``None`` and the
        proof walks to an empty subtree, a different leaf or a diverging branch,
        which is what proves the key is not in the tree at this root.
        """
        root = self.state_root()
        return self._tree.get(key), self._tree.prove(key), root

    def _flush_dirty(self) -> None:
        """Bring ``_tree`` up to date with every leaf recorded in ``_dirty``.

        The finalised checkpoint is always included: it is two scalars with no
        record object to hang a hook on, and re-deriving it costs one tree read
        and one two-field serialisation per block. Re-committing a key whose
        bytes have not changed is skipped, which is what makes ``ensure``'s
        unconditional marking free.
        """
        self._dirty.add(FINALITY_LEAF)
        tree = self._tree
        for key in self._dirty:
            value = self.leaf_value(key)
            if tree.get(key) == value:
                continue
            tree = tree.delete(key) if value is None else tree.set(key, value)
        self._tree = tree
        self._dirty.clear()

    def leaf_count(self) -> int:
        """How many leaves this state should commit to."""
        return (
            len(self.accounts)
            + len(self.pools)
            + len(self.htlcs)
            + len(self.swap_commits)
            + len(self.tokens)
            + (1 if self.finalized_height > 0 else 0)
        )

    def leaf_value(self, key: str) -> bytes | None:
        """The canonical JSON bytes committed for one leaf, or ``None`` if absent."""
        if key == FINALITY_LEAF:
            if self.finalized_height <= 0:
                return None
            return canonical_json(
                {"block_hash": self.finalized_hash, "height": self.finalized_height}
            )
        namespace, _, name = key.partition(":")
        if namespace == "pool":
            pool = self.pools.get(name)
            return None if pool is None else canonical_json(pool.as_dict())
        if namespace == "htlc":
            htlc = self.htlcs.get(name)
            return None if htlc is None else canonical_json(htlc.as_dict())
        if namespace == "swap_commit":
            record = self.swap_commits.get(name)
            return None if record is None else canonical_json(record.as_dict())
        if namespace == "token":
            token = self.tokens.get(name)
            return None if token is None else canonical_json(token.as_dict())
        account = self.accounts.get(key)
        return None if account is None else canonical_json(account.as_dict())

    def mark_dirty(self, *keys: str) -> None:
        """Record that these leaves changed and must be re-committed."""
        self._dirty.update(keys)

    def mark_all_dirty(self) -> None:
        """Record every leaf the state currently holds (used after a bulk load)."""
        self._dirty.update(self.accounts)
        self._dirty.update(f"{POOL_LEAF}{pool_id}" for pool_id in self.pools)
        self._dirty.update(f"{HTLC_LEAF}{htlc_id}" for htlc_id in self.htlcs)
        self._dirty.update(f"{SWAP_COMMIT_LEAF}{commitment}" for commitment in self.swap_commits)
        self._dirty.update(f"{TOKEN_LEAF}{name}" for name in self.tokens)
        if self.finalized_height > 0:
            self._dirty.add(FINALITY_LEAF)

    def mark_pool(self, pool_id: str) -> None:
        """Record a pool leaf as changed (creating, editing or removing it)."""
        self._dirty.add(f"{POOL_LEAF}{pool_id}")

    def mark_htlc(self, htlc_id: str) -> None:
        """Record a hash-lock leaf as changed."""
        self._dirty.add(f"{HTLC_LEAF}{htlc_id}")

    def mark_swap_commit(self, commitment: str) -> None:
        """Record a commit-reveal leaf as changed, including when it expires."""
        self._dirty.add(f"{SWAP_COMMIT_LEAF}{commitment}")

    def mark_token(self, name: str) -> None:
        """Record a registered-token leaf as changed."""
        self._dirty.add(f"{TOKEN_LEAF}{name}")

    def mark_finality(self) -> None:
        """Record the finalised-checkpoint leaf as changed."""
        self._dirty.add(FINALITY_LEAF)

    @staticmethod
    def roster_root_of(roster: Mapping[str, RosterMember]) -> str:
        """Merkle root over the epoch's active roster.

        Only the consensus-relevant fields are committed: the registered public
        key and the miner's committed game quota.
        """
        leaves: dict[str, dict[str, object]] = {}
        for address, member in roster.items():
            leaf: dict[str, object] = {
                "public_key": member.public_key,
                "max_games": member.max_games,
            }
            if member.variant != "standard":
                leaf["variant"] = member.variant
            leaves[address] = leaf
        return merkle_root_hex(leaves)

    # -- balances -----------------------------------------------------------

    def credit_coinbase(self, miner: str, amount: int, height: int) -> None:
        """Credit a block reward that matures ``coinbase_maturity`` blocks later."""
        if amount < 0:
            raise StateError("coinbase amount must be non-negative")
        if amount == 0:
            return
        account = self.ensure(miner)
        account.immature += amount
        account.coinbase_queue.append((height, amount))
        self.minted += amount

    def credit_asset_coinbase(self, miner: str, asset: str, amount: int, height: int) -> None:
        """Credit a variant-token block reward that matures like native coinbase."""
        if amount < 0:
            raise StateError("asset coinbase amount must be non-negative")
        if amount == 0:
            return
        account = self.ensure(miner)
        account.immature_assets[asset] = account.immature_assets.get(asset, 0) + amount
        account.asset_coinbase_queue.append((height, amount, asset))
        self.minted_assets[asset] = self.minted_assets.get(asset, 0) + amount

    def expire_swap_commits(self, height: int) -> int:
        """Drop commitments whose salt can no longer be revealed; return how many.

        A record is usable while ``height <= expires_at_height``, so a block
        removes the ones that fell behind it. The test reads only the block's
        height and the state, so every node removes the same keys and their
        state roots agree; it runs before the block's transactions, so a
        commitment that expires at ``h`` can still be revealed *at* ``h`` and not
        at ``h + 1``.
        """
        stale = [
            commitment
            for commitment, record in self.swap_commits.items()
            if record.expires_at_height < height
        ]
        for commitment in stale:
            del self.swap_commits[commitment]
            self._dirty.add(f"{SWAP_COMMIT_LEAF}{commitment}")
        return len(stale)

    def reclaim_closed_htlcs(self, height: int, *, retention: int) -> int:
        """Delete closed hash locks buried at least ``retention`` blocks; return how many.

        A ``CLAIMED``/``REFUNDED`` record is removed once
        ``closed_at_height + retention <= height``. The test reads only the
        record and the block's height, so every node deletes the same keys in the
        same block and their state roots agree; a record closed at ``c`` is
        therefore still readable through blocks ``c .. c + retention - 1`` and
        gone from ``c + retention`` on. A ``LOCKED`` record has no closing height
        and is never reclaimed, however long it stays.

        This runs in :func:`sccp.chain.block.apply_block_body` before the block's
        transactions. A close transaction can only name a ``LOCKED`` record, so
        it can never race the sweep, and the deletion is part of the state root
        the block commits (audit L-04).
        """
        if retention < 1:
            raise StateError("the htlc retention window must be at least one block")
        stale = [
            htlc_id
            for htlc_id, record in self.htlcs.items()
            if record.closed_at_height is not None and record.closed_at_height + retention <= height
        ]
        for htlc_id in stale:
            del self.htlcs[htlc_id]
            self._dirty.add(f"{HTLC_LEAF}{htlc_id}")
        return len(stale)

    def release_matured(self, height: int) -> int:
        """Move matured coinbase value into spendable balances; return the native total."""
        maturity = self.params.coinbase_maturity
        total = 0
        for address, account in self.accounts.items():
            if account.coinbase_queue:
                released = 0
                pending: list[tuple[int, int]] = []
                for credit_height, amount in account.coinbase_queue:
                    if credit_height + maturity <= height:
                        released += amount
                    else:
                        pending.append((credit_height, amount))
                if released:
                    account.coinbase_queue = pending
                    account.immature -= released
                    account.balance += released
                    total += released
                    self._dirty.add(address)
            if account.asset_coinbase_queue:
                asset_pending: list[tuple[int, int, str]] = []
                moved = False
                for credit_height, amount, asset in account.asset_coinbase_queue:
                    if credit_height + maturity <= height:
                        account.assets[asset] = account.assets.get(asset, 0) + amount
                        account.immature_assets[asset] = max(
                            0, account.immature_assets.get(asset, 0) - amount
                        )
                        moved = True
                    else:
                        asset_pending.append((credit_height, amount, asset))
                account.asset_coinbase_queue = asset_pending
                if moved:
                    self._dirty.add(address)
        return total

    def spendable(self, address: str) -> int:
        """The native balance a transaction may draw on."""
        return self.account(address).balance

    def repair_negative_balances(self) -> int:
        """Clamp every negative native balance to zero; return how many moved.

        The fee was debited before this rule existed, so a chain that ran the
        old code can carry an account whose balance went below zero: a fee the
        sender could not cover, applied as a debt. ``Account`` refuses to be
        constructed that way, so such a state cannot round-trip through a
        snapshot -- which is what bricked a node that restarted (audit C-01).

        This is the migration half of the fix and it runs in
        :func:`sccp.chain.block.apply_block_body` at the network's
        ``balance_invariant_height``, so every node repairs at the same height
        and derives the same root. It is idempotent: below the activation height
        nothing is repaired, and at or above it the validator refuses a fee the
        sender cannot pay, so a repaired state stays repaired.

        Clamping to zero rather than to the owed amount is deliberate. The fee
        was never paid, so no one is owed anything: the chain simply forgets a
        debt it should never have recorded, which is the smallest change that
        restores the balance invariant.
        """
        repaired = 0
        for address, account in self.accounts.items():
            if account.balance < 0:
                account.balance = 0
                self._dirty.add(address)
                repaired += 1
        return repaired

    def asset_balance(self, address: str, asset: str) -> int:
        """The spendable balance of ``asset`` owned by ``address``."""
        return self.account(address).assets.get(asset, 0)

    def credit_asset(self, address: str, asset: str, amount: int) -> None:
        """Add ``amount`` of ``asset`` to a spendable balance."""
        if amount < 0:
            raise StateError("asset credit must be non-negative")
        account = self.ensure(address)
        account.assets[asset] = account.assets.get(asset, 0) + amount

    def debit_asset(self, address: str, asset: str, amount: int) -> None:
        """Subtract ``amount`` of ``asset``, refusing an overdraft."""
        if amount < 0:
            raise StateError("asset debit must be non-negative")
        account = self.ensure(address)
        current = account.assets.get(asset, 0)
        if current < amount:
            raise StateError(f"{address} has {current} of {asset}, cannot debit {amount}")
        remaining = current - amount
        if remaining:
            account.assets[asset] = remaining
        else:
            account.assets.pop(asset, None)

    # -- epochs -------------------------------------------------------------

    def open_epoch(self, epoch: int, *, beacon: Beacon | None, height: int) -> EpochRecord:
        """Build and store the record for ``epoch`` at its first block.

        The roster is every registered, unbanned miner at ``height`` that
        revealed a valid nonce for ``epoch``; a miner's quota is the
        ``max_games`` it committed to, capped by ``rounds_per_epoch``.

        Epochs before :func:`first_matchable_epoch` are recorded but not
        matchable, because availability is committed two epochs ahead.
        """
        params = self.params
        roster: dict[str, RosterMember] = {}
        commitments: dict[str, str] = {}
        quotas: dict[str, int] = {}
        if beacon is not None and epoch >= first_matchable_epoch(params):
            availability = self.availability.get(epoch, {})
            reveals = self.reveals.get(epoch, {})
            for address in sorted(availability):
                if address not in reveals:
                    continue
                if not self.matchable(address, epoch):
                    continue
                account = self.account(address)
                quota = min(availability[address].max_games, params.rounds_per_epoch)
                roster[address] = RosterMember(
                    public_key=account.public_key or "",
                    engine=account.engine,
                    variant=account.variant,
                    max_games=quota,
                )
                commitments[address] = availability[address].commitment
                quotas[address] = quota
        record = EpochRecord(
            epoch=epoch,
            beacon=beacon,
            roster=roster,
            availability=commitments,
            quotas=quotas,
            roster_root=self.roster_root_of(roster),
            matchable=bool(roster) and epoch >= first_matchable_epoch(params),
        )
        self.epochs[epoch] = record
        if epoch > 0:
            previous = self.epochs.get(epoch - 1)
            if previous is not None and previous.ended_at_height is None:
                previous.ended_at_height = height - 1
        return record

    def close_tip_epoch(self) -> None:
        """Mark the epoch of the current tip as ended at the current height."""
        record = self.epochs.get(self.current_epoch())
        if record is not None and record.ended_at_height is None:
            record.ended_at_height = self.height

    # -- snapshots ----------------------------------------------------------

    def snapshot(self) -> dict[str, object]:
        """A canonical JSON tree that :meth:`from_snapshot` can rebuild."""
        return {
            "network": self.network,
            "height": self.height,
            "tip_hash": self.tip_hash,
            "finalized_height": self.finalized_height,
            "finalized_hash": self.finalized_hash,
            "accounts": {
                address: account.as_dict() for address, account in sorted(self.accounts.items())
            },
            "proofs": {
                game_hash: {
                    "proof_id": record.proof_id,
                    "game_hash": record.game_hash,
                    "height": record.height,
                    "winner": record.winner,
                    "miner": record.miner,
                    **({"variant": record.variant} if record.variant != "standard" else {}),
                }
                for game_hash, record in sorted(self.proofs.items())
            },
            "proof_ids": dict(sorted(self.proof_ids.items())),
            "matches": {
                match_id: {
                    "epoch": record.epoch,
                    "round": record.round,
                    "seats": list(record.seats),
                }
                for match_id, record in sorted(self.matches.items())
            },
            "miner_stats": {
                address: {
                    "wins": stats.wins,
                    "games": stats.games,
                    "token_wins": stats.token_wins,
                }
                for address, stats in sorted(self.miner_stats.items())
            },
            "epochs": {
                str(epoch): record.as_dict() for epoch, record in sorted(self.epochs.items())
            },
            "availability": {
                str(epoch): {
                    miner: value.model_dump(mode="json") for miner, value in sorted(entries.items())
                }
                for epoch, entries in sorted(self.availability.items())
            },
            "reveals": {
                str(epoch): dict(sorted(entries.items()))
                for epoch, entries in sorted(self.reveals.items())
            },
            "witnesses": {
                address: {
                    "public_key": witness.public_key,
                    "registered_at_height": witness.registered_at_height,
                }
                for address, witness in sorted(self.witnesses.items())
            },
            "timeout_claims": {
                claim_id: record.as_dict()
                for claim_id, record in sorted(self.timeout_claims.items())
            },
            **(
                {"timeout_claim_attempts": dict(sorted(self.timeout_claim_attempts.items()))}
                if self.timeout_claim_attempts
                else {}
            ),
            "difficulty": self.difficulty.as_dict() if self.difficulty else None,
            "last_k_change_height": self.last_k_change_height,
            "timestamps": list(self.timestamps),
            "proof_counts": list(self.proof_counts),
            "minted": self.minted,
            "burned": self.burned,
            **(
                {"minted_assets": dict(sorted(self.minted_assets.items()))}
                if self.minted_assets
                else {}
            ),
            **(
                {"burned_assets": dict(sorted(self.burned_assets.items()))}
                if self.burned_assets
                else {}
            ),
            **(
                {"pools": {pool_id: pool.as_dict() for pool_id, pool in sorted(self.pools.items())}}
                if self.pools
                else {}
            ),
            **(
                {"htlcs": {htlc_id: htlc.as_dict() for htlc_id, htlc in sorted(self.htlcs.items())}}
                if self.htlcs
                else {}
            ),
            **(
                {
                    "swap_commits": {
                        commitment: record.as_dict()
                        for commitment, record in sorted(self.swap_commits.items())
                    }
                }
                if self.swap_commits
                else {}
            ),
            **(
                {"tokens": {name: token.as_dict() for name, token in sorted(self.tokens.items())}}
                if self.tokens
                else {}
            ),
        }

    @classmethod
    def from_snapshot(cls, params: NetworkParams, document: Mapping[str, object]) -> State:
        """Rebuild a state from :meth:`snapshot` output."""
        network = document.get("network")
        if network != params.network_id:
            raise StateError(
                f"snapshot is for {network!r}, but the parameters are {params.network_id!r}"
            )
        accounts_raw = _as_mapping(document.get("accounts"), "accounts")
        proofs_raw = _as_mapping(document.get("proofs"), "proofs")
        proof_ids_raw = _as_mapping(document.get("proof_ids"), "proof_ids")
        matches_raw = _as_mapping(document.get("matches"), "matches")
        stats_raw = _as_mapping(document.get("miner_stats"), "miner_stats")
        epochs_raw = _as_mapping(document.get("epochs"), "epochs")
        availability_raw = _as_mapping(document.get("availability"), "availability")
        reveals_raw = _as_mapping(document.get("reveals"), "reveals")
        witnesses_raw = _as_mapping(document.get("witnesses"), "witnesses")
        claims_raw = _as_mapping(document.get("timeout_claims"), "timeout_claims")
        attempts_raw = _as_mapping(
            document.get("timeout_claim_attempts", {}), "timeout_claim_attempts"
        )
        pools_raw = _as_mapping(document.get("pools", {}), "pools")
        htlcs_raw = _as_mapping(document.get("htlcs", {}), "htlcs")
        commits_raw = _as_mapping(document.get("swap_commits", {}), "swap_commits")
        tokens_raw = _as_mapping(document.get("tokens", {}), "tokens")

        accounts = {
            str(address): Account.from_dict(_as_mapping(entry, "account"))
            for address, entry in accounts_raw.items()
        }
        proofs: dict[str, ProofRecord] = {}
        for game_hash, entry in proofs_raw.items():
            item = _as_mapping(entry, "proof record")
            proofs[str(game_hash)] = ProofRecord(
                proof_id=str(item["proof_id"]),
                game_hash=str(item["game_hash"]),
                height=_as_int(item.get("height"), "proof height"),
                winner=str(item["winner"]),
                miner=str(item.get("miner") or item["winner"]),
                variant=str(item.get("variant") or "standard"),
            )
        matches: dict[str, MatchRecord] = {}
        for match, entry in matches_raw.items():
            item = _as_mapping(entry, "match record")
            seats = item.get("seats")
            if not isinstance(seats, list) or len(seats) != 2:
                raise StateError("match record seats must be a two-element list")
            matches[str(match)] = MatchRecord(
                epoch=_as_int(item.get("epoch"), "match epoch"),
                round=_as_int(item.get("round"), "match round"),
                seats=(str(seats[0]), str(seats[1])),
            )
        stats: dict[str, MinerStats] = {}
        for address, entry in stats_raw.items():
            item = _as_mapping(entry, "miner stats")
            stats[str(address)] = MinerStats(
                wins=_as_int(item.get("wins"), "wins"),
                games=_as_int(item.get("games"), "games"),
                # A snapshot written before token isolation has no counter, and
                # its wins are all the network's own by construction.
                token_wins=_as_int(item.get("token_wins", 0), "token_wins"),
            )
        epochs = {
            _as_int(key, "epoch"): EpochRecord.from_dict(_as_mapping(entry, "epoch record"))
            for key, entry in epochs_raw.items()
        }
        availability = {
            _as_int(epoch, "epoch"): {
                str(miner): Availability.model_validate(miner_entry)
                for miner, miner_entry in _as_mapping(entries, "availability").items()
            }
            for epoch, entries in availability_raw.items()
        }
        reveals = {
            _as_int(epoch, "epoch"): {
                str(miner): str(nonce) for miner, nonce in _as_mapping(entries, "reveals").items()
            }
            for epoch, entries in reveals_raw.items()
        }

        witnesses: dict[str, WitnessRecord] = {}
        for address, entry in witnesses_raw.items():
            item = _as_mapping(entry, "witness")
            witnesses[str(address)] = WitnessRecord(
                public_key=str(item["public_key"]),
                registered_at_height=_as_int(
                    item.get("registered_at_height"), "registered_at_height"
                ),
            )
        claims = {
            str(claim_id): TimeoutClaimRecord.from_dict(_as_mapping(entry, "timeout claim"))
            for claim_id, entry in claims_raw.items()
        }
        pools = {
            str(pool_id): Pool.from_dict(str(pool_id), _as_mapping(entry, "pool"))
            for pool_id, entry in pools_raw.items()
        }
        htlcs = {
            str(htlc_id): HtlcRecord.from_dict(str(htlc_id), _as_mapping(entry, "htlc"))
            for htlc_id, entry in htlcs_raw.items()
        }
        tokens = {
            str(name): TokenRecord.from_dict(_as_mapping(entry, "token"))
            for name, entry in tokens_raw.items()
        }
        swap_commits = {
            str(commitment): SwapCommitment.from_dict(
                str(commitment), _as_mapping(entry, "swap commitment")
            )
            for commitment, entry in commits_raw.items()
        }
        difficulty = None
        if document.get("difficulty") is not None:
            item = _as_mapping(document.get("difficulty"), "difficulty")
            difficulty = Difficulty(
                wins_required=_as_int(item.get("wins_required"), "wins_required"),
                seal_bits=_as_int(item.get("seal_bits"), "seal_bits"),
            )
        timestamps_raw = document.get("timestamps") or []
        if not isinstance(timestamps_raw, list):
            raise StateError("snapshot timestamps must be a list")
        proof_counts_raw = document.get("proof_counts") or []
        if not isinstance(proof_counts_raw, list):
            raise StateError("snapshot proof_counts must be a list")
        return cls(
            params=params,
            height=_as_int(document.get("height"), "height"),
            tip_hash=str(document.get("tip_hash") or ZERO_HASH),
            finalized_height=_as_int(document.get("finalized_height", 0), "finalized_height"),
            finalized_hash=str(document.get("finalized_hash") or ZERO_HASH),
            accounts=accounts,
            proofs=proofs,
            proof_ids={str(key): str(value) for key, value in proof_ids_raw.items()},
            matches=matches,
            miner_stats=stats,
            epochs=epochs,
            availability=availability,
            reveals=reveals,
            witnesses=witnesses,
            timeout_claims=claims,
            timeout_claim_attempts={
                str(match_id): str(claim_id) for match_id, claim_id in attempts_raw.items()
            },
            difficulty=difficulty,
            last_k_change_height=(
                None
                if document.get("last_k_change_height") is None
                else _as_int(document.get("last_k_change_height"), "last_k_change_height")
            ),
            timestamps=[_as_int(value, "timestamp") for value in timestamps_raw],
            proof_counts=[_as_int(value, "proofs_settled") for value in proof_counts_raw],
            minted=_as_int(document.get("minted"), "minted"),
            burned=_as_int(document.get("burned", 0), "burned"),
            minted_assets=_asset_totals(document.get("minted_assets"), "minted_assets"),
            burned_assets=_asset_totals(document.get("burned_assets"), "burned_assets"),
            pools=pools,
            htlcs=htlcs,
            swap_commits=swap_commits,
            tokens=tokens,
        )

    def copy(self) -> State:
        """A deep, independent copy that shares the state tree.

        The trie is immutable, so both states hold the same tree object and a
        mutation in either one rewrites only its own path and gives that state a
        new root; nothing has to be rebuilt. Everything mutable is copied, one
        level deep where that is enough (accounts get their own asset maps and
        coinbase queues) and by value where records are edited in place (pools,
        hash locks, claims, epoch records).

        This replaced a ``snapshot()``/``from_snapshot()`` round-trip, which cost
        ~290 ms per connected block at 50,000 accounts and rebuilt the whole root
        as a side effect -- the copy alone could undo the incremental tree.
        """
        return replace(
            self,
            accounts={address: account.clone() for address, account in self.accounts.items()},
            proofs=dict(self.proofs),
            proof_ids=dict(self.proof_ids),
            matches=dict(self.matches),
            miner_stats=_copy.deepcopy(self.miner_stats),
            # An epoch record and a claim record are copied shallowly: their
            # signed halves are frozen protocol models and the one field a later
            # block writes on either is a scalar of its own. Deep-copying them
            # was 95% of this copy on the live testnet chain (1,411 claims and
            # 257 epochs at height 1,600 came to 132 ms of a 139 ms copy), and
            # every connected block pays this copy at least twice: once in
            # ``connect_block`` and once in the pool's projection.
            epochs={epoch: record.clone() for epoch, record in self.epochs.items()},
            availability=_copy.deepcopy(self.availability),
            reveals={epoch: dict(entries) for epoch, entries in self.reveals.items()},
            witnesses=dict(self.witnesses),
            timeout_claims={
                claim_id: record.clone() for claim_id, record in self.timeout_claims.items()
            },
            timeout_claim_attempts=dict(self.timeout_claim_attempts),
            timestamps=list(self.timestamps),
            proof_counts=list(self.proof_counts),
            minted_assets=dict(self.minted_assets),
            burned_assets=dict(self.burned_assets),
            pools=_copy.deepcopy(self.pools),
            htlcs=_copy.deepcopy(self.htlcs),
            swap_commits=dict(self.swap_commits),
            tokens=dict(self.tokens),
            _tree=self._tree,
            _dirty=set(self._dirty),
        )


def _as_mapping(value: object, name: str) -> Mapping[str, object]:
    """Require a mapping field in a snapshot."""
    if not isinstance(value, Mapping):
        raise StateError(f"{name} must be a mapping in a state snapshot")
    return value


def _checked_asset_totals(value: Mapping[str, object], name: str) -> dict[str, int]:
    """Validate ``asset id -> total`` entries and return them as ints."""
    totals: dict[str, int] = {}
    for asset, amount in value.items():
        if not isinstance(asset, str) or not asset:
            raise StateError(f"{name} keys must be asset ids")
        if not isinstance(amount, int) or isinstance(amount, bool) or amount < 0:
            raise StateError(f"{name} amounts must be non-negative integers")
        totals[asset] = amount
    return totals


def _asset_totals(value: object, name: str) -> dict[str, int]:
    """Parse an optional ``asset id -> total`` map from a snapshot."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise StateError(f"{name} must be a mapping in a state snapshot")
    return _checked_asset_totals(value, name)


__all__ = [
    "ZERO_HASH",
    "Account",
    "EpochRecord",
    "HtlcRecord",
    "HtlcStatus",
    "MatchRecord",
    "MinerStats",
    "Pool",
    "ProofRecord",
    "State",
    "TimeoutClaimRecord",
    "TokenRecord",
    "WitnessRecord",
    "epoch_end_height",
    "epoch_of",
    "epoch_start_height",
    "first_matchable_epoch",
    "reveal_deadline_tip",
]
