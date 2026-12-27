"""Typed errors.

Every error raised on purpose by this package derives from :class:`SccpError`.
Where it is natural, the hierarchy also subclasses the built-in exception a
caller would expect (``ValueError`` for bad values, ``TypeError`` for wrong
types), so ``except ValueError`` keeps working while tests can still assert on a
specific type. See docs/design/PROTOCOL.md section 1.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # these modules are dependency-light; the imports are type-only
    from sccp.chain.block import BlockFailure
    from sccp.chain.tx import TxFailure
    from sccp.light.failures import LightFailure
    from sccp.protocol.verification import ProofFailure


class SccpError(Exception):
    """Base class for all errors raised by this package."""


class SccpTypeError(SccpError, TypeError):
    """A caller supplied a value of the wrong Python type."""


# --- configuration -----------------------------------------------------------


class ConfigError(SccpError, ValueError):
    """Invalid network parameters or configuration."""


class NetworkError(ConfigError):
    """Unknown network id."""


# --- serialization -----------------------------------------------------------


class SerializationError(SccpError, ValueError):
    """A value cannot be represented in canonical JSON."""


class RangeError(SerializationError):
    """An integer falls outside the consensus integer range."""


class DuplicateKeyError(SerializationError):
    """Two object keys collide after Unicode normalization."""


class UnsupportedTypeError(SerializationError, SccpTypeError):
    """A value of an unsupported Python type reached the encoder."""


# --- keys, addresses and wallets --------------------------------------------


class KeyEncodingError(SccpError, ValueError):
    """Key material has the wrong length or encoding."""


class AddressError(SccpError, ValueError):
    """A bech32 address is malformed, non-canonical or for another network."""


class KeyfileError(SccpError, ValueError):
    """A wallet keyfile is malformed or fails authentication."""


class PassphraseError(KeyfileError):
    """The supplied passphrase cannot decrypt the keyfile."""


class PostQuantumError(SccpError, RuntimeError):
    """A post-quantum primitive is unavailable or produced unusable output."""


class PQUnavailableError(PostQuantumError):
    """The installed ``cryptography`` backend has no ML-DSA provider."""


# --- chess -------------------------------------------------------------------


class ChessError(SccpError, ValueError):
    """Base class for chess-core failures."""


class PgnValidationError(ChessError):
    """A PGN is malformed, inconsistent or not a valid sccp game."""


class GameError(ChessError):
    """The game runner observed a rule violation, such as an illegal move."""


class OpeningBookError(ChessError):
    """The opening book is missing, malformed or violates the book rules."""


class EngineError(SccpError, RuntimeError):
    """A chess engine crashed, violated UCI or returned an illegal move."""


class EngineFetchError(EngineError):
    """An engine download failed its integrity check."""


# --- protocol ----------------------------------------------------------------


class ProtocolError(SccpError, ValueError):
    """Base class for protocol-level validation failures."""


class BeaconError(ProtocolError):
    """A beacon, commitment or reveal set is malformed or fails verification."""


class DrandUnavailableError(SccpError, RuntimeError):
    """The bundled BLS12-381 backend is missing, so drand cannot be checked.

    Deliberately not a :class:`BeaconError`: an absent ``py_ecc`` is an
    installation fault, and reporting a valid signature as invalid would
    misattribute a broken install to the beacon being verified.
    """


class PairingError(ProtocolError):
    """A matchup cannot be recomputed from the roster and beacon."""


class TranscriptError(ProtocolError):
    """A certificate, result attestation or transcript is inconsistent."""


class ClockError(ProtocolError):
    """A chess clock operation, receipt or clock-evidence bundle is invalid."""


class ProofVerificationError(ProtocolError):
    """A win proof failed verification.

    ``reason`` is a stable machine-readable code from
    :class:`sccp.protocol.verification.ProofFailure`; callers should branch on
    that rather than on the message text.
    """

    def __init__(self, reason: ProofFailure, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class RelayError(ProtocolError):
    """The match relay rejected a request (bad seat, illegal move, wrong state)."""


class RelayNotFound(RelayError):
    """The relay has no such resource: it answered 404.

    Distinct from a plain :class:`RelayError` because it is the one refusal that
    cannot change: a relay prunes closed sessions
    (:data:`sccp.miner.relay_store.CLOSED_SESSION_HISTORY`) and forgets the rest
    when its store is reset, so a 404 says the session is gone for good. Callers
    that keep asking -- or that retry the id on every poll -- turn one forgotten
    session into a request storm; the 2026-12-27 testnet outage was 1 859 of them
    asked 13 366 times in a minute by two processes at once.
    """


class RelayUnavailable(RelayError):
    """No relay answered: the transport failed or every attempt returned 5xx.

    Deliberately a subclass of :class:`RelayError` so existing handlers keep
    working, but distinct where it matters: failing over to another relay
    endpoint is only safe for this kind. A 4xx answer is the relay rejecting the
    request itself, and repeating it elsewhere would not help.
    """


class GossipError(ProtocolError):
    """A gossip envelope, peer table entry or sync response is invalid."""


# --- node --------------------------------------------------------------------


class NodeError(SccpError):
    """A node service request cannot be served."""


class NotFoundError(NodeError):
    """The requested block, account, epoch, match or game is unknown."""


class RateLimitError(NodeError):
    """A faucet request exceeds the relay-enforced grant policy."""

    def __init__(self, message: str, *, retry_after: int) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class FaucetError(NodeError):
    """The faucet is disabled, exhausted or asked for an unsupported amount."""


class OrphanBlockError(NodeError):
    """A submitted block's parent is unknown, so it waits in the orphan pool."""


