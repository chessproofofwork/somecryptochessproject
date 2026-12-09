"""Engine abstraction: UCI adapter, deterministic mocks (PROTOCOL.md section 7).

Engines are deliberately dumb: ``choose_move`` proposes a move and the game
runner is the only component that decides whether it is legal. That keeps one
legality gate (``chess.Board.is_legal``) in the consensus path instead of
trusting every adapter.

``fingerprint`` values identify the mover in a match certificate. For a real
engine it is the SHA-256 of the binary, which an operator can reproduce with
``sha256sum``; for the mock and scripted engines it commits to their
configuration, so two different scripts never look alike.
"""

from __future__ import annotations

import contextlib
import random
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import Final, Literal, Protocol

import chess
import chess.engine

from sccp.chess.fetch import detect_platform, load_manifest
from sccp.errors import EngineError, EngineFetchError

MOCK_VERSION: Final = "mock-v1"
"""Bumped when the mock mover's distribution changes."""


class Engine(Protocol):
    """Anything that can propose a move for the side to move."""

    name: str

    @property
    def fingerprint(self) -> str:
        """Stable identity of this engine configuration."""
        ...

    def choose_move(self, board: chess.Board, limit: chess.engine.Limit) -> chess.Move:
        """Return a move for ``board.turn``. May be illegal; the runner checks."""
        ...

    def close(self) -> None:
        """Release engine resources. Must be idempotent."""
        ...


def engine_fingerprint(binary: Path) -> str:
    """SHA-256 of an engine binary as lowercase hex."""
    digest = sha256()
    try:
        with binary.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError as exc:
        raise EngineError(f"cannot hash engine binary {binary}: {exc}") from None
    return digest.hexdigest()


def bundle_fingerprint(binary_sha256: str, networks: Mapping[str, str]) -> str:
    """The certificate fingerprint of a binary plus its evaluation networks.

    A binary-only engine keeps the historical 64-hex form, so existing
    certificates and their ``EngineFingerprint`` strings stay valid. An engine
    that loads external network files adds ``:nets=<32 hex>``: a digest over the
    sorted ``name=sha256`` pairs. Two engines with the same binary but different
    networks therefore never look alike, which is the property that makes a
    swapped network visible in a match certificate.
    """
    if not networks:
        return binary_sha256
    body = "|".join(f"{name}={networks[name]}" for name in sorted(networks))
    return f"{binary_sha256}:nets={sha256(body.encode()).hexdigest()[:32]}"


def network_digests(binary: Path, names: Iterable[str]) -> dict[str, str]:
    """SHA-256 of every declared network file beside ``binary``.

    A declared network that is missing is an error rather than an empty
    fingerprint: an operator who asked for a pinned engine must not silently get
    one without its evaluation weights.
    """
    digests: dict[str, str] = {}
    for name in names:
        path = binary.parent / name
        if not path.is_file():
            raise EngineError(f"engine {binary} declares network {name!r}, but {path} is missing")
        digests[name] = engine_fingerprint(path)
    return digests


@dataclass(frozen=True, slots=True)
class EngineIdentity:
    """What the certificate records about the mover: binary and networks."""

    profile: str
    binary: Path
    binary_sha256: str
    networks: Mapping[str, str] = field(default_factory=dict)

    @property
    def fingerprint(self) -> str:
        """The ``EngineFingerprint`` string for this configuration."""
        return bundle_fingerprint(self.binary_sha256, self.networks)


def engine_identity(binary: Path, profile: EngineProfile) -> EngineIdentity:
    """Hash ``binary`` and the networks ``profile`` declares beside it."""
    return EngineIdentity(
        profile=profile.name,
        binary=binary,
        binary_sha256=engine_fingerprint(binary),
        networks=network_digests(binary, profile.networks),
    )


@dataclass(slots=True)
class MockEngine:
    """A seeded random legal mover; identical seeds play identical games."""

    seed: int = 0
    name: str = "mock"
    verification: EngineVerification | None = None
    """Always ``None``: a mock has no binary to pin, but the attribute is part of
    what :func:`open_engine` hands back for every profile."""
    _rng: random.Random = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._rng = random.Random(self.seed)

    @property
    def fingerprint(self) -> str:
        """Stable id of ``(version, seed, name)``."""
        digest = sha256(f"{MOCK_VERSION}:{self.seed}:{self.name}".encode()).hexdigest()
        return f"{MOCK_VERSION}:{digest[:16]}"

    def choose_move(self, board: chess.Board, limit: chess.engine.Limit) -> chess.Move:
        moves = list(board.legal_moves)
        if not moves:
            raise EngineError(f"{self.name} has no legal move in {board.fen()}")
        return self._rng.choice(moves)

    def close(self) -> None:
        """A mock engine holds no resources."""


