"""``sccp verify``: offline PGN and proof checks."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from sccp.cli import app
from sccp.protocol.beacon import compute_beacon

from ._helpers import _devnet_resignation_proof, _proof_files, runner

# quicknet round 1, as published by https://api.drand.sh/<chain>/public/1.
DRAND_ROUND = 1
DRAND_SIGNATURE = (
    "b55e7cb2d5c613ee0b2e28d6750aabbb78c39dcc96bd9d38c2c2e12198df9557"
    "1de8e8e402a0cc48871c7089a2b3af4b"
)


def _write_context(
    path: Path, *, expected_round: int = DRAND_ROUND, **beacon_updates: object
) -> None:
    """Rewrite the context's beacon and pin the expected drand round."""
    context = json.loads(path.read_text(encoding="utf-8"))
    context["drand_round"] = expected_round
    context["beacon"].update(beacon_updates)
    path.write_text(json.dumps(context), encoding="utf-8")


@pytest.fixture()
def drand_match(
    signed_match_builder,
    protocol_params,
    protocol_accounts,
    protocol_book,
    protocol_beacon,
    protocol_availability,
    protocol_roster,
    protocol_public_keys,
):
    """A signed match whose beacon carries a real quicknet signature.

    Every derived artifact -- pairing, opening, certificate, proof -- is rebuilt
    from the mixed beacon, exactly as a chain that used drand would produce it.
    """
    beacon = compute_beacon(
        network=protocol_beacon.network,
        epoch=protocol_beacon.epoch,
        block_hash=protocol_beacon.block_hash,
        reveals=protocol_beacon.reveals,
        drand_round=DRAND_ROUND,
        drand_signature=DRAND_SIGNATURE,
    )
    match = signed_match_builder(
        params=protocol_params,
        certificate_accounts=protocol_accounts,
        book=protocol_book,
        beacon=beacon,
        roster=protocol_roster,
        public_keys=protocol_public_keys,
        availability={
            availability.miner: availability.commitment
            for availability in protocol_availability.values()
        },
    )
    return replace(match, availability=protocol_availability)


def test_help_lists_verify_commands() -> None:
    result = runner.invoke(app, ["verify", "--help"])
    assert result.exit_code == 0
    assert "pgn" in result.stdout


def test_verify_pgn(tmp_path: Path, match_tags: dict[str, str]) -> None:
    pgn = tmp_path / "game.pgn"
    headers = "".join(f'[{tag} "{value}"]\n' for tag, value in match_tags.items())
    pgn.write_text(f"{headers}\n1. f3 e5 2. g4 Qh4# 0-1\n", encoding="utf-8")

    human = runner.invoke(app, ["verify", "pgn", str(pgn)])
    assert human.exit_code == 0, human.output
    assert "game hash:" in human.stdout
    assert "0-1" in human.stdout

    machine = runner.invoke(app, ["--json", "verify", "pgn", str(pgn), "--network", "testnet"])
    assert machine.exit_code == 0, machine.output
    payload = json.loads(machine.stdout)
    assert payload["result"] == "0-1"
    assert payload["winner"] == "black"
    assert payload["plies"] == 4
    assert len(payload["game_hash"]) == 64


def test_verify_pgn_rejects_a_bad_game(tmp_path: Path) -> None:
    pgn = tmp_path / "bad.pgn"
    pgn.write_text("1. e4 e5 2. Ke3 1-0\n", encoding="utf-8")
    result = runner.invoke(app, ["verify", "pgn", str(pgn)])
    assert result.exit_code == 1
    assert "error:" in result.stderr


def test_verify_pgn_require_win(tmp_path: Path, match_tags: dict[str, str]) -> None:
    pgn = tmp_path / "short.pgn"
    headers = "".join(f'[{tag} "{value}"]\n' for tag, value in match_tags.items())
    pgn.write_text(f"{headers}\n1. f3 e5 2. g4 Qh4# 0-1\n", encoding="utf-8")

    result = runner.invoke(app, ["verify", "pgn", str(pgn), "--require-win"])
    assert result.exit_code == 1
    assert "at least" in result.stderr


def test_verify_proof_cli(signed_match, tmp_path: Path) -> None:
    document = _devnet_resignation_proof(signed_match)
    paths = _proof_files(signed_match, tmp_path, document)
    result = runner.invoke(
        app,
        [
            "--json",
            "verify",
            "proof",
            str(paths["proof"]),
            "--context",
            str(paths["context"]),
            "--book",
            str(paths["book"]),
            "--network",
            "devnet",
        ],
    )
    assert result.exit_code == 0, result.output + result.stderr
    payload = json.loads(result.stdout)
    assert payload["proof_id"] == document["proof_id"]
    assert payload["game_hash"] == document["game_hash"]
    assert payload["winner_seat"] == document["winner_seat"]


def test_verify_proof_cli_rejects_a_tampered_proof(signed_match, tmp_path: Path) -> None:
    document = _devnet_resignation_proof(signed_match)
    document["proof_id"] = "00" * 32
    paths = _proof_files(signed_match, tmp_path, document)

    result = runner.invoke(
        app,
        [
            "verify",
            "proof",
            str(paths["proof"]),
            "--context",
            str(paths["context"]),
            "--book",
            str(paths["book"]),
            "--network",
            "devnet",
        ],
    )
    assert result.exit_code == 1
    assert "error:" in result.stderr
    assert "proof id" in result.stderr


def test_verify_proof_cli_rejects_bad_json(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    result = runner.invoke(
        app,
        ["verify", "proof", str(bad), "--context", str(bad)],
    )
    assert result.exit_code == 1
    assert "not valid JSON" in result.stderr


def test_verify_proof_cli_accepts_a_drand_attested_beacon(drand_match, tmp_path: Path) -> None:
    document = _devnet_resignation_proof(drand_match)
    paths = _proof_files(drand_match, tmp_path, document)
    _write_context(paths["context"])

    result = runner.invoke(
        app,
        [
            "--json",
            "verify",
            "proof",
            str(paths["proof"]),
            "--context",
            str(paths["context"]),
            "--book",
            str(paths["book"]),
            "--network",
            "devnet",
        ],
    )
    assert result.exit_code == 0, result.output + result.stderr
    assert json.loads(result.stdout)["proof_id"] == document["proof_id"]


def test_verify_proof_cli_rejects_a_bad_drand_signature(drand_match, tmp_path: Path) -> None:
    document = _devnet_resignation_proof(drand_match)
    paths = _proof_files(drand_match, tmp_path, document)
    _write_context(paths["context"], drand_signature="00" * 48)

    result = runner.invoke(
        app,
        [
            "verify",
            "proof",
            str(paths["proof"]),
            "--context",
            str(paths["context"]),
            "--book",
            str(paths["book"]),
            "--network",
            "devnet",
        ],
    )
    assert result.exit_code == 1
    assert "drand signature does not verify" in result.stderr


def test_verify_proof_cli_enforces_the_expected_drand_round(drand_match, tmp_path: Path) -> None:
    document = _devnet_resignation_proof(drand_match)
    paths = _proof_files(drand_match, tmp_path, document)
    _write_context(paths["context"], expected_round=DRAND_ROUND + 1)

    result = runner.invoke(
        app,
        [
            "verify",
            "proof",
            str(paths["proof"]),
            "--context",
            str(paths["context"]),
            "--book",
            str(paths["book"]),
            "--network",
            "devnet",
        ],
    )
    assert result.exit_code == 1
    assert f"drand round is {DRAND_ROUND}" in result.stderr
