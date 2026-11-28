"""End-to-end tests for the CLI (in-process, no subprocess)."""

from __future__ import annotations

import json
import os
import stat
import time
import webbrowser
from pathlib import Path
from typing import Any, ClassVar

import chess
import pytest
from typer.testing import CliRunner

from sccp.chess.pgn import validate_pgn
from sccp.cli import PASSPHRASE_ENV, app
from sccp.config import DEVNET, TESTNET, UNITS_PER_COIN
from sccp.crypto.address import address_version, encode_address
from sccp.crypto.pq import generate_hybrid_keypair, hybrid_keypair_from_seed
from sccp.crypto.wallet import read_header
from sccp.errors import RelayError
from sccp.protocol.transcript import (
    build_win_proof,
    create_result,
    expected_from_certificate,
    render_transcript_pgn,
    sign_result,
)
from sccp.token_notes import (
    C960_DESCRIPTION,
    UNAPPROVED_DESCRIPTION,
    load_token_notes,
    remember_token_note,
    token_notes_path,
)
from sccp.transport import client_for
from sccp.version import version_string
from sccp.wallet.pending import PendingEntry, load_pending, pending_path, save_pending

runner = CliRunner()
FAST = ["--kdf-n", "1024", "--created-at", "1700000000"]


@pytest.fixture()
def env(passphrase: str) -> dict[str, str]:
    return {PASSPHRASE_ENV: passphrase}


def _new(tmp_path: Path, env: dict[str, str], *extra: str) -> Any:
    path = tmp_path / "wallet.key"
    return runner.invoke(app, ["wallet", "new", "--out", str(path), *FAST, *extra], env=env)


def test_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == version_string()


def test_help_lists_wallet_commands() -> None:
    result = runner.invoke(app, ["wallet", "--help"])
    assert result.exit_code == 0
    for command in ("new", "address", "export-mnemonic", "import-mnemonic", "import-seed"):
        assert command in result.stdout


def test_new_prints_address_and_writes_keyfile(
    tmp_path: Path, env: dict[str, str], vectors: dict[str, Any]
) -> None:
    result = _new(tmp_path, env)
    assert result.exit_code == 0, result.output
    address = result.stdout.strip()
    assert address.startswith("sccpt1")

    keyfile = tmp_path / "wallet.key"
    assert stat.S_IMODE(keyfile.stat().st_mode) == 0o600
    document = json.loads(keyfile.read_text(encoding="utf-8"))
    assert document["address"] == address
    assert document["network"] == "testnet"
    assert document["created_at"] == 1700000000

    again = runner.invoke(app, ["wallet", "address", "--key", str(keyfile)])
    assert again.exit_code == 0
    assert again.stdout.strip() == address


def test_new_json_output(tmp_path: Path, env: dict[str, str]) -> None:
    result = runner.invoke(
        app, ["--json", "wallet", "new", "--out", str(tmp_path / "w.key"), *FAST], env=env
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert set(payload) == {"address", "network", "public_key", "scheme", "keyfile"}
    assert payload["scheme"] == "ed25519-mldsa65"
    assert payload["network"] == "testnet"
    assert payload["address"].startswith("sccpt1")
    # 1-byte tag + 32-byte Ed25519 key + 1952-byte ML-DSA-65 key.
    assert len(bytes.fromhex(payload["public_key"])) == 1985
    assert address_version(payload["address"]) == 1

    header = read_header(tmp_path / "w.key")
    assert header.version == 2
    assert header.scheme == "ed25519-mldsa65"
    assert header.address == payload["address"]

    addressed = runner.invoke(
        app, ["--json", "wallet", "address", "--key", str(tmp_path / "w.key")]
    )
    assert addressed.exit_code == 0, addressed.output
    assert json.loads(addressed.stdout)["scheme"] == "ed25519-mldsa65"


def test_the_scheme_flag_is_gone(tmp_path: Path, env: dict[str, str]) -> None:
    """There is one scheme, so ``--scheme`` must not exist at all."""
    result = runner.invoke(
        app,
        ["wallet", "new", "--out", str(tmp_path / "w.key"), "--scheme", "ed25519", *FAST],
        env=env,
    )
    assert result.exit_code == 2
    assert "No such option" in result.stderr


def test_miner_commands_do_not_refuse_a_hybrid_key() -> None:
    """Every keyfile is hybrid, so the old classical-only guard is gone."""
    import sccp.cli as cli

    assert not hasattr(cli, "_classical_keypair")


def test_export_and_import_hybrid_mnemonic(tmp_path: Path, env: dict[str, str]) -> None:
    created = _new(tmp_path, env)
    assert created.exit_code == 0, created.output
    source = str(tmp_path / "wallet.key")

    exported = runner.invoke(app, ["wallet", "export-mnemonic", "--key", source], env=env)
    assert exported.exit_code == 0, exported.output
    phrase = exported.stdout.strip()
    assert len(phrase.split()) == 24

    exported_json = runner.invoke(
        app, ["--json", "wallet", "export-mnemonic", "--key", source], env=env
    )
    assert exported_json.exit_code == 0, exported_json.output
    document = json.loads(exported_json.stdout)
    assert document["scheme"] == "ed25519-mldsa65"
    assert document["address"] == created.stdout.strip()
    assert document["mnemonic"] == phrase

    restored = tmp_path / "restored.key"
    imported = runner.invoke(
        app,
        ["wallet", "import-mnemonic", "--out", str(restored), *FAST],
        input=phrase + "\n",
        env=env,
    )
    assert imported.exit_code == 0, imported.output
    assert imported.stdout.strip().splitlines()[-1] == created.stdout.strip()
    assert read_header(restored).scheme == "ed25519-mldsa65"


def test_import_mnemonic_reads_the_phrase_from_a_file(tmp_path: Path, env: dict[str, str]) -> None:
    created = _new(tmp_path, env)
    assert created.exit_code == 0, created.output
    exported = runner.invoke(
        app, ["wallet", "export-mnemonic", "--key", str(tmp_path / "wallet.key")], env=env
    )
    assert exported.exit_code == 0, exported.output

    backup = tmp_path / "wallet.mnemonic"
    backup.write_text(exported.stdout, encoding="utf-8")
    backup.chmod(0o600)
    restored = tmp_path / "restored.key"
    # No stdin at all: the file is the whole input, which is what makes this
    # usable from a script and from a shell without a terminal.
    imported = runner.invoke(
        app,
        [
            "wallet",
            "import-mnemonic",
            "--out",
            str(restored),
            "--mnemonic-file",
            str(backup),
            *FAST,
        ],
        env=env,
    )
    assert imported.exit_code == 0, imported.output
    assert imported.stdout.strip().splitlines()[-1] == created.stdout.strip()

    backup.chmod(0o644)
    exposed = runner.invoke(
        app,
        [
            "wallet",
            "import-mnemonic",
            "--out",
            str(tmp_path / "other.key"),
            "--mnemonic-file",
            str(backup),
            *FAST,
        ],
        env=env,
    )
    assert exposed.exit_code == 1
    assert "chmod 600" in exposed.output


def test_import_seed_hex_restores_the_same_address(tmp_path: Path, env: dict[str, str]) -> None:
    """The raw-seed path derives exactly the key the seed names."""
    seed_hex = bytes(range(32)).hex()
    expected = encode_address(
        hybrid_keypair_from_seed(bytes.fromhex(seed_hex)).public_key_bytes, TESTNET
    )
    seed_file = tmp_path / "wallet.seed"
    seed_file.write_text(seed_hex + "\n", encoding="utf-8")
    seed_file.chmod(0o600)

    restored = tmp_path / "restored.key"
    imported = runner.invoke(
        app,
        ["wallet", "import-seed", "--out", str(restored), "--seed-file", str(seed_file), *FAST],
        env=env,
    )
    assert imported.exit_code == 0, imported.output
    assert imported.stdout.strip() == expected
    assert read_header(restored).address == expected

    # The phrase is an encoding of the same seed, so both imports must agree.
    exported = runner.invoke(app, ["wallet", "export-mnemonic", "--key", str(restored)], env=env)
    assert exported.exit_code == 0, exported.output
    from_phrase = tmp_path / "from-phrase.key"
    phrase_import = runner.invoke(
        app,
        [
            "wallet",
            "import-mnemonic",
            "--out",
            str(from_phrase),
            "--mnemonic-file",
            str(_write_secret(tmp_path / "wallet.mnemonic", exported.stdout)),
            *FAST,
        ],
        env=env,
    )
    assert phrase_import.exit_code == 0, phrase_import.output
    assert phrase_import.stdout.strip() == expected


def test_import_seed_rejects_a_malformed_or_exposed_seed(
    tmp_path: Path, env: dict[str, str]
) -> None:
    """A seed is 64 hex characters read from a file nobody else can read."""
    bad = tmp_path / "short.seed"
    bad.write_text("00ff\n", encoding="utf-8")
    bad.chmod(0o600)
    rejected = runner.invoke(
        app,
        ["wallet", "import-seed", "--out", str(tmp_path / "a.key"), "--seed-file", str(bad), *FAST],
        env=env,
    )
    assert rejected.exit_code == 1
    assert "64 characters" in rejected.output

    exposed = tmp_path / "exposed.seed"
    exposed.write_text("00" * 32 + "\n", encoding="utf-8")
    exposed.chmod(0o644)
    refused = runner.invoke(
        app,
        [
            "wallet",
            "import-seed",
            "--out",
            str(tmp_path / "b.key"),
            "--seed-file",
            str(exposed),
            *FAST,
        ],
        env=env,
    )
    assert refused.exit_code == 1
    assert "chmod 600" in refused.output


def _write_secret(path: Path, text: str) -> Path:
    """Write key material with the mode the CLI's readers require."""
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def test_network_override_and_mismatch(tmp_path: Path, env: dict[str, str]) -> None:
    mainnet = _new(tmp_path, env, "--network", "mainnet")
    assert mainnet.exit_code == 0, mainnet.output
    assert mainnet.stdout.strip().startswith("sccp1")
    keyfile = str(tmp_path / "wallet.key")

    ok = runner.invoke(app, ["wallet", "address", "--key", keyfile, "--network", "mainnet"])
    assert ok.exit_code == 0
    assert ok.stdout.strip() == mainnet.stdout.strip()

    clash = runner.invoke(app, ["--network", "testnet", "wallet", "address", "--key", keyfile])
    assert clash.exit_code == 1
    assert "belongs to network 'mainnet'" in clash.stderr


def test_existing_keyfile_requires_force(tmp_path: Path, env: dict[str, str]) -> None:
    assert _new(tmp_path, env).exit_code == 0
    clash = _new(tmp_path, env)
    assert clash.exit_code == 1
    assert "already exists" in clash.stderr
    forced = _new(tmp_path, env, "--force")
    assert forced.exit_code == 0, forced.output


def test_unknown_network_exits_two(tmp_path: Path, env: dict[str, str]) -> None:
    result = runner.invoke(
        app,
        ["--network", "regtest", "wallet", "new", "--out", str(tmp_path / "w.key"), *FAST],
        env=env,
    )
    assert result.exit_code == 2
    assert "regtest" in result.stderr


def test_export_and_import_mnemonic(
    tmp_path: Path, env: dict[str, str], vectors: dict[str, Any]
) -> None:
    assert _new(tmp_path, env).exit_code == 0
    source = str(tmp_path / "wallet.key")

    exported = runner.invoke(app, ["wallet", "export-mnemonic", "--key", source], env=env)
    assert exported.exit_code == 0, exported.output
    phrase = exported.stdout.strip()
    assert len(phrase.split()) == 24

    restored = tmp_path / "restored.key"
    imported = runner.invoke(
        app,
        ["wallet", "import-mnemonic", "--out", str(restored), *FAST],
        input=phrase + "\n",
        env=env,
    )
    assert imported.exit_code == 0, imported.output
    original = runner.invoke(app, ["wallet", "address", "--key", source])
    assert imported.stdout.strip().splitlines()[-1] == original.stdout.strip()


def test_passphrase_file(tmp_path: Path, passphrase: str) -> None:
    secret = tmp_path / "pass.txt"
    secret.write_text(passphrase + "\n", encoding="utf-8")
    secret.chmod(0o600)
    keyfile = tmp_path / "wallet.key"
    global_args = ["--passphrase-file", str(secret)]

    created = runner.invoke(
        app,
        [*global_args, "wallet", "new", "--out", str(keyfile), *FAST],
        env={PASSPHRASE_ENV: ""},
    )
    assert created.exit_code == 0, created.output

    exported = runner.invoke(
        app,
        [*global_args, "wallet", "export-mnemonic", "--key", str(keyfile)],
        env={PASSPHRASE_ENV: ""},
    )
    assert exported.exit_code == 0, exported.output
    assert len(exported.stdout.split()) == 24


def test_wrong_passphrase_is_reported(tmp_path: Path, env: dict[str, str]) -> None:
    assert _new(tmp_path, env).exit_code == 0
    wrong = runner.invoke(
        app,
        ["wallet", "export-mnemonic", "--key", str(tmp_path / "wallet.key")],
        env={PASSPHRASE_ENV: "wrong"},
    )
    assert wrong.exit_code == 1
    assert "cannot decrypt" in wrong.stderr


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


def _proof_files(signed_match, tmp_path: Path, proof_document=None) -> dict[str, Path]:
    proof = tmp_path / "proof.json"
    document = proof_document or signed_match.proof.model_dump(mode="json")
    proof.write_text(json.dumps(document), encoding="utf-8")

    context = tmp_path / "context.json"
    context.write_text(
        json.dumps(
            {
                "network": signed_match.params.network_id,
                "beacon": signed_match.beacon.model_dump(mode="json"),
                "roster": {
                    address: {
                        "public_key": signed_match.public_keys[address],
                        "max_games": 3,
                    }
                    for address in signed_match.roster
                },
                "availability": {
                    availability.miner: availability.commitment
                    for availability in signed_match.availability.values()
                },
            }
        ),
        encoding="utf-8",
    )

    book = tmp_path / "openings.json"
    book.write_text(
        json.dumps(
            {
                "format": 1,
                "books": {
                    signed_match.params.book_version: {
                        "lines": [
                            {
                                "name": "Test Italian",
                                "moves": ["e4", "e5", "Bc4", "Bc5"],
                            }
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return {"proof": proof, "context": context, "book": book}


def _devnet_resignation_proof(signed_match) -> dict[str, Any]:
    """A 21-ply, decisive resignation proof valid under stock devnet params."""
    certificate = signed_match.certificate
    moves = (
        "e4",
        "e5",
        "Bc4",
        "Bc5",
        "Nf3",
        "Nc6",
        "d3",
        "d6",
        "Nc3",
        "Nf6",
        "Be3",
        "Be6",
        "Qd2",
        "Qd7",
        "O-O",
        "O-O-O",
        "a3",
        "a6",
        "b3",
        "h6",
        "h3",
    )
    board = chess.Board()
    for san in moves:
        board.push(board.parse_san(san))
    assert board.outcome(claim_draw=False) is None
    assert board.turn == chess.BLACK
    pgn = render_transcript_pgn(
        certificate,
        board,
        result="1-0",
        termination="resignation",
    )
    parsed = validate_pgn(
        pgn,
        params=DEVNET,
        expected=expected_from_certificate(certificate),
        require_win=True,
    )
    result = create_result(certificate, parsed)
    by_address = {account.address: account for account in signed_match.accounts.values()}
    result = sign_result(result, certificate, "white", by_address[certificate.white].keypair)
    result = sign_result(result, certificate, "black", by_address[certificate.black].keypair)
    proof = build_win_proof(
        certificate,
        pgn,
        result.result_signatures,
        params=DEVNET,
    )
    return proof.model_dump(mode="json")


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


def test_matchmaker_help_lists_run() -> None:
    result = runner.invoke(app, ["matchmaker", "--help"])
    assert result.exit_code == 0
    assert "run" in result.stdout


def test_devnet_up_prints_a_summary() -> None:
    result = runner.invoke(app, ["devnet", "up", "--miners", "2", "--blocks", "4"])
    assert result.exit_code == 0, result.output
    assert "height 4" in result.stdout
    assert "proofs mined" in result.stdout


def test_devnet_up_json_payload() -> None:
    result = runner.invoke(app, ["--json", "devnet", "up", "--miners", "2", "--blocks", "4"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["height"] == 4
    assert payload["network"] == "devnet"
    assert payload["proofs"]


def test_devnet_up_only_runs_devnet() -> None:
    result = runner.invoke(app, ["--network", "testnet", "devnet", "up"])
    assert result.exit_code == 2
    assert "only runs the devnet network" in result.stderr


def test_devnet_help_lists_up() -> None:
    result = runner.invoke(app, ["devnet", "--help"])
    assert result.exit_code == 0
    assert "up" in result.stdout


# --- Node, miner, chain and faucet commands ---------------------------------


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    """A ``--data-dir`` holding a genesis-only devnet chain."""
    from sccp.chain.storage import Storage, persist_chain
    from sccp.node.service import NodeService

    path = tmp_path / "data"
    path.mkdir()
    service = NodeService.open(DEVNET)
    storage = Storage(path / "chain.sqlite")
    try:
        persist_chain(service.chain, storage)
    finally:
        storage.close()
        service.close()
    return path


@pytest.fixture()
def faucet_key(tmp_path: Path, passphrase: str) -> Path:
    """A keyfile for the devnet faucet, which the genesis funds."""
    from sccp.chain.genesis import faucet_keypair
    from sccp.crypto.wallet import KdfParams, create_wallet

    path = tmp_path / "faucet.key"
    create_wallet(
        path,
        "devnet",
        passphrase,
        seed=faucet_keypair("devnet").seed,
        kdf=KdfParams(n=1024),
        created_at=1_700_000_000,
    )
    return path


class _RecordingNode:
    """Stand-in for ``NodeClient`` that records what the CLI would submit.

    ``accounts`` models ``GET /v1/accounts/{address}``. An address that is not
    registered raises, which is what a node that is not running does: the command
    then falls back to ``--data-dir``.
    """

    submitted: ClassVar[list[Any]] = []
    accounts: ClassVar[dict[str, dict[str, object]]] = {}

    def __init__(self, url: str = "", **_: Any) -> None:
        self.url = url

    def account(self, address: str) -> dict[str, object]:
        try:
            return _RecordingNode.accounts[address]
        except KeyError:
            raise RelayError(f"cannot reach {self.url}: no account for {address}") from None

    def submit_transaction(self, tx: Any) -> dict[str, object]:
        _RecordingNode.submitted.append(tx)
        return {"network": tx.network, "txid": txid_of(tx), "accepted": True}

    def close(self) -> None:
        return None


def txid_of(tx: Any) -> str:
    from sccp.chain.tx import txid

    return txid(tx)


@pytest.fixture()
def recorded_node(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Patch the node client the CLI submits through and return its receipts."""
    import sccp.cli as cli

    _RecordingNode.submitted = []
    _RecordingNode.accounts = {}
    monkeypatch.setattr(cli, "NodeClient", _RecordingNode)
    return _RecordingNode.submitted


@pytest.fixture()
def node_accounts(recorded_node: list[Any]) -> dict[str, dict[str, object]]:
    """The accounts the stand-in node answers ``/v1/accounts`` with."""
    assert recorded_node == []
    return _RecordingNode.accounts


def account_document(address: str, *, spendable: int, nonce: int) -> dict[str, object]:
    """The document ``GET /v1/accounts/{address}`` returns for a funded account."""
    return {
        "network": DEVNET.network_id,
        "address": address,
        "balance": spendable,
        "immature": 0,
        "bonded": 0,
        "total": spendable,
        "nonce": nonce,
        "registered_until_epoch": None,
        "endpoint": None,
        "engine": None,
        "public_key": None,
        "banned_until": 0,
    }


MINER_ADDRESS = encode_address(hybrid_keypair_from_seed(bytes([9]) * 32).public_key_bytes, DEVNET)
NONCE_SECRET = "11" * 32


def test_m4_help_lists_the_new_commands() -> None:
    for group, command in (
        ("node", "run"),
        ("miner", "run"),
        ("miner", "register"),
        ("miner", "availability"),
        ("miner", "reveal"),
        ("chain", "info"),
        ("chain", "blocks"),
        ("chain", "account"),
        ("chain", "verify"),
        ("wallet", "balance"),
        ("wallet", "send"),
        ("wallet", "history"),
        ("faucet", "send"),
    ):
        result = runner.invoke(app, [group, "--help"])
        assert result.exit_code == 0, result.output
        assert command in result.stdout, (group, command)


def test_chain_commands_read_the_local_database(
    data_dir: Path, faucet_key: Path, env: dict[str, str]
) -> None:
    info = runner.invoke(
        app, ["--json", "--data-dir", str(data_dir), "chain", "info", "--network", "devnet"]
    )
    assert info.exit_code == 0, info.output
    payload = json.loads(info.stdout)
    assert payload["network"] == "devnet"
    assert payload["height"] == 0
    assert payload["difficulty"]["wins_required"] == DEVNET.wins_required

    blocks = runner.invoke(
        app, ["--json", "--data-dir", str(data_dir), "chain", "blocks", "--network", "devnet"]
    )
    assert blocks.exit_code == 0, blocks.output
    assert json.loads(blocks.stdout)[0]["height"] == 0

    address = runner.invoke(app, ["wallet", "address", "--key", str(faucet_key)])
    account = runner.invoke(
        app,
        [
            "--json",
            "--data-dir",
            str(data_dir),
            "chain",
            "account",
            address.stdout.strip(),
            "--network",
            "devnet",
        ],
    )
    assert account.exit_code == 0, account.output
    assert json.loads(account.stdout)["total"] > 0

    verify = runner.invoke(
        app, ["--data-dir", str(data_dir), "chain", "verify", "--network", "devnet"]
    )
    assert verify.exit_code == 0, verify.output
    assert "ok: 1 blocks replay to height 0" in verify.stdout


def test_chain_commands_need_a_database(tmp_path: Path) -> None:
    result = runner.invoke(app, ["--data-dir", str(tmp_path / "empty"), "chain", "info"])
    assert result.exit_code == 1
    output = " ".join(result.output.split())
    assert "no chain database" in output
    assert f"run `sccp --data-dir {tmp_path / 'empty'} node run --network testnet` first" in output


def test_node_run_serves_the_app(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn
    from fastapi import FastAPI

    served: dict[str, Any] = {}

    def fake_run(application: Any, *, host: str, port: int, **options: Any) -> None:
        served.update(app=application, host=host, port=port, options=options)

    monkeypatch.setattr(uvicorn, "run", fake_run)
    result = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "node", "run", "--network", "devnet", "--port", "18645"],
    )
    assert result.exit_code == 0, result.output
    assert "height 0" in result.stdout
    assert served["host"] == "127.0.0.1" and served["port"] == 18645
    assert isinstance(served["app"], FastAPI)


def test_node_run_forwards_approved_token_flags(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The node's approved registry is operator input, not a default guess."""
    import uvicorn

    from sccp.node.service import NodeService

    seen: dict[str, Any] = {}
    original = NodeService.open.__func__

    def spy(cls: Any, network: Any, **kwargs: Any) -> NodeService:
        seen["approved_tokens"] = kwargs.get("approved_tokens")
        return original(cls, network, **kwargs)

    monkeypatch.setattr(NodeService, "open", classmethod(spy))
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: None)
    token_id = "a" * 64
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "node",
            "run",
            "--network",
            "devnet",
            "--approved-token",
            "0042",
            "--approved-token",
            token_id,
        ],
    )
    assert result.exit_code == 0, result.output
    assert seen["approved_tokens"] == ["0042", token_id]


def test_node_run_validates_the_mining_options(data_dir: Path) -> None:
    missing = runner.invoke(
        app, ["--data-dir", str(data_dir), "node", "run", "--network", "devnet", "--mine"]
    )
    assert missing.exit_code == 2
    assert "--mine needs --miner-address" in missing.output

    invalid = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "node",
            "run",
            "--network",
            "devnet",
            "--mine",
            "--miner-address",
            "sccpt1nope",
        ],
    )
    assert invalid.exit_code == 2
    assert "not a valid devnet address" in invalid.output

    bad_poll = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "node",
            "run",
            "--network",
            "devnet",
            "--mine",
            "--miner-address",
            _devnet_address(),
            "--mine-poll-seconds",
            "0",
        ],
    )
    assert bad_poll.exit_code == 2
    assert "--mine-poll-seconds must be positive" in bad_poll.output

    bad_interval = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "node",
            "run",
            "--network",
            "devnet",
            "--mine",
            "--miner-address",
            _devnet_address(),
            "--mine-interval-seconds",
            "-1",
        ],
    )
    assert bad_interval.exit_code == 2
    assert "--mine-interval-seconds must not be negative" in bad_interval.output


def test_node_run_starts_the_settlement_miner(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uvicorn

    served: dict[str, Any] = {}
    monkeypatch.setattr(
        uvicorn, "run", lambda application, *, host, port, **options: served.update(app=application)
    )
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "node",
            "run",
            "--network",
            "devnet",
            "--mine",
            "--miner-address",
            _devnet_address(),
            "--no-mine-bootstrap",
        ],
    )
    assert result.exit_code == 0, result.output
    assert f"mining proof blocks for {_devnet_address()}" in result.stdout
    assert served["app"] is not None