class ScriptedEngine:
    """Plays a fixed list of moves (SAN or :class:`chess.Move`) in order."""

    def __init__(self, moves: Iterable[str | chess.Move], *, name: str = "scripted") -> None:
        self.name = name
        self._script: list[str | chess.Move] = list(moves)
        self._next = 0
        script_text = ",".join(
            move.uci() if isinstance(move, chess.Move) else move for move in self._script
        )
        self.fingerprint = f"scripted:{sha256(script_text.encode()).hexdigest()[:16]}"

    def choose_move(self, board: chess.Board, limit: chess.engine.Limit) -> chess.Move:
        if self._next >= len(self._script):
            raise EngineError(f"{self.name} has no scripted move left at ply {board.ply() + 1}")
        entry = self._script[self._next]
        self._next += 1
        if isinstance(entry, chess.Move):
            if not board.is_legal(entry):
                raise EngineError(
                    f"{self.name} scripted move {entry.uci()} is illegal at ply {board.ply() + 1}"
                )
            return entry
        try:
            return board.parse_san(entry)
        except ValueError as exc:
            raise EngineError(
                f"{self.name} scripted move {entry!r} is illegal at ply {board.ply() + 1}: {exc}"
            ) from None

    def close(self) -> None:
        """A scripted engine holds no resources."""


class UciEngine:
    """Thin wrapper over :class:`chess.engine.SimpleEngine`."""

    identity: EngineIdentity
    verification: EngineVerification | None = None

    def __init__(
        self,
        engine: chess.engine.SimpleEngine,
        *,
        identity: EngineIdentity | None = None,
        name: str | None = None,
        fingerprint: str | None = None,
        options: Mapping[str, chess.engine.ConfigValue] | None = None,
    ) -> None:
        self._engine = engine
        self._closed = False
        # ``name``/``fingerprint`` remain for callers that already have an
        # identity from elsewhere (a rebuilt bundle, a test double). A real
        # engine is always opened through ``popen``, which hashes the binary and
        # its declared networks instead of taking either on trust.
        resolved = identity or EngineIdentity(
            profile=name or "engine",
            binary=Path(name or "engine"),
            binary_sha256=fingerprint or "",
        )
        self.identity = resolved
        self.name = resolved.profile
        self.fingerprint = resolved.fingerprint
        if options:
            try:
                engine.configure(dict(options))
            except chess.engine.EngineError as exc:
                engine.quit()
                raise EngineError(f"cannot configure {self.name}: {exc}") from None

    @classmethod
    def popen(
        cls,
        binary: Path,
        *,
        profile: str | EngineProfile | None = None,
        options: Mapping[str, chess.engine.ConfigValue] | None = None,
    ) -> UciEngine:
        """Start ``binary`` over UCI and record its identity.

        The fingerprint covers the binary and every network file the profile
        declares beside it, so a profile that turns on a protocol the binary
        does not speak by default (GNU Chess needs ``--uci``) is still the same
        mover as itself: the argv is part of the profile, not of the identity.

        Without a ``profile`` the binary is its own identity (no declared
        networks, name from the file), which is what a direct caller measuring
        one build wants.
        """
        selected = get_profile(profile) if profile is not None else EngineProfile(name=binary.stem)
        identity = engine_identity(binary, selected)
        try:
            engine = chess.engine.SimpleEngine.popen_uci([str(binary), *selected.args])
        except (OSError, chess.engine.EngineError) as exc:
            raise EngineError(f"cannot start engine {binary}: {exc}") from None
        try:
            return cls(engine, identity=identity, options=options)
        except EngineError:
            engine.quit()
            raise

    def supports_chess960(self) -> bool:
        """Whether the UCI handshake advertised ``UCI_Chess960``.

        The option itself is managed by python-chess, which sets it from
        ``board.chess960`` before every position and refuses to have it set
        through ``configure``; this only answers whether the binary can do
        Fischer Random at all.
        """
        return "UCI_Chess960" in self._engine.options

    def choose_move(self, board: chess.Board, limit: chess.engine.Limit) -> chess.Move:
        try:
            result = self._engine.play(board, limit)
        except chess.engine.EngineError as exc:
            raise EngineError(f"{self.name} failed at ply {board.ply() + 1}: {exc}") from None
        if result.move is None:
            raise EngineError(f"{self.name} returned no move in {board.fen()}")
        return result.move

    def analyse(
        self,
        board: chess.Board,
        limit: chess.engine.Limit,
        *,
        multipv: int = 1,
    ) -> chess.engine.InfoDict | list[chess.engine.InfoDict]:
        """Return scored principal variations for off-chain inspection.

        ``multipv`` is passed through to python-chess, which configures the
        engine's ``MultiPV`` option. No consensus rule uses this: a block never
        depends on an engine's opinion (`PROTOCOL.md` section 9.2), but an
        operator or an indexer may want to replay a stored PGN.
        """
        if self._closed:
            raise EngineError(f"{self.name} is closed")
        try:
            return self._engine.analyse(board, limit, multipv=max(1, multipv))
        except chess.engine.EngineError as exc:
            raise EngineError(f"{self.name} failed analysing {board.fen()}: {exc}") from None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(chess.engine.EngineError):  # already terminated
            self._engine.quit()

    def __enter__(self) -> UciEngine:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


