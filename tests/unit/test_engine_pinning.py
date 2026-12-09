"""Engine artefact pinning: networks, identities and the miner policy."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import chess
import pytest

from sccp.chess.engines import (
    EngineIdentity,
    EngineProfile,
    bundle_fingerprint,
    engine_identity,
    network_digests,
    open_engine,
    verify_pinned_engine,
)
from sccp.chess.fetch import EngineRelease, fetch_engine, load_manifest, releases_from_document
from sccp.errors import EngineError, EngineFetchError


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _asset() -> dict[str, object]:
    return {
        "url": "https://example.invalid/engine.tar.gz",
        "sha256": "0" * 64,
        "member": "engine/stockfish",
    }


def _release(*, mode: str, networks: Mapping[str, object] | None = None) -> EngineRelease:
    release: dict[str, object] = {
        "version": "test",
        "network_mode": mode,
        "assets": {"macos": _asset()},
    }
    if networks is not None:
        release["networks"] = networks
    document = {"format": 1, "engines": {"stockfish-test": release}}
    return releases_from_document(document)["stockfish-test"]


def _manifest(
    tmp_path: Path, release: Mapping[str, object], *, name: str = "stockfish-test"
) -> Path:
    engine: dict[str, object] = {
        "version": "test",
        "assets": {"macos": _asset()},
        **release,
    }
    document = {"format": 1, "engines": {name: engine}}
    path = tmp_path / "engines.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def test_every_pinned_release_declares_its_network_mode() -> None:
    for release in load_manifest().values():
        assert release.network_mode in {"embedded", "external"}
        if release.network_mode == "embedded":
            # The archive digest is the network pin; a separate pin would be
            # unverifiable because there is no separate file to hash.
            assert not release.networks


def test_external_release_needs_pins_and_embedded_rejects_them() -> None:
    with pytest.raises(EngineFetchError, match="pins no networks"):
        _release(mode="external")
    with pytest.raises(EngineFetchError, match=r"embedded.*pins network files"):
        _release(mode="embedded", networks={"nn.nnue": {"sha256": "0" * 64}})


@pytest.mark.parametrize("name", ["../escape.nnue", "sub/dir.nnue", "..", ""])
def test_network_pins_must_be_plain_file_names(name: str) -> None:
    with pytest.raises(EngineFetchError, match=r"plain file name|empty network name"):
        _release(mode="external", networks={name: {"sha256": "0" * 64}})


def test_network_pin_digest_and_size_are_validated() -> None:
    with pytest.raises(EngineFetchError, match="lowercase sha256"):
        _release(mode="external", networks={"nn.nnue": {"sha256": "0" * 63}})
    with pytest.raises(EngineFetchError, match="bad size"):
        _release(mode="external", networks={"nn.nnue": {"sha256": "0" * 64, "size": 0}})
    with pytest.raises(EngineFetchError, match="not an object"):
        _release(mode="external", networks={"nn.nnue": "0" * 64})


def test_unknown_network_mode_is_rejected() -> None:
    with pytest.raises(EngineFetchError, match="network_mode"):
        _release(mode="bundled")


def test_bundle_fingerprint_separates_networks() -> None:
    binary = "a" * 64
    assert bundle_fingerprint(binary, {}) == binary
    first = bundle_fingerprint(binary, {"nn.nnue": "b" * 64})
    second = bundle_fingerprint(binary, {"nn.nnue": "c" * 64})
    assert first != second
    assert first.startswith(binary + ":nets=")
    assert len(first) <= 128
    assert first.isprintable()
    # Name and digest both matter: renaming a net is a different bundle.
    assert bundle_fingerprint(binary, {"other.nnue": "b" * 64}) != first
    # Deterministic across mapping order.
    assert bundle_fingerprint(binary, {"b": "1" * 64, "a": "2" * 64}) == bundle_fingerprint(
        binary, {"a": "2" * 64, "b": "1" * 64}
    )


def test_identity_hashes_declared_networks(tmp_path: Path) -> None:
    binary = tmp_path / "stockfish"
    binary.write_bytes(b"engine")
    (tmp_path / "nn-test.nnue").write_bytes(b"weights")
    profile = EngineProfile(name="stockfish-test", networks=("nn-test.nnue",))
    identity = engine_identity(binary, profile)
    assert identity.networks == {"nn-test.nnue": _digest(b"weights")}
    assert identity.fingerprint == bundle_fingerprint(_digest(b"engine"), identity.networks)
    with pytest.raises(EngineError, match="is missing"):
        network_digests(binary, ("missing.nnue",))


def _identity(tmp_path: Path, *, networks: Mapping[str, str] | None = None) -> EngineIdentity:
    binary = tmp_path / "stockfish"
    binary.write_bytes(b"engine")
    return EngineIdentity(
        profile="stockfish-test",
        binary=binary,
        binary_sha256=_digest(b"engine"),
        networks=networks or {},
    )


def test_matching_external_pins_pass(tmp_path: Path) -> None:
    manifest = _manifest(
        tmp_path, {"network_mode": "external", "networks": {"nn.nnue": {"sha256": "b" * 64}}}
    )
    verification = verify_pinned_engine(
        _identity(tmp_path, networks={"nn.nnue": "b" * 64}),
        manifest=manifest,
        platform_name="macos",
    )
    assert verification.ok
    assert verification.pinned
    assert verification.network_mode == "external"


def test_network_mismatch_and_missing_pins_are_reported(tmp_path: Path) -> None:
    manifest = _manifest(
        tmp_path, {"network_mode": "external", "networks": {"nn.nnue": {"sha256": "b" * 64}}}
    )
    swapped = verify_pinned_engine(
        _identity(tmp_path, networks={"nn.nnue": "c" * 64}),
        manifest=manifest,
        platform_name="macos",
    )
    assert not swapped.ok
    assert "manifest pins" in swapped.problems[0]

    absent = verify_pinned_engine(_identity(tmp_path), manifest=manifest, platform_name="macos")
    assert not absent.ok
    assert "does not load it" in absent.problems[0]


def test_extra_network_is_rejected_for_an_embedded_release(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path, {"network_mode": "embedded"})
    verification = verify_pinned_engine(
        _identity(tmp_path, networks={"nn.nnue": "b" * 64}),
        manifest=manifest,
        platform_name="macos",
    )
    assert not verification.ok
    assert "not pinned" in verification.problems[0]
    assert "embedded" in verification.problems[1]


def test_unlisted_profile_and_unreadable_manifest_are_unpinned(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path, {"network_mode": "embedded"}, name="other")
    verification = verify_pinned_engine(
        _identity(tmp_path), manifest=manifest, platform_name="macos"
    )
    assert not verification.pinned
    assert "not pinned in data/engines.json" in verification.problems[0]

    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    verification = verify_pinned_engine(_identity(tmp_path), manifest=broken, platform_name="macos")
    assert not verification.pinned
    assert "cannot read the engine manifest" in verification.problems[0]


def test_binary_pin_is_checked_when_present(tmp_path: Path) -> None:
    asset = {**_asset(), "binary_sha256": "d" * 64}
    manifest = _manifest(
        tmp_path,
        {"network_mode": "embedded", "assets": {"macos": asset}},
    )
    verification = verify_pinned_engine(
        _identity(tmp_path), manifest=manifest, platform_name="macos"
    )
    assert not verification.ok
    assert "binary has sha256" in verification.problems[0]


def _tgz(members: Mapping[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
        for name, payload in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            bundle.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def _external_manifest(tmp_path: Path, payload: bytes, network_digest: str) -> Path:
    document = {
        "format": 1,
        "engines": {
            "stockfish-test": {
                "version": "test",
                "network_mode": "external",
                "networks": {"nn.nnue": {"sha256": network_digest, "size": 7}},
                "assets": {
                    "macos": {
                        "url": "https://example.invalid/engine.tar.gz",
                        "sha256": _digest(payload),
                        "member": "engine/stockfish",
                    }
                },
            }
        },
    }
    path = tmp_path / "engines.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def test_fetch_extracts_and_verifies_external_networks(tmp_path: Path) -> None:
    payload = _tgz({"engine/stockfish": b"#!engine", "engine/nn.nnue": b"weights"})
    manifest = _external_manifest(tmp_path, payload, _digest(b"weights"))
    binary = fetch_engine(
        "stockfish-test",
        tmp_path / "bin",
        manifest_path=manifest,
        opener=lambda url: io.BytesIO(payload),
        platform_name="macos",
    )
    assert binary.read_bytes() == b"#!engine"
    assert (tmp_path / "bin" / "nn.nnue").read_bytes() == b"weights"


def test_bad_network_digest_installs_neither_file(tmp_path: Path) -> None:
    payload = _tgz({"engine/stockfish": b"#!engine", "engine/nn.nnue": b"weights"})
    manifest = _external_manifest(tmp_path, payload, "e" * 64)
    with pytest.raises(EngineFetchError, match="refusing to install"):
        fetch_engine(
            "stockfish-test",
            tmp_path / "bin",
            manifest_path=manifest,
            opener=lambda url: io.BytesIO(payload),
            platform_name="macos",
        )
    assert not (tmp_path / "bin" / "stockfish").exists()
    assert not (tmp_path / "bin" / "nn.nnue").exists()


class _FakeEngine:
    """Minimal stand-in for ``chess.engine.SimpleEngine``."""

    def __init__(self) -> None:
        self.options: dict[str, Any] = {"UCI_Chess960": None}
        self.quit_calls = 0

    def configure(self, options: Mapping[str, Any]) -> None:
        """Accept every option."""

    def quit(self) -> None:
        """Count the shutdown."""
        self.quit_calls += 1


def _fake_popen(monkeypatch: pytest.MonkeyPatch) -> _FakeEngine:
    fake = _FakeEngine()
    monkeypatch.setattr(chess.engine.SimpleEngine, "popen_uci", staticmethod(lambda path: fake))
    return fake


def test_require_pinned_engine_refuses_a_network_the_engine_does_not_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = tmp_path / "stockfish"
    binary.write_bytes(b"engine")
    manifest = _manifest(
        tmp_path, {"network_mode": "external", "networks": {"nn.nnue": {"sha256": "b" * 64}}}
    )
    fake = _fake_popen(monkeypatch)
    with pytest.raises(EngineError, match="is not pinned"):
        open_engine("stockfish-19", binary=binary, require_pinned=True, manifest=manifest)
    assert fake.quit_calls == 1


def test_open_engine_attaches_the_verification_without_the_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = tmp_path / "stockfish"
    binary.write_bytes(b"engine")
    _fake_popen(monkeypatch)
    engine = open_engine("stockfish-19", binary=binary)
    assert engine.fingerprint == _digest(b"engine")
    verification = engine.verification
    assert verification is not None
    assert verification.pinned  # stockfish-19 is in data/engines.json
    engine.close()