def test_node_run_can_hide_the_faucet(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    served: dict[str, Any] = {}
    monkeypatch.setattr(
        uvicorn, "run", lambda application, *, host, port, **options: served.update(app=application)
    )
    result = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "node", "run", "--network", "devnet", "--no-faucet"],
    )
    assert result.exit_code == 0, result.output
    with client_for(served["app"]) as client:
        response = client.get("/v1/faucet")
    assert response.status_code == 404
    assert response.json()["detail"] == "the faucet is disabled"


def _devnet_address() -> str:
    return encode_address(hybrid_keypair_from_seed(bytes([9]) * 32).public_key_bytes, DEVNET)


def test_node_run_warns_about_a_peer_that_is_down(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: None)
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "node",
            "run",
            "--network",
            "devnet",
            "--peer",
            "http://127.0.0.1:1",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "did not answer" in result.output


def test_miner_run_reports_its_ticks(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from sccp.miner.engine_miner import EngineMiner, MinerTick

    assert _new(tmp_path, env, "--network", "devnet").exit_code == 0
    keyfile = tmp_path / "wallet.key"
    ticks = iter(
        [
            MinerTick(observed=1, joined=("m1",), moves=("m1:e4",)),
            MinerTick(observed=1, results=("m1:result",), proofs=("p1",)),
        ]
    )
    monkeypatch.setattr(EngineMiner, "run_once", lambda self: next(ticks))
    result = runner.invoke(
        app,
        [
            "--json",
            "miner",
            "run",
            "--network",
            "devnet",
            "--key",
            str(keyfile),
            "--engine-profile",
            "mock",
            "--relay",
            "http://127.0.0.1:8646",
            "--iterations",
            "2",
            "--poll-seconds",
            "0.01",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["network"] == "devnet"
    assert payload["polls"] == 2
    assert payload["joined"] == ["m1"]
    assert payload["proofs"] == ["p1"]
    assert payload["resignations"] == []


def test_miner_run_touches_the_heartbeat_after_every_poll(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The healthcheck's whole input is this file, so every poll has to move it.

    `autoheal` restarts a miner whose heartbeat stopped; if the loop only beat once
    at start-up, every miner would be restarted every window, and if it never beat
    at all the deployment would restart all four forever.
    """
    from sccp.miner.engine_miner import EngineMiner, MinerTick
    from sccp.miner.heartbeat import Heartbeat

    assert _new(tmp_path, env, "--network", "devnet").exit_code == 0
    heartbeat_file = tmp_path / "run" / "miner.heartbeat"
    stamps: list[int] = []

    def run_once(self: EngineMiner) -> MinerTick:
        # -1 means the file is not there yet: the CLI beats once before the first
        # poll, so a mistyped path fails at start-up instead of hours later.
        stamps.append(heartbeat_file.stat().st_mtime_ns if heartbeat_file.exists() else -1)
        return MinerTick()

    monkeypatch.setattr(EngineMiner, "run_once", run_once)
    result = runner.invoke(
        app,
        [
            "--json",
            "miner",
            "run",
            "--network",
            "devnet",
            "--key",
            str(tmp_path / "wallet.key"),
            "--engine-profile",
            "mock",
            "--iterations",
            "3",
            "--poll-seconds",
            "0.01",
            "--heartbeat-file",
            str(heartbeat_file),
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert len(stamps) == 3
    assert stamps[0] > 0, "the start-up beat did not land"
    assert stamps[1] > stamps[0] and stamps[2] > stamps[1], "a poll did not move the heartbeat"
    assert Heartbeat(heartbeat_file).fresh(300)


def test_miner_run_refuses_a_heartbeat_it_cannot_write(tmp_path: Path) -> None:
    """A heartbeat nobody can write is a healthcheck that can only ever fail."""
    blocker = tmp_path / "blocked"
    blocker.write_text("a file, not a directory", encoding="utf-8")
    result = runner.invoke(
        app,
        [
            "miner",
            "run",
            "--key",
            str(tmp_path / "wallet.key"),
            "--heartbeat-file",
            str(blocker / "heartbeat"),
        ],
    )
    assert result.exit_code == 2
    assert "--heartbeat-file" in result.output


def test_matchmaker_run_refuses_bad_sweep_settings(tmp_path: Path) -> None:
    config = tmp_path / "relay.json"
    config.write_text("{}", encoding="utf-8")
    result = runner.invoke(
        app, ["matchmaker", "run", "--config", str(config), "--sweep-seconds", "0"]
    )
    assert result.exit_code == 2
    assert "--sweep-seconds must be positive" in result.output


def test_miner_run_passes_the_relay_witness_keys_through(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from sccp.miner.engine_miner import EngineMiner, MinerTick

    assert _new(tmp_path, env, "--network", "devnet").exit_code == 0
    witness = generate_hybrid_keypair()
    seen: list[dict[str, str]] = []

    def capture(self: EngineMiner) -> MinerTick:
        seen.append(self.config.witness_key_map)
        return MinerTick()

    monkeypatch.setattr(EngineMiner, "run_once", capture)
    result = runner.invoke(
        app,
        [
            "--json",
            "miner",
            "run",
            "--network",
            "devnet",
            "--key",
            str(tmp_path / "wallet.key"),
            "--engine-profile",
            "mock",
            "--relay-witness-key",
            witness.public_key_hex,
            "--iterations",
            "1",
            "--poll-seconds",
            "0.01",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    address = encode_address(witness.public_key_bytes, DEVNET)
    assert seen == [{address: witness.public_key_hex}]


def test_miner_run_refuses_a_zero_ply_resignation_limit(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "miner",
            "run",
            "--key",
            str(tmp_path / "wallet.key"),
            "--resign-after-plies",
            "0",
        ],
    )
    assert result.exit_code == 2
    assert "--resign-after-plies must be at least 1 ply" in result.output


def test_miner_run_passes_the_resignation_policy_through(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from sccp.miner.engine_miner import EngineMiner, MinerTick

    assert _new(tmp_path, env, "--network", "devnet").exit_code == 0
    seen: list[int | None] = []

    def capture(self: EngineMiner) -> MinerTick:
        seen.append(self.config.resign_after_plies)
        return MinerTick(resignations=("m1",))

    monkeypatch.setattr(EngineMiner, "run_once", capture)
    result = runner.invoke(
        app,
        [
            "--json",
            "miner",
            "run",
            "--network",
            "devnet",
            "--key",
            str(tmp_path / "wallet.key"),
            "--engine-profile",
            "mock",
            "--resign-after-plies",
            "60",
            "--iterations",
            "1",
            "--poll-seconds",
            "0.01",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert seen == [60]
    assert json.loads(result.stdout)["resignations"] == ["m1"]


def test_relay_witness_keys_can_come_from_files(tmp_path: Path) -> None:
    """A hybrid key is 3 970 hex characters: the stack passes paths, not literals."""
    from sccp.cli import _witness_keys

    keypair = generate_hybrid_keypair()
    path = tmp_path / "witness-2.pub"
    path.write_text(keypair.public_key_hex + "\n", encoding="utf-8")

    pairs = _witness_keys(DEVNET, (), (path,))
    assert pairs == [(encode_address(keypair.public_key_bytes, DEVNET), keypair.public_key_hex)]


def test_node_run_needs_a_peer_before_it_polls_one(tmp_path: Path) -> None:
    result = runner.invoke(
        app, ["--data-dir", str(tmp_path), "node", "run", "--peer-poll-seconds", "5"]
    )
    assert result.exit_code == 2
    assert "--peer-poll-seconds needs --peer" in result.output


def test_miner_run_refuses_a_negative_move_delay(tmp_path: Path, env: dict[str, str]) -> None:
    """A negative delay is a typo, not a faster miner."""
    assert _new(tmp_path, env, "--network", "devnet").exit_code == 0
    result = runner.invoke(
        app,
        [
            "miner",
            "run",
            "--network",
            "devnet",
            "--key",
            str(tmp_path / "wallet.key"),
            "--engine-profile",
            "mock",
            "--move-delay-seconds",
            "-1",
        ],
        env=env,
    )
    assert result.exit_code == 2
    assert "--move-delay-seconds cannot be negative" in result.output


def test_miner_run_passes_the_slow_seat_role_through(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delay, the witness keys and the witness URLs all reach the miner."""
    from sccp.miner.engine_miner import EngineMiner, MinerTick

    assert _new(tmp_path, env, "--network", "devnet").exit_code == 0
    seen: list[tuple[float, tuple[str, ...], tuple[str, ...]]] = []

    def capture(self: EngineMiner) -> MinerTick:
        seen.append(
            (self.config.move_delay_seconds, self.config.witness_urls, self.config.witness_keys)
        )
        return MinerTick()

    monkeypatch.setattr(EngineMiner, "run_once", capture)
    result = runner.invoke(
        app,
        [
            "miner",
            "run",
            "--network",
            "devnet",
            "--key",
            str(tmp_path / "wallet.key"),
            "--engine-profile",
            "mock",
            "--move-delay-seconds",
            "110",
            "--witness-url",
            "http://witness-2:8647",
            "--iterations",
            "1",
            "--poll-seconds",
            "0.01",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    delay, urls, keys = seen[0]
    assert delay == 110.0
    assert urls == ("http://witness-2:8647",)
    assert keys == ()


def test_miner_run_refuses_a_bad_relay_witness_key(tmp_path: Path, env: dict[str, str]) -> None:
    assert _new(tmp_path, env, "--network", "devnet").exit_code == 0
    result = runner.invoke(
        app,
        [
            "miner",
            "run",
            "--network",
            "devnet",
            "--key",
            str(tmp_path / "wallet.key"),
            "--engine-profile",
            "mock",
            "--relay-witness-key",
            "not-hex",
        ],
        env=env,
    )
    assert result.exit_code == 2
    assert "not valid hex" in result.output


def test_miner_run_needs_a_binary_for_a_real_engine(tmp_path: Path, env: dict[str, str]) -> None:
    assert _new(tmp_path, env, "--network", "devnet").exit_code == 0
    result = runner.invoke(
        app,
        ["miner", "run", "--network", "devnet", "--key", str(tmp_path / "wallet.key")],
        env=env,
    )
    assert result.exit_code == 1
    assert "needs an explicit binary" in result.output


def test_miner_run_reads_the_availability_secret_file(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from sccp.miner.engine_miner import EngineMiner, MinerTick

    assert _new(tmp_path, env, "--network", "devnet").exit_code == 0
    secret_file = tmp_path / "miner-1.nonce"
    secret_file.write_text("11" * 32 + "\n", encoding="utf-8")
    seen: list[str | None] = []

    def capture(self: EngineMiner) -> MinerTick:
        seen.append(self.config.nonce_secret)
        return MinerTick()

    monkeypatch.setattr(EngineMiner, "run_once", capture)
    result = runner.invoke(
        app,
        [
            "--json",
            "miner",
            "run",
            "--network",
            "devnet",
            "--key",
            str(tmp_path / "wallet.key"),
            "--engine-profile",
            "mock",
            "--nonce-secret-file",
            str(secret_file),
            "--iterations",
            "1",
            "--poll-seconds",
            "0.01",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert seen == ["11" * 32]


def test_miner_run_refuses_a_bad_availability_secret(tmp_path: Path, env: dict[str, str]) -> None:
    assert _new(tmp_path, env, "--network", "devnet").exit_code == 0
    base = [
        "miner",
        "run",
        "--network",
        "devnet",
        "--key",
        str(tmp_path / "wallet.key"),
        "--engine-profile",
        "mock",
    ]
    not_hex = runner.invoke(app, [*base, "--nonce-secret", "not-hex"], env=env)
    assert not_hex.exit_code == 2
    assert "not valid hex" in not_hex.output

    short = runner.invoke(app, [*base, "--nonce-secret", "11" * 31], env=env)
    assert short.exit_code == 2
    assert "must be 32 bytes" in short.output

    secret_file = tmp_path / "miner-1.nonce"
    secret_file.write_text("11" * 32 + "\n", encoding="utf-8")
    both = runner.invoke(
        app,
        [*base, "--nonce-secret", "11" * 32, "--nonce-secret-file", str(secret_file)],
        env=env,
    )
    assert both.exit_code == 2
    assert "not both" in both.output


def test_miner_availability_reports_the_reveal_deadline(
    data_dir: Path,
    faucet_key: Path,
    env: dict[str, str],
    recorded_node: list[Any],
) -> None:
    """The commit names the tip by which the reveal has to be built.

    On a genesis-only chain the next block is in epoch 1, so availability targets
    ``epoch 1 + availability_lead`` = 3. A reveal for epoch 3 is only valid in a
    block of epoch 2, which is block 2 here: build it on tip 1 at the latest.
    """
    base = [
        "--data-dir",
        str(data_dir),
        "miner",
        "availability",
        "--network",
        "devnet",
        "--key",
        str(faucet_key),
        "--max-games",
        "3",
        "--node",
        "http://127.0.0.1:8645",
    ]
    human = runner.invoke(app, base, env=env)
    assert human.exit_code == 0, human.output
    assert "committed availability for epoch 3 (3 games)" in human.stdout
    assert "reveal by tip 1 (block 2 is the last of epoch 2)" in human.stdout
    assert len(recorded_node) == 1

    machine = runner.invoke(app, ["--json", *base], env=env)
    assert machine.exit_code == 0, machine.output
    payload = json.loads(machine.stdout)
    assert payload["epoch"] == 3
    assert payload["reveal_by_tip"] == 1
    assert payload["max_games"] == 3
    assert len(payload["nonce_secret"]) == 64


def test_miner_run_warns_that_the_secret_needs_a_node(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from sccp.miner.engine_miner import EngineMiner, MinerTick

    assert _new(tmp_path, env, "--network", "devnet").exit_code == 0
    monkeypatch.setattr(EngineMiner, "run_once", lambda self: MinerTick())
    result = runner.invoke(
        app,
        [
            "miner",
            "run",
            "--network",
            "devnet",
            "--key",
            str(tmp_path / "wallet.key"),
            "--engine-profile",
            "mock",
            "--nonce-secret",
            "11" * 32,
            "--iterations",
            "1",
            "--poll-seconds",
            "0.01",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert "needs --node" in result.output


def test_miner_run_refuses_bad_poll_settings(tmp_path: Path, env: dict[str, str]) -> None:

    assert _new(tmp_path, env, "--network", "devnet").exit_code == 0
    result = runner.invoke(
        app,
        [
            "miner",
            "run",
            "--network",
            "devnet",
            "--key",
            str(tmp_path / "wallet.key"),
            "--engine-profile",
            "mock",
            "--poll-seconds",
            "0",
        ],
        env=env,
    )
    assert result.exit_code == 2
    assert "must be positive" in result.output


def test_wallet_balance_and_empty_history(
    data_dir: Path, faucet_key: Path, env: dict[str, str]
) -> None:
    balance = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "balance",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
        ],
        env=env,
    )
    assert balance.exit_code == 0, balance.output
    assert "1000000.00000000" in balance.stdout

    history = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "history",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
        ],
        env=env,
    )
    assert history.exit_code == 0, history.output
    assert "no transactions" in history.stdout


def test_wallet_send_submits_a_signed_transfer(
    data_dir: Path, faucet_key: Path, env: dict[str, str], recorded_node: list[Any]
) -> None:
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "send",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
            "--to",
            MINER_ADDRESS,
            "--amount",
            "10",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert "sent 10.00000000" in result.stdout
    assert len(recorded_node) == 1
    tx = recorded_node[0]
    assert tx.type == "transfer"
    assert tx.payload["amount"] == 1_000_000_000


def test_wallet_send_works_with_only_a_node_and_no_chain_database(
    tmp_path: Path,
    env: dict[str, str],
    recorded_node: list[Any],
    node_accounts: dict[str, dict[str, object]],
) -> None:
    """A node that answers supplies the balance and nonce: no sync, no --data-dir."""
    data_dir = tmp_path / "no-chain"
    data_dir.mkdir()
    key = tmp_path / "alice.key"
    created = runner.invoke(
        app, ["wallet", "new", "--out", str(key), "--network", "devnet", *FAST], env=env
    )
    assert created.exit_code == 0, created.output
    address = created.stdout.strip()
    node_accounts[address] = account_document(address, spendable=50 * UNITS_PER_COIN, nonce=7)

    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "send",
            "--network",
            "devnet",
            "--key",
            str(key),
            "--to",
            MINER_ADDRESS,
            "--amount",
            "10",
            "--node",
            "http://testnet.example:8645",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert "sent 10.00000000" in result.stdout
    assert not (data_dir / "chain.sqlite").exists()
    assert len(recorded_node) == 1
    transfer = recorded_node[0]
    assert transfer.nonce == 7
    assert transfer.payload["amount"] == 10 * UNITS_PER_COIN


def test_wallet_send_takes_the_nonce_from_the_node_not_the_local_chain(
    data_dir: Path,
    faucet_key: Path,
    env: dict[str, str],
    recorded_node: list[Any],
    node_accounts: dict[str, dict[str, object]],
) -> None:
    """The node checks the nonce, so its answer wins over a chain that lags it."""
    from sccp.chain.genesis import faucet_keypair

    address = encode_address(faucet_keypair("devnet").public_key_bytes, DEVNET)
    node_accounts[address] = account_document(address, spendable=5 * UNITS_PER_COIN, nonce=9)

    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "send",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
            "--to",
            MINER_ADDRESS,
            "--amount",
            "4",
            "--node",
            "http://testnet.example:8645",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert recorded_node[0].nonce == 9


def test_wallet_send_refusal_names_the_node_it_read_the_balance_from(
    data_dir: Path,
    faucet_key: Path,
    env: dict[str, str],
    recorded_node: list[Any],
    node_accounts: dict[str, dict[str, object]],
) -> None:
    """A refusal built on a node's numbers quotes the node, not --data-dir."""
    from sccp.chain.genesis import faucet_keypair

    address = encode_address(faucet_keypair("devnet").public_key_bytes, DEVNET)
    node_accounts[address] = account_document(address, spendable=5 * UNITS_PER_COIN, nonce=0)

    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "send",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
            "--to",
            MINER_ADDRESS,
            "--amount",
            "12",
            "--node",
            "http://testnet.example:8645",
        ],
        env=env,
    )
    assert result.exit_code == 1
    assert "has 5.00000000 spendable" in result.stderr
    assert "this balance came from the node at http://testnet.example:8645" in result.stderr
    assert recorded_node == []


def test_wallet_send_reports_a_node_it_cannot_read(
    data_dir: Path, faucet_key: Path, env: dict[str, str], recorded_node: list[Any]
) -> None:
    """An explicit --node that does not answer stops the command; it does not sign."""
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "send",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
            "--to",
            MINER_ADDRESS,
            "--amount",
            "10",
            "--node",
            "http://testnet.example:8645",
        ],
        env=env,
    )
    assert result.exit_code == 1
    assert "cannot read" in result.stderr
    assert "http://testnet.example:8645" in result.stderr
    assert recorded_node == []


def test_wallet_balance_reads_the_node_without_a_chain_database(
    tmp_path: Path,
    env: dict[str, str],
    recorded_node: list[Any],
    node_accounts: dict[str, dict[str, object]],
) -> None:
    """`wallet balance --node` works off a node alone, and says where it read."""
    data_dir = tmp_path / "no-chain"
    data_dir.mkdir()
    key = tmp_path / "bob.key"
    created = runner.invoke(
        app, ["wallet", "new", "--out", str(key), "--network", "devnet", *FAST], env=env
    )
    assert created.exit_code == 0, created.output
    address = created.stdout.strip()
    node_accounts[address] = account_document(address, spendable=50 * UNITS_PER_COIN, nonce=2)

    result = runner.invoke(
        app,
        [
            "--json",
            "--data-dir",
            str(data_dir),
            "wallet",
            "balance",
            "--network",
            "devnet",
            "--key",
            str(key),
            "--node",
            "http://testnet.example:8645",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["spendable"] == 50 * UNITS_PER_COIN
    assert payload["source"] == "http://testnet.example:8645"
    assert not (data_dir / "chain.sqlite").exists()
    assert recorded_node == []


def test_wallet_balance_falls_back_when_the_default_node_is_another_network(
    data_dir: Path,
    faucet_key: Path,
    env: dict[str, str],
    recorded_node: list[Any],
    node_accounts: dict[str, dict[str, object]],
) -> None:
    """A default node on another network must not hide the chain --data-dir holds."""
    from sccp.chain.genesis import faucet_keypair

    address = encode_address(faucet_keypair("devnet").public_key_bytes, DEVNET)
    node_accounts[address] = {
        **account_document(address, spendable=0, nonce=0),
        "network": "mainnet",
    }

    result = runner.invoke(
        app,
        [
            "--json",
            "--data-dir",
            str(data_dir),
            "wallet",
            "balance",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["spendable"] == 1_000_000 * UNITS_PER_COIN
    assert payload["source"] == str(data_dir / "chain.sqlite")

    # Named explicitly, the same node is a mistake worth stopping for.
    rejected = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "balance",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
            "--node",
            "http://mainnet.example:8645",
        ],
        env=env,
    )
    assert rejected.exit_code == 1
    assert "serves mainnet, not devnet" in rejected.stderr
    assert recorded_node == []


def test_wallet_send_transfers_between_two_new_wallets(
    tmp_path: Path,
    data_dir: Path,
    env: dict[str, str],
    recorded_node: list[Any],
) -> None:
    """Create two wallets, fund one, and send coins to the other through the CLI."""
    from sccp.chain.genesis import faucet_keypair
    from sccp.chain.mempool import Mempool
    from sccp.chain.storage import Storage
    from sccp.config import coins_to_units
    from sccp.miner.block_builder import BlockBuilder
    from sccp.node.service import NodeService
    from sccp.wallet.service import WalletService

    alice_key = tmp_path / "alice.key"
    bob_key = tmp_path / "bob.key"
    wallets = (("alice", alice_key), ("bob", bob_key))
    addresses: dict[str, str] = {}
    for name, path in wallets:
        created = runner.invoke(
            app,
            ["wallet", "new", "--out", str(path), "--network", "devnet", *FAST],
            env=env,
        )
        assert created.exit_code == 0, created.output
        addresses[name] = created.stdout.strip()

    # New wallets start empty, so mine a faucet transfer that funds Alice.
    faucet = faucet_keypair("devnet")
    miner = hybrid_keypair_from_seed(bytes([9]) * 32)
    service = NodeService.open(DEVNET, storage=Storage(data_dir / "chain.sqlite"))
    try:
        pool = Mempool(params=DEVNET, tip_state=service.chain.state, book=service.chain.book)
        pool.add_transaction(
            WalletService(DEVNET, pool.projection).build_transfer(
                faucet, addresses["alice"], coins_to_units(100)
            )
        )
        funding = BlockBuilder(
            params=DEVNET, chain=service.chain, mempool=pool, keypair=miner
        ).build(timestamp=1_700_000_001)
        assert funding is not None
        assert service.ingest_block(funding).accepted
    finally:
        service.close()

    sent = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "send",
            "--network",
            "devnet",
            "--key",
            str(alice_key),
            "--to",
            addresses["bob"],
            "--amount",
            "10",
        ],
        env=env,
    )
    assert sent.exit_code == 0, sent.output
    assert f"sent 10.00000000 to {addresses['bob']}" in sent.stdout
    assert len(recorded_node) == 1
    transfer = recorded_node[0]
    assert transfer.sender == addresses["alice"]
    assert transfer.payload["to"] == addresses["bob"]
    assert transfer.payload["amount"] == 10 * UNITS_PER_COIN

    # The recording node does not mine, so put the submitted transfer in a block
    # before reading the balances back through the CLI.
    service = NodeService.open(DEVNET, storage=Storage(data_dir / "chain.sqlite"))
    try:
        pool = Mempool(params=DEVNET, tip_state=service.chain.state, book=service.chain.book)
        pool.add_transaction(transfer)
        block = BlockBuilder(params=DEVNET, chain=service.chain, mempool=pool, keypair=miner).build(
            timestamp=1_700_000_002
        )
        assert block is not None
        assert service.ingest_block(block).accepted
    finally:
        service.close()

    balances: dict[str, Any] = {}
    for name, path in wallets:
        result = runner.invoke(
            app,
            [
                "--json",
                "--data-dir",
                str(data_dir),
                "wallet",
                "balance",
                "--network",
                "devnet",
                "--key",
                str(path),
            ],
            env=env,
        )
        assert result.exit_code == 0, result.output
        balances[name] = json.loads(result.stdout)

    assert balances["alice"]["spendable"] == (
        100 * UNITS_PER_COIN - 10 * UNITS_PER_COIN - DEVNET.min_fee
    )
    assert balances["bob"]["spendable"] == 10 * UNITS_PER_COIN


def test_wallet_send_refuses_an_empty_chain_in_coins(
    tmp_path: Path, data_dir: Path, env: dict[str, str], recorded_node: list[Any]
) -> None:
    """A genesis-only chain reports zero spendable; say why, in coins."""
    key = tmp_path / "empty.key"
    created = runner.invoke(
        app, ["wallet", "new", "--out", str(key), "--network", "devnet", *FAST], env=env
    )
    assert created.exit_code == 0, created.output

    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "send",
            "--network",
            "devnet",
            "--key",
            str(key),
            "--to",
            MINER_ADDRESS,
            "--amount",
            "12",
        ],
        env=env,
    )
    assert result.exit_code == 1
    # 12 coins plus the minimum fee, printed as coins rather than base units.
    assert "has 0.00000000 spendable" in result.stderr
    assert "needs 12.00001000 (12.00000000 plus a 0.00001000 fee)" in result.stderr
    assert "holds only the genesis block" in result.stderr
    assert recorded_node == []


def test_wallet_balance_points_out_a_chain_with_no_blocks(
    tmp_path: Path, data_dir: Path, env: dict[str, str], recorded_node: list[Any]
) -> None:
    key = tmp_path / "empty.key"
    created = runner.invoke(
        app, ["wallet", "new", "--out", str(key), "--network", "devnet", *FAST], env=env
    )
    assert created.exit_code == 0, created.output

    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "balance",
            "--network",
            "devnet",
            "--key",
            str(key),
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert "spendable 0.00000000" in result.stdout
    assert "holds only the genesis block" in result.stderr


def test_wallet_balance_is_quiet_on_a_funded_genesis_chain(
    data_dir: Path, faucet_key: Path, env: dict[str, str], recorded_node: list[Any]
) -> None:
    """The note explains an empty balance only; genesis funds are not a puzzle."""
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "balance",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert "spendable 1000000.00000000" in result.stdout
    assert result.stderr == ""


def test_miner_register_availability_and_reveal(
    data_dir: Path,
    faucet_key: Path,
    env: dict[str, str],
    recorded_node: list[Any],
) -> None:
    common = ["--data-dir", str(data_dir)]

    register = runner.invoke(
        app,
        [
            *common,
            "miner",
            "register",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
            "--endpoint",
            "tcp://alice.example:8646",
            "--bond",
            "10",
        ],
        env=env,
    )
    assert register.exit_code == 0, register.output
    assert "registered" in register.stdout

    availability = runner.invoke(
        app,
        [
            *common,
            "miner",
            "availability",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
            "--max-games",
            "3",
            "--nonce-secret",
            NONCE_SECRET,
        ],
        env=env,
    )
    assert availability.exit_code == 0, availability.output
    assert NONCE_SECRET in availability.stdout

    reveal = runner.invoke(
        app,
        [
            *common,
            "miner",
            "reveal",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
            "--nonce-secret",
            NONCE_SECRET,
        ],
        env=env,
    )
    assert reveal.exit_code == 0, reveal.output
    assert "revealed for epoch" in reveal.stdout

    assert [tx.type for tx in recorded_node] == ["register", "availability", "reveal"]
    assert recorded_node[0].payload["bond"] == 1_000_000_000


def test_faucet_send_is_limited_to_test_networks(
    data_dir: Path, env: dict[str, str], recorded_node: list[Any]
) -> None:
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "faucet",
            "send",
            "--network",
            "devnet",
            "--to",
            MINER_ADDRESS,
            "--amount",
            "1000",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert "faucet sent 1000.00000000" in result.stdout
    assert recorded_node[0].payload["amount"] == 100_000_000_000

    rejected = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "faucet", "send", "--network", "mainnet", "--to", "x"],
        env=env,
    )
    assert rejected.exit_code == 2
    assert "has no faucet" in rejected.output