EngineKind = Literal["uci", "mock"]

_DEFAULT_OPTIONS: Final[Mapping[str, chess.engine.ConfigValue]] = MappingProxyType(
    {"Threads": 1, "Hash": 16}
)


@dataclass(frozen=True, slots=True)
class EngineProfile:
    """A named engine configuration.

    ``kind`` says how to obtain the binary: ``mock`` needs none, ``uci`` needs
    ``--engine-path`` (or a binary fetched by ``scripts/fetch_engine.py``).

    ``args`` are extra argv entries before the binary starts speaking UCI. Most
    engines need none; GNU Chess only enables UCI when it is told to with
    ``--uci``, and refuses the protocol otherwise. ``options`` must match what
    the binary advertises: configuring an option an engine does not have is an
    error at start-up, so the profiles below list only real ones.
    """

    name: str
    kind: EngineKind = "uci"
    # ``default_factory`` rather than a ``MappingProxyType`` default: Python 3.11
    # rejects mappingproxy defaults as "mutable" (3.12+ allows them).
    options: Mapping[str, chess.engine.ConfigValue] = field(
        default_factory=lambda: _DEFAULT_OPTIONS
    )
    args: tuple[str, ...] = ()
    networks: tuple[str, ...] = ()
    """Network files this profile loads from beside the binary, by file name.

    Empty for an engine whose network is compiled in (every Stockfish build in
    ``data/engines.json``): the archive digest is then the network pin. When a
    profile names files, each one is hashed into the certificate fingerprint and
    a missing file is an error, so an operator cannot run "the pinned engine"
    without the weights it was pinned with.
    """


ENGINE_PROFILES: Final[Mapping[str, EngineProfile]] = MappingProxyType(
    {
        "mock": EngineProfile(name="mock", kind="mock", options=MappingProxyType({})),
        "stockfish-19": EngineProfile(name="stockfish-19"),
        "stockfish-18": EngineProfile(name="stockfish-18"),
        # A genuinely different engine in the testnet fleet, so the roster is
        # not six copies of Stockfish. No ``Threads`` option (GNU Chess has
        # none) and a 16 MiB hash, which is what ``open_engine`` used to set for
        # Stockfish anyway.
        "gnuchess": EngineProfile(
            name="gnuchess",
            options=MappingProxyType({"Hash": 16, "OwnBook": False}),
            args=("--uci",),
        ),
    }
)
"""Profiles pinned to binaries in ``data/engines.json``."""


def get_profile(profile: str | EngineProfile) -> EngineProfile:
    """Resolve a profile name, rejecting unknown ones."""
    if isinstance(profile, EngineProfile):
        return profile
    try:
        return ENGINE_PROFILES[profile]
    except KeyError:
        known = ", ".join(sorted(ENGINE_PROFILES))
        raise EngineError(f"unknown engine profile {profile!r}; known profiles: {known}") from None


@dataclass(frozen=True, slots=True)
class EngineVerification:
    """Whether one running engine matches the pins in ``data/engines.json``."""

    profile: str
    fingerprint: str
    pinned: bool
    """The manifest knows this profile."""
    network_mode: str | None
    problems: tuple[str, ...]

    @property
    def ok(self) -> bool:
        """Whether every check passed."""
        return not self.problems