class FaucetDisabledError(FaucetError):
    """The node was started without a faucet service."""


# --- ledger ------------------------------------------------------------------


class LedgerError(SccpError, ValueError):
    """Base class for chain, state, mempool, storage and wallet-service failures."""


class GenesisError(LedgerError):
    """A genesis document is missing, malformed or does not match the pinned hash."""


class TxValidationError(LedgerError):
    """A transaction failed validation.

    ``reason`` is a stable machine-readable code from
    :class:`sccp.chain.tx.TxFailure`; callers should branch on that rather than
    on the message text.
    """

    def __init__(self, reason: TxFailure, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class BlockValidationError(LedgerError):
    """A block failed validation.

    ``reason`` is a stable machine-readable code from
    :class:`sccp.chain.block.BlockFailure`. ``txid`` names the body transaction
    that failed, when there is one: a builder uses it to drop the transaction the
    chain refuses instead of rebuilding the same body forever (audit H-02).
    """

    def __init__(self, reason: BlockFailure, message: str, *, txid: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.txid = txid


class StateError(LedgerError):
    """A state transition is inconsistent with the ledger rules."""


class MempoolError(LedgerError):
    """A transaction or proof cannot enter the mempool."""


class ChainError(LedgerError):
    """A block cannot be appended, or the chain is inconsistent."""


class StorageError(LedgerError):
    """The SQLite store is corrupt, unreadable or on an unsupported schema."""


class TimeoutClaimError(LedgerError):
    """A timeout claim or dispute is invalid in the current state."""


class FinalityError(LedgerError):
    """A finality checkpoint, attestation or equivocation proof is invalid."""


class WalletServiceError(LedgerError):
    """A wallet-service request is malformed or not affordable."""


# --- light client ------------------------------------------------------------


class LightClientError(SccpError, ValueError):
    """A header, state proof or body proof failed the client's own checks.

    ``reason`` is a stable machine-readable code from
    :class:`sccp.light.failures.LightFailure`; callers (and tests) branch on
    that rather than on the message text.
    """

    def __init__(self, reason: LightFailure, message: str) -> None:
        super().__init__(message)
        self.reason = reason


# --- ratings -----------------------------------------------------------------


class RatingError(SccpError, ValueError):
    """A rating input or a settled game cannot produce a valid rating."""


# --- devnet ------------------------------------------------------------------


class DevnetError(SccpError):
    """The in-process devnet could not reach its stated goal."""


# --- miner -------------------------------------------------------------------


class MinerError(SccpError, RuntimeError):
    """The miner cannot act safely: refused match, clock, or relay response."""


class EpochPipelineError(MinerError):
    """The availability/reveal pipeline cannot keep the miner matchable."""