def test_faucet_send_reads_the_faucet_account_from_the_node(
    tmp_path: Path,
    env: dict[str, str],
    node_accounts: dict[str, dict[str, object]],
    recorded_node: list[Any],
) -> None:
    from sccp.chain.genesis import faucet_keypair

    sender = encode_address(faucet_keypair(DEVNET.network_id).public_key_bytes, DEVNET)
    node_accounts[sender] = account_document(sender, spendable=500_000_000_000, nonce=5)
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(tmp_path / "no-chain-here"),
            "faucet",
            "send",
            "--network",
            "devnet",
            "--to",
            MINER_ADDRESS,
            "--amount",
            "10",
            "--node",
            "http://node.test:8645",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert "faucet sent 10.00000000" in result.stdout
    assert recorded_node[0].nonce == 5, "the nonce must be the one the node reported"
    assert recorded_node[0].sender == sender


def test_faucet_send_cites_the_node_that_reported_no_coins(
    data_dir: Path,
    env: dict[str, str],
    node_accounts: dict[str, dict[str, object]],
    recorded_node: list[Any],
) -> None:
    from sccp.chain.genesis import faucet_keypair

    sender = encode_address(faucet_keypair(DEVNET.network_id).public_key_bytes, DEVNET)
    node_accounts[sender] = account_document(sender, spendable=0, nonce=0)
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "faucet",
            "send",
            "--network",
            "devnet",
            "--to",
            MINER_ADDRESS,
            "--amount",
            "10",
            "--node",
            "http://node.test:8645",
        ],
        env=env,
    )
    assert result.exit_code == 1
    assert "0.00000000 spendable" in result.output
    assert "this balance came from the node at http://node.test:8645" in result.output
    assert "genesis block" not in result.output, "a node answered, so --data-dir is not at fault"
    assert recorded_node == []