def verify_pinned_engine(
    identity: EngineIdentity,
    *,
    manifest: Path | None = None,
    platform_name: str | None = None,
) -> EngineVerification:
    """Compare ``identity`` with the manifest's pins for its profile.

    ``network_mode: "embedded"`` releases are covered by the archive digest (a
    different network changes the binary, so the download itself would fail the
    pin), and an external network is checked file by file: every pinned file
    must be present with the pinned digest and no unpinned network may be
    loaded. A profile the manifest does not list is reported as unpinned rather
    than as a mismatch; the decision to refuse it belongs to
    ``open_engine(require_pinned=True)``, so the mock and GNU Chess profiles
    stay usable on a testnet.

    The binary is additionally checked against an optional ``binary_sha256`` pin
    on the platform asset. The manifest's primary pin is the archive digest (it
    is what :func:`sccp.chess.fetch.fetch_engine` verifies), so a release
    without a per-binary pin is not an error; it is one more check when the pin
    exists.
    """
    problems: list[str] = []
    try:
        releases = load_manifest(manifest)
    except EngineFetchError as exc:
        return EngineVerification(
            profile=identity.profile,
            fingerprint=identity.fingerprint,
            pinned=False,
            network_mode=None,
            problems=(f"cannot read the engine manifest: {exc}",),
        )
    release = releases.get(identity.profile)
    if release is None:
        return EngineVerification(
            profile=identity.profile,
            fingerprint=identity.fingerprint,
            pinned=False,
            network_mode=None,
            problems=(f"engine profile {identity.profile!r} is not pinned in data/engines.json",),
        )
    for name, digest in sorted(identity.networks.items()):
        pin = release.networks.get(name)
        if pin is None:
            problems.append(
                f"network {name!r} is loaded but not pinned for engine {release.name!r}"
            )
        elif pin.sha256 != digest:
            problems.append(
                f"network {name!r} has sha256 {digest}, but the manifest pins {pin.sha256}"
            )
    for name in sorted(release.networks):
        if name not in identity.networks:
            problems.append(
                f"engine {release.name!r} pins network {name!r}, but the running engine "
                "does not load it"
            )
    if identity.networks and release.network_mode != "external":
        problems.append(
            f"engine {release.name!r} declares an embedded network, so it cannot load "
            f"{', '.join(sorted(identity.networks))}"
        )
    try:
        selected_platform = platform_name or detect_platform()
    except EngineFetchError:
        selected_platform = None
    asset = release.assets.get(selected_platform) if selected_platform is not None else None
    if (
        asset is not None
        and asset.binary_sha256 is not None
        and asset.binary_sha256 != identity.binary_sha256
    ):
        problems.append(
            f"binary has sha256 {identity.binary_sha256}, but the manifest pins "
            f"{asset.binary_sha256}"
        )
    return EngineVerification(
        profile=identity.profile,
        fingerprint=identity.fingerprint,
        pinned=True,
        network_mode=release.network_mode,
        problems=tuple(problems),
    )


def open_engine(
    profile: str | EngineProfile,
    *,
    binary: Path | None = None,
    seed: int = 0,
    chess960: bool = False,
    require_pinned: bool = False,
    manifest: Path | None = None,
) -> UciEngine | MockEngine:
    """Build the engine described by ``profile``.

    ``mock`` ignores ``binary``; every other profile requires one and refuses to
    guess, because starting the wrong binary would silently change the
    certificate's fingerprint.

    ``chess960`` requires the binary to advertise ``UCI_Chess960``, which is what
    changes how it parses and reports castling. The option is *not* passed to
    ``configure``: python-chess manages it from ``board.chess960`` before every
    position, and since 1.11 a managed option cannot be configured at all, so
    setting it here would fail at start-up instead of enabling anything.

    ``require_pinned`` is the documented miner policy: the engine must match its
    manifest pins (binary and every declared network) or the process refuses to
    start. The verification result is attached to the engine as ``verification``
    either way, so a certificate can say what was actually checked.
    """
    selected = get_profile(profile)
    if selected.kind == "mock":
        return MockEngine(seed=seed, name=selected.name)
    if binary is None:
        raise EngineError(
            f"engine profile {selected.name!r} needs an explicit binary; "
            f"pass an engine path or run scripts/fetch_engine.py"
        )
    engine = UciEngine.popen(
        binary,
        profile=selected,
        options=dict(selected.options),
    )
    verification = verify_pinned_engine(engine.identity, manifest=manifest)
    engine.verification = verification
    if require_pinned and not verification.ok:
        engine.close()
        raise EngineError(
            f"engine profile {selected.name!r} is not pinned: " + "; ".join(verification.problems)
        )
    if chess960 and not engine.supports_chess960():
        engine.close()
        raise EngineError(
            f"engine profile {selected.name!r} does not advertise UCI_Chess960; "
            f"a Chess960 miner needs a Fischer Random capable build"
        )
    return engine