def test_devnet_up_accepts_only_mock_engines() -> None:
    ok = runner.invoke(app, ["devnet", "up", "--miners", "2", "--blocks", "2", "--engines", "mock"])
    assert ok.exit_code == 0, ok.output
    rejected = runner.invoke(app, ["devnet", "up", "--engines", "stockfish-19"])
    assert rejected.exit_code == 2
    assert "only supports --engines mock" in rejected.output


def test_miner_register_accepts_a_chain_registered_token_variant(
    data_dir: Path,
    faucet_key: Path,
    env: dict[str, str],
    recorded_node: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A miner joins a token by naming the variant the chain registered.

    ``NetworkParams`` only knows the built-ins; the registration validator in
    ``WalletService`` resolves the local chain's token registry, so the CLI must
    not reject the token name before that lookup runs.
    """
    from contextlib import contextmanager

    import sccp.cli as cli
    from sccp.chain.state import TokenRecord
    from sccp.config import VariantParams, derive_variant_asset_id
    from sccp.node.service import NodeService

    token = VariantParams(
        name="dragonchess",
        rules="chess",
        ruleset="standard",
        asset=derive_variant_asset_id("dragonchess", "DRG", 8, "standard"),
        symbol="DRG",
        display_name="Dragon Chess",
        subsidy=50 * UNITS_PER_COIN,
        min_plies=DEVNET.min_plies,
    )
    service = NodeService.open(DEVNET)
    service.chain.state.tokens[token.name] = TokenRecord(
        name=token.name,
        variant=token,
        owner=read_header(faucet_key).address,
        registered_at_height=0,
    )

    @contextmanager
    def local_node(_ctx: Any, _network: str | None) -> Any:
        yield service

    monkeypatch.setattr(cli, "_local_node", local_node)
    try:
        result = runner.invoke(
            app,
            [
                "--data-dir",
                str(data_dir),
                "miner",
                "register",
                "--network",
                "devnet",
                "--key",
                str(faucet_key),
                "--endpoint",
                "tcp://alice.example:8646",
                "--bond",
                "10",
                "--variant",
                token.name,
            ],
            env=env,
        )
    finally:
        service.close()

    assert result.exit_code == 0, result.output
    assert recorded_node[-1].payload["variant"] == token.name
    assert "registered" in result.stdout


def test_dex_and_bridge_series_are_available_from_the_cli() -> None:
    dex = runner.invoke(app, ["dex", "--help"])
    assert dex.exit_code == 0, dex.output
    for command in (
        "create-pool",
        "add-liquidity",
        "remove-liquidity",
        "swap",
        "quote",
        "tokens",
        "register-token",
    ):
        assert command in dex.stdout

    bridge = runner.invoke(app, ["bridge", "--help"])
    assert bridge.exit_code == 0, bridge.output
    for command in (
        "sell",
        "take",
        "cancel",
        "lock",
        "claim",
        "refund",
        "eth-lock",
        "eth-claim",
        "eth-refund",
    ):
        assert command in bridge.stdout


def test_dex_tokens_names_the_ticket_and_the_display_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sccp.cli as cli

    token_id = "a" * 64
    document = {
        "network": "devnet",
        "tokens": [
            {
                "name": "token-0042",
                "ticket": "0042",
                "display_name": "Gold Coin",
                "symbol": "GOLD",
                "ruleset": "standard",
                "asset": token_id,
                "max_supply": 21_000_000,
                "minted": 10,
                "initial_supply": 10,
                "subsidy": 5,
                "decimals": 8,
            }
        ],
    }
    monkeypatch.setattr(cli, "_node_document", lambda *_args: document)
    result = runner.invoke(app, ["dex", "tokens", "--node", "http://node.test:8645"])
    assert result.exit_code == 0, result.output
    assert (
        f"Gold Coin [token-0042] (GOLD) ticket 0042 standard asset {token_id} cap 21000000 coins"
    ) in result.stdout


def test_sccp_network_env_selects_the_network_when_no_flag_is_given(
    tmp_path: Path, env: dict[str, str]
) -> None:
    created = _new(tmp_path, env, "--network", "devnet")
    assert created.exit_code == 0, created.output
    key = tmp_path / "wallet.key"

    ok = runner.invoke(
        app, ["wallet", "address", "--key", str(key)], env={**env, "SCCP_NETWORK": "devnet"}
    )
    assert ok.exit_code == 0, ok.output

    wrong = runner.invoke(
        app, ["wallet", "address", "--key", str(key)], env={**env, "SCCP_NETWORK": "testnet"}
    )
    assert wrong.exit_code == 1
    assert "belongs to network 'devnet'" in wrong.stderr


def test_dex_create_pool_builds_a_signed_transaction_from_the_node_account(
    tmp_path: Path,
    env: dict[str, str],
    recorded_node: list[Any],
    node_accounts: dict[str, dict[str, object]],
) -> None:
    from sccp.config import CHESS960_ASSET_ID

    key = tmp_path / "lp.key"
    created = runner.invoke(
        app, ["wallet", "new", "--out", str(key), "--network", "devnet", *FAST], env=env
    )
    assert created.exit_code == 0, created.output
    address = created.stdout.strip()
    node_accounts[address] = {
        **account_document(address, spendable=200 * UNITS_PER_COIN, nonce=7),
        "assets": {CHESS960_ASSET_ID: 50 * UNITS_PER_COIN},
    }

    result = runner.invoke(
        app,
        [
            "--json",
            "--data-dir",
            str(tmp_path / "no-chain"),
            "dex",
            "create-pool",
            "--network",
            "devnet",
            "--key",
            str(key),
            "--amount-a",
            "50",
            "--asset-b",
            CHESS960_ASSET_ID,
            "--amount-b",
            "50",
            "--node",
            "http://node.test:8645",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["type"] == "create_pool"
    assert len(payload["pool_id"]) == 64
    assert len(recorded_node) == 1
    tx = recorded_node[0]
    assert tx.nonce == 7
    assert "asset_a" not in tx.payload
    assert tx.payload["asset_b"] == CHESS960_ASSET_ID
    assert tx.payload["amount_a"] == 50 * UNITS_PER_COIN
    assert tx.payload["amount_b"] == 50 * UNITS_PER_COIN


def test_dex_create_pool_accepts_a_registered_tokens_asset_id(
    tmp_path: Path,
    env: dict[str, str],
    recorded_node: list[Any],
    node_accounts: dict[str, dict[str, object]],
) -> None:
    """A token created after genesis is named by the id registration derived.

    It cannot be in ``NetworkParams``, so the CLI must pass the 64-character id
    through to the pool instead of rejecting it as an unknown variant.
    """
    from sccp.config import derive_variant_asset_id

    key = tmp_path / "lp.key"
    created = runner.invoke(
        app, ["wallet", "new", "--out", str(key), "--network", "devnet", *FAST], env=env
    )
    assert created.exit_code == 0, created.output
    address = created.stdout.strip()
    asset = derive_variant_asset_id("dragonchess", "DRG", 8, "standard")
    node_accounts[address] = {
        **account_document(address, spendable=200 * UNITS_PER_COIN, nonce=7),
        "assets": {asset: 50 * UNITS_PER_COIN},
    }

    result = runner.invoke(
        app,
        [
            "--json",
            "--data-dir",
            str(tmp_path / "no-chain"),
            "dex",
            "create-pool",
            "--network",
            "devnet",
            "--key",
            str(key),
            "--amount-a",
            "50",
            "--asset-b",
            asset,
            "--amount-b",
            "50",
            "--node",
            "http://node.test:8645",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["type"] == "create_pool"
    assert len(payload["pool_id"]) == 64
    assert len(recorded_node) == 1
    tx = recorded_node[0]
    assert tx.payload["asset_b"] == asset
    assert tx.payload["amount_b"] == 50 * UNITS_PER_COIN


def test_dex_register_token_builds_and_broadcasts_a_signed_registration(
    tmp_path: Path,
    env: dict[str, str],
    recorded_node: list[Any],
    node_accounts: dict[str, dict[str, object]],
) -> None:
    from sccp.config import derive_token_asset_id

    key = tmp_path / "issuer.key"
    created = runner.invoke(
        app, ["wallet", "new", "--out", str(key), "--network", "devnet", *FAST], env=env
    )
    assert created.exit_code == 0, created.output
    address = created.stdout.strip()
    node_accounts[address] = account_document(address, spendable=200 * UNITS_PER_COIN, nonce=7)

    result = runner.invoke(
        app,
        [
            "--json",
            "--data-dir",
            str(tmp_path / "no-chain"),
            "dex",
            "register-token",
            "--network",
            "devnet",
            "--key",
            str(key),
            "--ticket",
            "0042",
            "--name",
            "Gold Coin",
            "--ticker",
            "GOLD",
            "--ruleset",
            "standard",
            "--start-fen",
            "rnbqk1nr/pppp1ppp/8/2b1p3/2B1P3/8/PPPP1PPP/RNBQK1NR w KQkq - 2 3",
            "--subsidy",
            "50",
            "--initial-supply",
            "100",
            "--max-supply",
            "21000000",
            "--halving-interval",
            "210000",
            "--node",
            "http://node.test:8645",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    expected = derive_token_asset_id("0042", 8, "standard")
    assert payload["ticket"] == "0042"
    assert payload["variant"] == "token-0042"
    assert payload["name"] == "Gold Coin"
    assert payload["symbol"] == "GOLD"
    assert payload["asset"] == expected
    assert payload["type"] == "register_token"
    assert len(recorded_node) == 1
    tx = recorded_node[0]
    assert tx.nonce == 7
    assert tx.payload["ticket"] == "0042"
    assert tx.payload["display_name"] == "Gold Coin"
    assert tx.payload["symbol"] == "GOLD"
    assert "variant" not in tx.payload
    assert tx.payload["subsidy"] == 50 * UNITS_PER_COIN
    assert tx.payload["initial_supply"] == 100 * UNITS_PER_COIN
    assert tx.payload["max_supply"] == 21_000_000
    assert tx.payload["halving_interval"] == 210_000
    assert tx.payload["time_control_initial_ms"] == 600_000
    assert tx.payload["time_control_increment_ms"] == 0
    assert tx.payload["time_control_delay_ms"] == 0
    canonical_start = "rnbqk1nr/pppp1ppp/8/2b1p3/2B1P3/8/PPPP1PPP/RNBQK1NR w KQkq - 0 1"
    assert tx.payload["start_fen"] == canonical_start
    assert tx.payload["opening_book"] == "none"
    assert payload["start_fen"] == canonical_start
    assert payload["time_control"] == {"initial_ms": 600_000, "increment_ms": 0}


def test_dex_register_token_generates_a_16_hex_ticket_when_omitted(
    tmp_path: Path,
    env: dict[str, str],
    recorded_node: list[Any],
    node_accounts: dict[str, dict[str, object]],
) -> None:
    from sccp.config import derive_token_asset_id

    key = tmp_path / "generated-ticket.key"
    created = runner.invoke(
        app, ["wallet", "new", "--out", str(key), "--network", "devnet", *FAST], env=env
    )
    assert created.exit_code == 0, created.output
    address = created.stdout.strip()
    node_accounts[address] = account_document(address, spendable=200 * UNITS_PER_COIN, nonce=7)

    result = runner.invoke(
        app,
        [
            "--json",
            "--data-dir",
            str(tmp_path / "no-chain"),
            "dex",
            "register-token",
            "--network",
            "devnet",
            "--key",
            str(key),
            "--name",
            "Generated Ticket Coin",
            "--ticker",
            "GEN",
            "--ruleset",
            "standard",
            "--node",
            "http://node.test:8645",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    ticket = payload["ticket"]
    assert isinstance(ticket, str)
    assert len(ticket) == 16
    assert set(ticket) <= set("0123456789abcdef")
    assert payload["variant"] == f"token-{ticket}"
    assert payload["asset"] == derive_token_asset_id(ticket, 8, "standard")
    assert recorded_node[0].payload["ticket"] == ticket


def test_dex_register_token_accepts_a_pgn_time_control(
    tmp_path: Path,
    env: dict[str, str],
    recorded_node: list[Any],
    node_accounts: dict[str, dict[str, object]],
) -> None:
    key = tmp_path / "issuer-delay.key"
    created = runner.invoke(
        app, ["wallet", "new", "--out", str(key), "--network", "devnet", *FAST], env=env
    )
    assert created.exit_code == 0, created.output
    address = created.stdout.strip()
    node_accounts[address] = account_document(address, spendable=200 * UNITS_PER_COIN, nonce=7)

    result = runner.invoke(
        app,
        [
            "--json",
            "--data-dir",
            str(tmp_path / "no-chain"),
            "dex",
            "register-token",
            "--network",
            "devnet",
            "--key",
            str(key),
            "--ticket",
            "0043",
            "--name",
            "Silver Coin",
            "--ticker",
            "SLV",
            "--ruleset",
            "standard",
            "--time-control",
            "300+5d",
            "--node",
            "http://node.test:8645",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["time_control"] == {
        "initial_ms": 300_000,
        "increment_ms": 0,
        "delay_ms": 5_000,
    }
    assert len(recorded_node) == 1
    assert recorded_node[0].payload["time_control_initial_ms"] == 300_000
    assert recorded_node[0].payload["time_control_increment_ms"] == 0
    assert recorded_node[0].payload["time_control_delay_ms"] == 5_000


def test_bridge_secret_prints_a_matching_pair() -> None:
    result = runner.invoke(app, ["--json", "bridge", "secret"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert len(payload["preimage"]) == 64
    assert len(payload["hashlock"]) == 64
    assert payload["hashlock"] != payload["preimage"]


def _eth_key_file(tmp_path: Path, text: str = "11" * 32) -> Path:
    """Write a mode-600 key file, as the CLI insists on."""
    path = tmp_path / "eth.key"
    path.write_text(text + "\n", encoding="utf-8")
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    return path


def test_bridge_cancel_posts_the_maker_s_own_signature(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel is authorised by the maker's key, not by an operator credential."""
    import sccp.cli as cli
    from sccp.bridge import Cancel, cancel_id, verify_cancel
    from sccp.config import get_network

    created = _new(tmp_path, env, "--network", "devnet")
    assert created.exit_code == 0, created.output
    key = tmp_path / "wallet.key"
    maker = read_header(key).address
    order = "ab" * 32
    posted: list[tuple[str, dict[str, Any]]] = []

    def fake_node(node: str | None, path: str, document: Any = None) -> dict[str, Any]:
        if document is None:
            return {"network": "devnet", "order": {"order_id": order, "maker_sccp": maker}}
        posted.append((path, document))
        return {"network": "devnet", "order_id": order, "removed": True}

    monkeypatch.setattr(cli, "_node_document", fake_node)
    result = runner.invoke(
        app,
        ["bridge", "cancel", "--key", str(key), "--order-id", order, "--network", "devnet"],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert [path for path, _ in posted] == [f"/v1/orders/{order}/cancels"]
    cancel = Cancel.model_validate(posted[0][1])
    assert cancel.maker_sccp == maker
    assert verify_cancel(cancel, get_network("devnet")) == cancel_id(cancel)
    assert f"withdrew order {order}" in result.stdout


def test_bridge_cancel_refuses_an_order_someone_else_made(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import sccp.cli as cli

    created = _new(tmp_path, env, "--network", "devnet")
    assert created.exit_code == 0, created.output
    key = tmp_path / "wallet.key"
    order = "cd" * 32
    posted: list[dict[str, Any]] = []

    def fake_node(node: str | None, path: str, document: Any = None) -> dict[str, Any]:
        if document is None:
            return {"network": "devnet", "order": {"order_id": order, "maker_sccp": "sccpt1other"}}
        posted.append(document)
        return {"removed": True}

    monkeypatch.setattr(cli, "_node_document", fake_node)
    result = runner.invoke(
        app,
        ["bridge", "cancel", "--key", str(key), "--order-id", order, "--network", "devnet"],
        env=env,
    )
    assert result.exit_code == 1
    assert "is not the maker of order" in result.stderr
    assert posted == []


def test_bridge_take_refuses_an_eth_lock_past_the_cap(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock the node would refuse is refused before anything is signed or sent."""
    import sccp.cli as cli
    from sccp.bridge.orders import MAX_ETH_TIMELOCK

    created = _new(tmp_path, env, "--network", "devnet")
    assert created.exit_code == 0, created.output
    key = tmp_path / "wallet.key"
    asked: list[str] = []

    def fake_node(node: str | None, path: str, document: Any = None) -> dict[str, Any]:
        asked.append(path)
        return {}

    monkeypatch.setattr(cli, "_node_document", fake_node)
    result = runner.invoke(
        app,
        [
            "bridge",
            "take",
            "--key",
            str(key),
            "--order-id",
            "ab" * 32,
            "--eth-address",
            f"0x{'12' * 20}",
            "--hashlock",
            "11" * 32,
            "--eth-timelock",
            str(int(time.time()) + MAX_ETH_TIMELOCK + 60),
            "--eth-tx-hash",
            f"0x{'34' * 32}",
            "--network",
            "devnet",
        ],
        env=env,
    )
    assert result.exit_code == 1
    assert "more than" in result.stderr
    assert str(MAX_ETH_TIMELOCK) in result.stderr
    assert asked == []


def test_bridge_take_posts_one_inside_the_cap(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cap check rejects only what the node would: a lock inside it goes out."""
    import sccp.cli as cli

    created = _new(tmp_path, env, "--network", "devnet")
    assert created.exit_code == 0, created.output
    key = tmp_path / "wallet.key"
    order = "ab" * 32
    posted: list[str] = []

    def fake_node(node: str | None, path: str, document: Any = None) -> dict[str, Any]:
        if document is not None:
            posted.append(path)
            return {"network": "devnet", "take_id": "cd" * 32, "accepted": True}
        if path.endswith("/status"):
            return {"network": "devnet", "height": 50}
        return {
            "network": "devnet",
            "order": {"order_id": order, "maker_sccp": "sccpt1other", "min_sccp_timelock": 0},
        }

    monkeypatch.setattr(cli, "_node_document", fake_node)
    result = runner.invoke(
        app,
        [
            "bridge",
            "take",
            "--key",
            str(key),
            "--order-id",
            order,
            "--eth-address",
            f"0x{'12' * 20}",
            "--hashlock",
            "11" * 32,
            "--eth-timelock",
            str(int(time.time()) + 3_600),
            "--eth-tx-hash",
            f"0x{'34' * 32}",
            "--network",
            "devnet",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert posted == [f"/v1/orders/{order}/takes"]


def test_node_policy_prints_what_this_node_holds(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The policy is the node's, not consensus: read it instead of guessing."""
    import sccp.cli as cli

    document = {
        "network": "devnet",
        "min_fee": 1,
        "fee_per_byte": 0,
        "max_mempool_bytes": 16 * 1024 * 1024,
        "max_proof_bytes": 4 * 1024 * 1024,
        "max_pending_per_sender": 128,
        "max_request_bytes": 2 * 1024 * 1024,
        "write_rate_per_second": 20.0,
        "write_burst": 100,
    }
    asked: list[str] = []

    def fake_node(node: str | None, path: str, payload: Any = None) -> dict[str, Any]:
        asked.append(path)
        return document

    monkeypatch.setattr(cli, "_node_document", fake_node)
    result = runner.invoke(app, ["node", "policy", "--node", "http://node.test:8645"], env=env)
    assert result.exit_code == 0, result.output
    assert asked == ["/v1/policy"]
    assert "proof bytes:         4194304" in result.stdout
    assert "pending per sender:  128" in result.stdout
    assert "writes per second:   20" in result.stdout

    machine = runner.invoke(app, ["--json", "node", "policy"], env=env)
    assert machine.exit_code == 0, machine.output
    assert json.loads(machine.stdout) == document


def test_node_run_refuses_a_negative_proof_pool_cap(tmp_path: Path, env: dict[str, str]) -> None:
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(tmp_path / "chain"),
            "node",
            "run",
            "--network",
            "devnet",
            "--max-proof-bytes=-1",
        ],
        env=env,
    )
    assert result.exit_code == 2
    assert "--max-proof-bytes cannot be negative" in result.stderr


def test_bridge_eth_lock_signs_locally_when_given_a_key_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The RPC only has to broadcast; it never holds the paying key."""
    import sccp.cli as cli
    from sccp.bridge.evm import eth_address

    key_file = _eth_key_file(tmp_path)
    captured: dict[str, Any] = {}

    def fake_endpoint(*_args: Any, **_kwargs: Any) -> tuple[Any, str, str, int]:
        return None, "http://rpc.test:8545", "0x" + "22" * 20, 3

    def fake_lock(*_args: Any, **kwargs: Any) -> tuple[str, str]:
        captured.update(kwargs)
        return "0x" + "33" * 32, "0x" + "44" * 32

    monkeypatch.setattr(cli, "_eth_endpoint", fake_endpoint)
    monkeypatch.setattr(cli, "lock_eth", fake_lock)
    result = runner.invoke(
        app,
        [
            "bridge",
            "eth-lock",
            "--hashlock",
            "ab" * 32,
            "--timelock",
            "1800000000",
            "--beneficiary",
            "0x" + "55" * 20,
            "--value-wei",
            "1000",
            "--eth-key-file",
            str(key_file),
        ],
    )
    assert result.exit_code == 0, result.output
    expected = int("11" * 32, 16)
    assert captured["private_key"] == expected
    assert captured["sender"] == eth_address(expected)
    assert captured["value"] == 1000
    assert captured["confirmations"] == 3
    assert isinstance(captured["now"], int)
    assert f"lock: 0x{'44' * 32}" in result.stdout


def test_bridge_eth_lock_refuses_a_key_that_is_not_the_from_address(tmp_path: Path) -> None:
    """A key file and ``--from`` that disagree would pay from the wrong account."""
    key_file = _eth_key_file(tmp_path)
    result = runner.invoke(
        app,
        [
            "bridge",
            "eth-lock",
            "--hashlock",
            "ab" * 32,
            "--timelock",
            "1800000000",
            "--beneficiary",
            "0x" + "55" * 20,
            "--value-wei",
            "1000",
            "--eth-key-file",
            str(key_file),
            "--from",
            "0x" + "99" * 20,
        ],
    )
    assert result.exit_code == 2
    assert "controls 0x" in result.stderr
    assert "not --from 0x" + "99" * 20 in result.stderr


def test_bridge_eth_lock_needs_a_key_file_or_an_unlocked_account() -> None:
    result = runner.invoke(
        app,
        [
            "bridge",
            "eth-lock",
            "--hashlock",
            "ab" * 32,
            "--timelock",
            "1800000000",
            "--beneficiary",
            "0x" + "55" * 20,
            "--value-wei",
            "1000",
        ],
    )
    assert result.exit_code == 2
    assert "--eth-key-file" in result.stderr


def test_bridge_eth_claim_and_refund_pass_the_local_key_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sccp.cli as cli
    from sccp.bridge.evm import eth_address

    key_file = _eth_key_file(tmp_path)
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_endpoint(*_args: Any, **_kwargs: Any) -> tuple[Any, str, str, int]:
        return None, "http://rpc.test:8545", "0x" + "22" * 20, 2

    def fake_claim(*_args: Any, **kwargs: Any) -> str:
        calls.append(("claim", kwargs))
        return "0x" + "66" * 32

    def fake_refund(*_args: Any, **kwargs: Any) -> str:
        calls.append(("refund", kwargs))
        return "0x" + "77" * 32

    monkeypatch.setattr(cli, "_eth_endpoint", fake_endpoint)
    monkeypatch.setattr(cli, "claim_eth", fake_claim)
    monkeypatch.setattr(cli, "refund_eth", fake_refund)

    claim = runner.invoke(
        app,
        [
            "bridge",
            "eth-claim",
            "--lock-id",
            "0x" + "88" * 32,
            "--preimage",
            "cd" * 32,
            "--eth-key-file",
            str(key_file),
        ],
    )
    assert claim.exit_code == 0, claim.output
    refund = runner.invoke(
        app,
        ["bridge", "eth-refund", "--lock-id", "0x" + "88" * 32, "--eth-key-file", str(key_file)],
    )
    assert refund.exit_code == 0, refund.output

    expected = int("11" * 32, 16)
    assert [name for name, _ in calls] == ["claim", "refund"]
    for _, kwargs in calls:
        assert kwargs["private_key"] == expected
        assert kwargs["sender"] == eth_address(expected)
        assert kwargs["confirmations"] == 2


def _pending_entry(txid: str, network: str, nonce: int = 0) -> PendingEntry:
    """One journal row with just enough detail to survive a load/store cycle."""
    return PendingEntry(
        txid=txid,
        network=network,
        sender="sccpt1sender",
        type="transfer",
        nonce=nonce,
        fee=1000,
        submitted_at=1_700_000_000.0,
        label="transfer",
        recipient="sccpt1recipient",
        amount=1_000_000,
    )


def test_pending_forget_requires_a_txid_or_all(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        ["--network", "devnet", "--data-dir", str(tmp_path), "wallet", "pending", "forget"],
    )
    assert result.exit_code == 2
    assert "give a txid or --all" in result.stderr
    assert not pending_path(tmp_path).exists()


def test_pending_forget_refuses_a_txid_and_all_together(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "--network",
            "devnet",
            "--data-dir",
            str(tmp_path),
            "wallet",
            "pending",
            "forget",
            "aa" * 32,
            "--all",
        ],
    )
    assert result.exit_code == 2
    assert "not both" in result.stderr
    assert not pending_path(tmp_path).exists()


def test_pending_forget_drops_one_txid_on_one_network(tmp_path: Path) -> None:
    path = pending_path(tmp_path)
    save_pending(
        path,
        [
            _pending_entry("aa" * 32, "devnet", nonce=0),
            _pending_entry("bb" * 32, "devnet", nonce=1),
            _pending_entry("cc" * 32, "testnet", nonce=0),
        ],
    )
    result = runner.invoke(
        app,
        [
            "--network",
            "devnet",
            "--data-dir",
            str(tmp_path),
            "wallet",
            "pending",
            "forget",
            "aa" * 32,
        ],
    )
    assert result.exit_code == 0, result.output
    assert "forgot:       1 pending transaction(s) on devnet" in result.stdout
    assert [(entry.txid[:2], entry.network) for entry in load_pending(path)] == [
        ("bb", "devnet"),
        ("cc", "testnet"),
    ]


def test_pending_forget_all_is_scoped_to_the_selected_network(tmp_path: Path) -> None:
    path = pending_path(tmp_path)
    save_pending(
        path,
        [
            _pending_entry("aa" * 32, "devnet", nonce=0),
            _pending_entry("bb" * 32, "devnet", nonce=1),
            _pending_entry("cc" * 32, "testnet", nonce=0),
        ],
    )
    result = runner.invoke(
        app,
        [
            "--network",
            "devnet",
            "--data-dir",
            str(tmp_path),
            "wallet",
            "pending",
            "forget",
            "--all",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "forgot:       2 pending transaction(s) on devnet" in result.stdout
    remaining = load_pending(path)
    assert [(entry.txid[:2], entry.network) for entry in remaining] == [("cc", "testnet")]


def test_pending_forget_does_not_rewrite_when_nothing_matches(tmp_path: Path) -> None:
    path = pending_path(tmp_path)
    save_pending(path, [_pending_entry("aa" * 32, "devnet")])
    stamp = 1_700_000_000_000_000_000
    os.utime(path, ns=(stamp, stamp))
    result = runner.invoke(
        app,
        [
            "--network",
            "devnet",
            "--data-dir",
            str(tmp_path),
            "wallet",
            "pending",
            "forget",
            "dd" * 32,
        ],
    )
    assert result.exit_code == 1
    assert f"no pending entry for {'dd' * 32!r} on devnet" in result.stderr
    assert path.stat().st_mtime_ns == stamp
    assert [entry.txid for entry in load_pending(path)] == ["aa" * 32]


def test_pending_forget_all_names_the_network_when_it_is_empty(tmp_path: Path) -> None:
    path = pending_path(tmp_path)
    save_pending(path, [_pending_entry("cc" * 32, "testnet")])
    result = runner.invoke(
        app,
        [
            "--network",
            "devnet",
            "--data-dir",
            str(tmp_path),
            "wallet",
            "pending",
            "forget",
            "--all",
        ],
    )
    assert result.exit_code == 1
    assert "no pending entry for any pending transaction on devnet" in result.stderr
    assert [entry.txid for entry in load_pending(path)] == ["cc" * 32]


def _token_document() -> dict[str, object]:
    """A C960 token record with every field the CLI summary reads."""
    return {
        "network": "devnet",
        "token_id": "ab" * 32,
        "asset": "cd" * 32,
        "symbol": "C960",
        "display_name": "Chess960",
        "ticket": "0960",
        "name": "chess960",
        "rules": "chess960",
        "ruleset": "chess",
        "start_fen": None,
        "owner": "sccpt1owner",
        "registered_at_height": 0,
        "decimals": 2,
        "subsidy": 100,
        "initial_supply": 0,
        "minted": 123456,
        "max_supply": 21_000_000,
        "halving_interval": 210_000,
        "min_plies": 20,
        "max_games_per_block": 1,
        "opening_book": "none",
        "time_control_initial_ms": 300_000,
        "time_control_increment_ms": 2_000,
        "time_control_delay_ms": 0,
        "time_control_first_moves": 40,
        "time_control_periods": [
            {"moves": 20, "initial_ms": 1_800_000, "increment_ms": 30_000, "delay_ms": 0}
        ],
        "openings": ["1. e4 e5"],
        "approved": True,
    }


def _token_overview_document() -> dict[str, object]:
    """A token overview covering holders, every payload kind and miners."""
    token = _token_document()
    return {
        "token": token,
        "holder_count": 2,
        "holders": [
            {
                "address": "sccpt1holder",
                "total": 500,
                "balance": 300,
                "immature": 200,
            }
        ],
        "transaction_total": 9,
        "transactions": [
            {
                "height": 12,
                "type": "transfer",
                "txid": "tx-transfer",
                "fee": 1000,
                "sender": "sccpt1sender",
                "payload": {"amount": 1250, "to": "sccpt1" + "a" * 40},
            },
            {
                "height": 13,
                "type": "htlc_lock",
                "txid": "tx-lock",
                "fee": 2000,
                "sender": "sccpt1sender",
                "payload": {"amount": 500, "timelock_height": 1234},
            },
            {
                "height": 14,
                "type": "htlc_claim",
                "txid": "tx-claim",
                "sender": "sccpt1sender",
                "payload": {"htlc_id": "12" * 32},
            },
            {
                "height": 15,
                "type": "htlc_refund",
                "txid": "tx-refund",
                "sender": "sccpt1sender",
                "payload": {"htlc_id": "34" * 32},
            },
            {
                "height": 16,
                "type": "remove_liquidity",
                "txid": "tx-remove",
                "sender": "sccpt1sender",
                "payload": {"shares": 1500, "pool_id": "ab" * 32},
            },
            {
                "height": 17,
                "type": "swap",
                "txid": "tx-sell",
                "sender": "sccpt1sender",
                "payload": {
                    "asset_in": token["asset"],
                    "amount_in": 700,
                    "pool_id": "ab" * 32,
                },
            },
            {
                "height": 18,
                "type": "create_pool",
                "txid": "tx-pool",
                "sender": "sccpt1sender",
                "payload": {"asset_a": "aa" * 32, "asset_b": "bb" * 32},
            },
            {
                "height": 19,
                "type": "register_token",
                "txid": "tx-register",
                "sender": "sccpt1sender",
                "payload": {},
            },
            {
                "height": 20,
                "type": "update_registration",
                "txid": "tx-update",
                "sender": "sccpt1sender",
                "payload": {},
            },
        ],
        "miners": [
            {"address": "sccpt1miner", "proofs": 3, "wins": 2},
        ],
    }


def test_token_overview_prints_the_record_amounts_clock_and_activities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sccp.cli as cli

    paths: list[str] = []

    def fake_document(_node: str | None, path: str) -> dict[str, object]:
        paths.append(path)
        return _token_overview_document()

    monkeypatch.setattr(cli, "_node_document", fake_document)
    result = runner.invoke(
        app,
        [
            "--network",
            "devnet",
            "--data-dir",
            str(tmp_path),
            "node",
            "token",
            "overview",
            "0960",
            "--transactions",
            "9",
            "--web",
            "https://explore.test/app/",
        ],
    )
    assert result.exit_code == 0, result.output
    assert paths == ["/v1/tokens/0960/overview?transaction_limit=9"]

    assert "C960 · Chess960" in result.stdout
    assert "ticket:       0960" in result.stdout
    assert "ruleset:      chess" in result.stdout
    assert "start FEN:    ruleset default" in result.stdout
    assert "registered:   genesis" in result.stdout
    assert "decimals:     2" in result.stdout
    assert "subsidy:      1.00" in result.stdout
    assert "initial:      0.00" in result.stdout
    assert "minted:       1234.56" in result.stdout
    assert "max supply:   21000000.00" in result.stdout
    assert "clock:        40/300+2:20/1800+30" in result.stdout
    assert "openings:     1 certified lines" in result.stdout
    assert "review:       approved" in result.stdout
    assert "ZQWX settles it as an ordinary chain-registered token" in result.stdout
    assert "source: ZQWX project documentation" in result.stdout

    assert "holders:      2 in total" in result.stdout
    assert "sccpt1holder  total 5.00  spendable 3.00  immature 2.00" in result.stdout
    assert "transactions: 9 in total" in result.stdout
    assert "12.50 C960 -> sccpt1aaaaaaaaaa…" in result.stdout
    assert "5.00 C960 until height 1,234" in result.stdout
    assert "claimed lock 12121212…" in result.stdout
    assert "refunded lock 34343434…" in result.stdout
    assert "redeemed 1,500 pool shares from abababab…" in result.stdout
    assert "sold 7.00 C960 through pool abababab…" in result.stdout
    assert "created a pool with aaaaaa… / bbbbbb…" in result.stdout
    assert "registered the token" in result.stdout
    assert "update registration" in result.stdout
    assert "fee 0.00001000" in result.stdout
    assert "fee ?" in result.stdout
    assert "miners:       1 listed" in result.stdout
    assert "sccpt1miner  proofs 3  wins 2" in result.stdout
    assert "web: https://explore.test/app/#/tokens/0960" in result.stdout


def test_token_note_approve_show_forget_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sccp.cli as cli

    monkeypatch.setattr(cli, "_node_document", lambda *_args: _token_document())
    prefix = ["--network", "devnet", "--data-dir", str(tmp_path), "node", "token", "note"]

    approved = runner.invoke(
        app,
        [
            *prefix,
            "approve",
            "0960",
            "--description",
            "Reviewed by the local desk.",
            "--source",
            "desk review",
        ],
    )
    assert approved.exit_code == 0, approved.output
    assert "approved:     0960 (chess960)" in approved.stdout
    assert "network:      devnet" in approved.stdout

    path = token_notes_path(tmp_path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    notes = load_token_notes(path)
    assert len(notes) == 1
    assert notes[0].token_id == "ab" * 32
    assert notes[0].description == "Reviewed by the local desk."
    assert notes[0].source == "desk review"

    shown = runner.invoke(app, [*prefix, "show", "chess960"])
    assert shown.exit_code == 0, shown.output
    assert "token id:     " + "ab" * 32 in shown.stdout
    assert "name:         chess960" in shown.stdout
    assert "source:       desk review" in shown.stdout
    assert "  Reviewed by the local desk." in shown.stdout

    forgotten = runner.invoke(app, [*prefix, "forget", "0960"])
    assert forgotten.exit_code == 0, forgotten.output
    assert "forgot:       0960 on devnet" in forgotten.stdout
    assert load_token_notes(path) == []

    missing = runner.invoke(app, [*prefix, "show", "0960"])
    assert missing.exit_code == 1
    assert "no local note for '0960' on devnet" in missing.stderr
    assert "sccp node token note approve" in missing.stderr


def test_token_note_approve_falls_back_to_the_builtin_description(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sccp.cli as cli

    monkeypatch.setattr(cli, "_node_document", lambda *_args: _token_document())
    result = runner.invoke(
        app,
        [
            "--network",
            "devnet",
            "--data-dir",
            str(tmp_path),
            "node",
            "token",
            "note",
            "approve",
            "chess960",
        ],
    )
    assert result.exit_code == 0, result.output
    note = load_token_notes(token_notes_path(tmp_path))[0]
    assert note.description == C960_DESCRIPTION
    assert note.source == "ZQWX project documentation"


def test_token_overview_prefers_a_local_note_but_never_hides_node_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sccp.cli as cli

    document = _token_overview_document()
    monkeypatch.setattr(cli, "_node_document", lambda *_args: document)
    remember_token_note(
        token_notes_path(tmp_path),
        network="devnet",
        token=_token_document(),
        description="A description this operator wrote.",
        source="operator",
    )
    command = [
        "--network",
        "devnet",
        "--data-dir",
        str(tmp_path),
        "node",
        "token",
        "overview",
        "0960",
    ]
    approved = runner.invoke(app, command)
    assert approved.exit_code == 0, approved.output
    assert "review:       approved, locally approved" in approved.stdout
    assert "A description this operator wrote." in approved.stdout
    assert "source: operator (local note)" in approved.stdout
    assert "ZQWX settles it" not in approved.stdout

    token = document["token"]
    assert isinstance(token, dict)
    token["approved"] = False
    rejected = runner.invoke(app, command)
    assert rejected.exit_code == 0, rejected.output
    assert "review:       NOT approved by the node, locally approved" in rejected.stdout
    assert UNAPPROVED_DESCRIPTION in rejected.stdout
    assert "A description this operator wrote." not in rejected.stdout


def _account_document(address: str) -> dict[str, object]:
    """One account document with every optional section the CLI prints."""
    return {
        "network": "devnet",
        "address": address,
        "balance": 2_500_000_000,
        "immature": 0,
        "bonded": 100_000_000,
        "total": 2_600_000_000,
        "nonce": 3,
        "registered_until_epoch": 7,
        "variant": "chess960",
        "endpoint": "https://node.test/engine",
        "engine": "stockfish",
        "public_key": "ab" * 32,
        "banned_until": 12,
        "assets": {"cd" * 32: 123_456_789},
        "immature_assets": {"ef" * 32: 50_000_000},
        "htlcs": [
            {
                "htlc_id": "12" * 32,
                "status": "locked",
                "amount": 50_000_000,
                "asset": "cd" * 32,
                "beneficiary": "sccpt1beneficiary",
                "timelock_height": 100,
            }
        ],
    }


def test_node_account_prints_balances_assets_htlcs_and_a_browser_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sccp.cli as cli

    address = "sccpt1" + "1" * 50
    paths: list[str] = []

    def fake_document(_node: str | None, path: str) -> dict[str, object]:
        paths.append(path)
        return _account_document(address)

    monkeypatch.setattr(cli, "_node_document", fake_document)
    result = runner.invoke(
        app,
        [
            "--network",
            "devnet",
            "--data-dir",
            str(tmp_path),
            "node",
            "account",
            address,
            "--web",
            "https://explore.test/",
        ],
    )
    assert result.exit_code == 0, result.output
    assert paths == [f"/v1/accounts/{address}"]
    assert "network:      devnet" in result.stdout
    assert f"address:      {address}" in result.stdout
    assert "spendable:    25.00000000" in result.stdout
    assert "immature:     0.00000000" in result.stdout
    assert "bonded:       1.00000000" in result.stdout
    assert "total:        26.00000000" in result.stdout
    assert "nonce:        3" in result.stdout
    assert "registered:   until epoch 7" in result.stdout
    assert "variant:      chess960" in result.stdout
    assert "endpoint:     https://node.test/engine" in result.stdout
    assert "engine:       stockfish" in result.stdout
    assert "public_key:   " + "ab" * 32 in result.stdout
    assert "banned until: 12" in result.stdout
    assert "  " + ("cd" * 8) + "…  1.23456789" in result.stdout
    assert "  " + ("ef" * 8) + "…  0.50000000" in result.stdout
    assert "htlcs:        1" in result.stdout
    assert "1212121212121212" in result.stdout
    assert "0.50000000 " + ("cd" * 8) + "…" in result.stdout
    assert "beneficiary sccpt1beneficiary" in result.stdout
    assert "until height 100" in result.stdout
    assert f"web: https://explore.test/#/accounts/{address}" in result.stdout


def test_node_account_open_uses_the_node_origin_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sccp.cli as cli

    address = "sccpt1" + "2" * 50

    def fake_document(_node: str | None, _path: str) -> dict[str, object]:
        return _account_document(address)

    opened: list[str] = []

    def fake_open(url: str) -> bool:
        opened.append(url)
        return True

    monkeypatch.setattr(cli, "_node_document", fake_document)
    monkeypatch.setattr(webbrowser, "open", fake_open)

    result = runner.invoke(
        app,
        ["--network", "devnet", "node", "account", address, "--node", "http://node.test", "--open"],
    )
    assert result.exit_code == 0, result.output
    assert opened == [f"http://node.test/#/accounts/{address}"]
    assert f"opened http://node.test/#/accounts/{address}" in result.stdout


def test_node_ratings_prints_the_distribution_and_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sccp.cli as cli

    paths: list[str] = []
    document = {
        "network": "devnet",
        "height": 123,
        "distribution": {
            "rated": 2,
            "mean": 1500.0,
            "median": 1495.5,
            "buckets": [{"label": "1500-1599", "count": 2}],
        },
        "miners": [
            {
                "rank": 1,
                "address": "sccpt1first",
                "rating": 1602.4,
                "deviation": 42.2,
                "provisional": False,
            },
            {
                "rank": 2,
                "address": "sccpt1second",
                "rating": 1398.0,
                "deviation": 88.0,
                "provisional": True,
            },
        ],
    }

    def fake_document(_node: str | None, path: str) -> dict[str, object]:
        paths.append(path)
        return document

    monkeypatch.setattr(cli, "_node_document", fake_document)
    result = runner.invoke(
        app,
        [
            "--network",
            "devnet",
            "node",
            "ratings",
            "--limit",
            "2",
            "--web",
            "https://explore.test",
        ],
    )
    assert result.exit_code == 0, result.output
    assert paths == ["/v1/ratings?limit=2"]
    assert "rated:        2" in result.stdout
    assert "mean:         1500.0" in result.stdout
    assert "median:       1495.5" in result.stdout
    assert "  1500-1599: 2" in result.stdout
    assert "miners:       2" in result.stdout
    assert "  1  sccpt1first  1602 ± 42" in result.stdout
    assert "  2  sccpt1second  1398 ± 88 (provisional)" in result.stdout
    assert "web: https://explore.test/#/ratings" in result.stdout


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["node", "ratings", "--limit", "0"], "--limit must be between 1 and 1000"),
        (["node", "ratings", "--limit", "1001"], "--limit must be between 1 and 1000"),
        (
            ["node", "token", "overview", "0960", "--transactions", "0"],
            "--transactions must be between 1 and 200",
        ),
        (
            ["node", "token", "overview", "0960", "--transactions", "201"],
            "--transactions must be between 1 and 200",
        ),
        (
            ["node", "token", "transactions", "0960", "--limit", "0"],
            "--limit must be between 1 and 200",
        ),
        (
            ["node", "token", "transactions", "0960", "--limit", "201"],
            "--limit must be between 1 and 200",
        ),
    ],
)
def test_explorer_limit_ranges_are_validated_before_any_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: list[str], message: str
) -> None:
    import sccp.cli as cli

    def unexpected(*_args: Any, **_kwargs: Any) -> dict[str, object]:
        raise AssertionError("a rejected limit must not reach the node")

    monkeypatch.setattr(cli, "_node_document", unexpected)
    result = runner.invoke(
        app,
        ["--network", "devnet", "--data-dir", str(tmp_path), *arguments],
    )
    assert result.exit_code == 2
    assert message in result.stderr


def test_node_read_commands_print_status_mempool_difficulty_epoch_and_peers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sccp.cli as cli

    asset = "ab" * 32
    documents: dict[str, dict[str, object]] = {
        "/v1/status": {
            "network": "devnet",
            "protocol_version": 1,
            "height": 42,
            "tip_hash": "aa" * 32,
            "genesis_hash": "bb" * 32,
            "peers": 3,
            "syncing": False,
            "mempool": {"transactions": 2, "proofs": 1},
            "witnesses": 4,
            "minted": 1_000,
            "minted_subsidy": 750,
            "burned": 25,
            "minted_assets": {asset: 90},
        },
        "/v1/mempool": {
            "network": "devnet",
            "transactions": ["11" * 32, "22" * 32],
            "proofs": ["33" * 32],
        },
        "/v1/difficulty": {
            "network": "devnet",
            "height": 42,
            "wins_required": 3,
            "seal_bits": 7,
            "retarget_interval": 20,
            "retarget_enabled": True,
            "history": [{"height": 41, "wins_required": 2, "seal_bits": 6}],
        },
        "/v1/epochs/3": {
            "network": "devnet",
            "epoch": 3,
            "matchable": True,
            "roster_root": "cc" * 32,
            "ended_at_height": 40,
            "beacon": {"height": 39, "hash": "dd" * 32},
            "roster": {"sccpt1alice": 1, "sccpt1bob": 2},
            "availability": {"sccpt1alice": "ee" * 32},
            "quotas": {"sccpt1alice": 4},
        },
    }
    peers = [
        {
            "url": "http://peer-one.test",
            "height": 41,
            "failures": 1,
            "trusted": True,
        },
        {
            "address": "sccpt1bob",
            "height": 40,
            "failures": 0,
            "banned_until": 99,
        },
    ]
    seen: list[str] = []

    def fake_document(_node: str | None, path: str) -> dict[str, object]:
        seen.append(path)
        return documents[path]

    monkeypatch.setattr(cli, "_node_document", fake_document)
    monkeypatch.setattr(cli, "_node_array", lambda *_args: peers)

    commands = [
        (["node", "status"], ["height:       42", "mempool:      2 transactions, 1 proofs"]),
        (["node", "mempool"], ["transactions: 2", "  " + "33" * 32]),
        (["node", "difficulty"], ["wins required:     3", "bits  6"]),
        (["node", "epoch", "--epoch", "3"], ["roster:       2 members", "quota 4"]),
        (["node", "peers"], ["peers: 2", "banned until 99"]),
    ]
    for arguments, expected in commands:
        result = runner.invoke(app, ["--network", "devnet", *arguments])
        assert result.exit_code == 0, result.output
        for needle in expected:
            assert needle in result.stdout, (arguments, needle)

    status = runner.invoke(app, ["--network", "devnet", "node", "status"])
    assert status.exit_code == 0, status.output
    assert "  " + (asset[:16] + "…") + "  90" in status.stdout
    assert seen == [
        "/v1/status",
        "/v1/mempool",
        "/v1/difficulty",
        "/v1/epochs/3",
        "/v1/status",
    ]


def test_node_block_prints_header_transactions_and_proofs_with_pgn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sccp.cli as cli

    pgn = '[Event "Devnet"]\n\n1. e4 e5 2. Nf3 *'
    document = {
        "network": "devnet",
        "height": 42,
        "hash": "aa" * 32,
        "parent_hash": "bb" * 32,
        "chain_work": 420,
        "main_chain": True,
        "block": {
            "header": {
                "timestamp": 1_700_000_000,
                "epoch": 3,
                "miner": "sccpt1miner",
                "beacon_hash": "cc" * 32,
                "wins_required": 3,
                "seal_bits": 7,
            },
            "coinbase": {},
            "transactions": [
                {
                    "type": "transfer",
                    "from": "sccpt1sender",
                    "fee": 10,
                    "payload": {"to": "sccpt1receiver"},
                }
            ],
            "proofs": [
                {
                    "proof_id": "dd" * 32,
                    "variant": "chess960",
                    "result": "white",
                    "termination": "checkmate",
                    "winner": "sccpt1white",
                    "opening": {"moves": ["e4", "e5"]},
                    "pgn": pgn,
                }
            ],
        },
    }
    seen: list[str] = []

    def fake_document(_node: str | None, path: str) -> dict[str, object]:
        seen.append(path)
        return document

    monkeypatch.setattr(cli, "_node_document", fake_document)
    result = runner.invoke(
        app,
        [
            "--network",
            "devnet",
            "node",
            "block",
            "42",
            "--pgn",
            "--web",
            "https://explore.test",
        ],
    )
    assert result.exit_code == 0, result.output
    assert seen == ["/v1/blocks/42"]
    assert "height:       42" in result.stdout
    assert "chain work:   420" in result.stdout
    assert "main chain:   True" in result.stdout
    assert "target:       wins 3, 7 seal bits" in result.stdout
    assert "transactions: 1" in result.stdout
    assert "proofs:       1" in result.stdout
    assert "opening: e4 e5" in result.stdout
    assert pgn in result.stdout
    assert "web: https://explore.test/#/blocks/42" in result.stdout


def test_node_tx_prints_a_confirmed_body_and_the_two_incomplete_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sccp.cli as cli

    txid_value = "12" * 32
    block_hash = "34" * 32
    body = {
        "from": "sccpt1sender",
        "nonce": 7,
        "fee": 10,
        "payload": {"to": "sccpt1receiver", "amount": 50},
    }
    seen: list[str] = []

    def fake_document(_node: str | None, path: str) -> dict[str, object]:
        seen.append(path)
        if path.startswith("/v1/transactions/"):
            return {
                "txid": txid_value,
                "network": "devnet",
                "type": "transfer",
                "in_mempool": False,
                "height": 42,
                "block_hash": block_hash,
            }
        return {"transactions": [body]}

    monkeypatch.setattr(cli, "_node_document", fake_document)
    monkeypatch.setattr(cli, "_transaction_in_block", lambda *_args: body)
    confirmed = runner.invoke(
        app,
        ["--network", "devnet", "node", "tx", txid_value, "--web", "https://explore.test"],
    )
    assert confirmed.exit_code == 0, confirmed.output
    assert "height:       42" in confirmed.stdout
    assert "from:         sccpt1sender" in confirmed.stdout
    assert "nonce:        7" in confirmed.stdout
    assert "  amount: 50" in confirmed.stdout
    assert "web: https://explore.test/#/transactions/" + txid_value in confirmed.stdout

    def mempool_document(_node: str | None, path: str) -> dict[str, object]:
        seen.append(path)
        return {
            "txid": txid_value,
            "network": "devnet",
            "type": "transfer",
            "in_mempool": True,
            "height": None,
            "block_hash": None,
        }

    monkeypatch.setattr(cli, "_node_document", mempool_document)
    pending = runner.invoke(app, ["--network", "devnet", "node", "tx", txid_value])
    assert pending.exit_code == 0, pending.output
    assert "in mempool:   True" in pending.stdout
    assert "height:" not in pending.stdout

    monkeypatch.setattr(
        cli,
        "_node_document",
        lambda *_args: {
            "txid": txid_value,
            "network": "devnet",
            "type": "transfer",
            "in_mempool": False,
            "height": 42,
            "block_hash": None,
        },
    )
    unknown_block = runner.invoke(app, ["--network", "devnet", "node", "tx", txid_value])
    assert unknown_block.exit_code == 0, unknown_block.output
    assert "block:        unknown" in unknown_block.stdout


def test_node_match_prints_seats_certificate_and_transcript_pgn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sccp.cli as cli

    document = {
        "match_id": "match-7",
        "network": "devnet",
        "epoch": 3,
        "round": 2,
        "variant": "chess960",
        "seats": ["sccpt1white", "sccpt1black"],
        "certificate": {
            "opening": {"start_fen": "start-position", "moves": ["e4", "e5"]},
            "time_control": {"initial_ms": 300_000, "increment_ms": 2_000, "delay_ms": 100},
            "engine_white": "stockfish",
            "engine_black": "lc0",
        },
        "transcript": {
            "result": {"result": "white", "termination": "checkmate", "plies": 31},
            "pgn": '[Event "Devnet"]\n\n1. e4 e5 *',
        },
    }
    seen: list[str] = []

    def fake_document(_node: str | None, path: str) -> dict[str, object]:
        seen.append(path)
        return document

    monkeypatch.setattr(cli, "_node_document", fake_document)
    result = runner.invoke(app, ["--network", "devnet", "node", "match", "match-7", "--pgn"])
    assert result.exit_code == 0, result.output
    assert seen == ["/v1/matches/match-7"]
    assert "white:        sccpt1white" in result.stdout
    assert "black:        sccpt1black" in result.stdout
    assert "start FEN:    start-position" in result.stdout
    assert "opening:      e4 e5" in result.stdout
    assert "time control: 300000 ms + 2000 ms / 100 ms delay" in result.stdout
    assert "result:       white" in result.stdout
    assert "termination:  checkmate" in result.stdout
    assert "plies:        31" in result.stdout
    assert '[Event "Devnet"]' in result.stdout

    partial = {
        "match_id": "match-8",
        "network": "devnet",
        "epoch": 3,
        "round": 2,
        "variant": "standard",
        "seats": ["sccpt1white"],
    }
    monkeypatch.setattr(cli, "_node_document", lambda *_args: partial)
    missing = runner.invoke(app, ["--network", "devnet", "node", "match", "match-8"])
    assert missing.exit_code == 0, missing.output
    assert "transcript:   not held by this node" in missing.stdout


def test_node_miner_rating_prints_the_record_and_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sccp.cli as cli

    document = {
        "network": "devnet",
        "address": "sccpt1miner",
        "rank": 2,
        "rating": 1602.4,
        "deviation": 42.2,
        "volatility": 0.0601,
        "variant": "chess960",
        "provisional": False,
        "wins": 4,
        "draws": 1,
        "losses": 2,
        "games": 7,
        "history": [
            {
                "epoch": 3,
                "height": 42,
                "rating": 1602.4,
                "deviation": 42.2,
                "games": 3,
            }
        ],
    }
    seen: list[str] = []

    def fake_document(_node: str | None, path: str) -> dict[str, object]:
        seen.append(path)
        return document

    monkeypatch.setattr(cli, "_node_document", fake_document)
    result = runner.invoke(
        app,
        [
            "--network",
            "devnet",
            "node",
            "miner-rating",
            "sccpt1miner",
            "--web",
            "https://explore.test",
        ],
    )
    assert result.exit_code == 0, result.output
    assert seen == ["/v1/ratings/sccpt1miner"]
    assert "rank:         2" in result.stdout
    assert "rating:       1602.4 ± 42.2" in result.stdout
    assert "volatility:   0.060100" in result.stdout
    assert "record:       4W 1D 2L in 7 games" in result.stdout
    assert "history:      1 periods" in result.stdout
    assert "epoch     3" in result.stdout
    assert "web: https://explore.test/#/miners/sccpt1miner" in result.stdout


def test_token_holder_transaction_and_miner_views_share_the_overview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sccp.cli as cli

    seen: list[str] = []

    def fake_document(_node: str | None, path: str) -> dict[str, object]:
        seen.append(path)
        return _token_overview_document()

    monkeypatch.setattr(cli, "_node_document", fake_document)
    prefix = ["--network", "devnet", "--data-dir", str(tmp_path), "node", "token"]
    cases = [
        (["holders", "0960"], ["sccpt1holder", "total 5.00"]),
        (["transactions", "0960", "--limit", "2"], ["transactions: 9 in total", "tx-transfer"]),
        (["miners", "0960"], ["miners:       1 listed", "sccpt1miner"]),
    ]
    for arguments, expected in cases:
        result = runner.invoke(app, [*prefix, *arguments])
        assert result.exit_code == 0, result.output
        for needle in expected:
            assert needle in result.stdout, (arguments, needle)
    assert seen == [
        "/v1/tokens/0960/overview?transaction_limit=1",
        "/v1/tokens/0960/overview?transaction_limit=2",
        "/v1/tokens/0960/overview?transaction_limit=1",
    ]


def test_node_tokens_and_local_token_notes_list_what_this_machine_approved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sccp.cli as cli

    token = _token_document()
    token["approved"] = False
    monkeypatch.setattr(
        cli,
        "_node_document",
        lambda *_args: {"network": "devnet", "tokens": [token]},
    )
    remember_token_note(
        token_notes_path(tmp_path),
        network="devnet",
        token=token,
        description="Operator-approved description.\nSecond line.",
        source="operator",
    )

    listed = runner.invoke(
        app, ["--network", "devnet", "--data-dir", str(tmp_path), "node", "tokens"]
    )
    assert listed.exit_code == 0, listed.output
    assert "tokens:       1" in listed.stdout
    assert "C960: Chess960  ticket 0960  NOT APPROVED, local note" in listed.stdout

    notes = runner.invoke(
        app,
        ["--network", "devnet", "--data-dir", str(tmp_path), "node", "token", "notes"],
    )
    assert notes.exit_code == 0, notes.output
    assert f"path:         {token_notes_path(tmp_path)}" in notes.stdout
    assert "notes:        1" in notes.stdout
    assert "  0960  chess960" in notes.stdout
    assert "    Operator-approved description." in notes.stdout
    assert "    source: operator" in notes.stdout

    empty = runner.invoke(
        app,
        [
            "--network",
            "devnet",
            "--data-dir",
            str(tmp_path / "empty"),
            "node",
            "token",
            "notes",
        ],
    )
    assert empty.exit_code == 0, empty.output
    assert "notes:        none" in empty.stdout


def test_token_note_commands_have_json_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sccp.cli as cli

    monkeypatch.setattr(cli, "_node_document", lambda *_args: _token_document())
    prefix = ["--json", "--network", "devnet", "--data-dir", str(tmp_path), "node", "token", "note"]

    approved = runner.invoke(
        app,
        [*prefix, "approve", "0960", "--description", "JSON note.", "--source", "desk"],
    )
    assert approved.exit_code == 0, approved.output
    document = json.loads(approved.stdout)
    assert document["ticket"] == "0960"
    assert document["description"] == "JSON note."

    shown = runner.invoke(app, [*prefix, "show", "0960"])
    assert shown.exit_code == 0, shown.output
    assert json.loads(shown.stdout)["source"] == "desk"

    forgotten = runner.invoke(app, [*prefix, "forget", "0960"])
    assert forgotten.exit_code == 0, forgotten.output
    assert json.loads(forgotten.stdout) == {
        "removed": True,
        "network": "devnet",
        "reference": "0960",
    }
