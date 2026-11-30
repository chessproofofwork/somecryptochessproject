"""Shared constants and helpers for the CLI tests."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any, ClassVar

import chess
from typer.testing import CliRunner

from sccp.chess.pgn import validate_pgn
from sccp.cli import app
from sccp.config import DEVNET
from sccp.crypto.address import encode_address
from sccp.crypto.pq import hybrid_keypair_from_seed
from sccp.errors import RelayError
from sccp.protocol.transcript import (
    build_win_proof,
    create_result,
    expected_from_certificate,
    render_transcript_pgn,
    sign_result,
)
from sccp.wallet.pending import PendingEntry

runner = CliRunner()


FAST = ["--kdf-n", "1024", "--created-at", "1700000000"]


def _new(tmp_path: Path, env: dict[str, str], *extra: str) -> Any:
    path = tmp_path / "wallet.key"
    return runner.invoke(app, ["wallet", "new", "--out", str(path), *FAST, *extra], env=env)


def _write_secret(path: Path, text: str) -> Path:
    """Write key material with the mode the CLI's readers require."""
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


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

    def transaction(self, digest: str) -> dict[str, object]:
        """Model ``GET /v1/transactions/{txid}``: everything submitted is mined.

        ``dex swap --private`` polls this until the commitment is in a block, so a
        stand-in that never answers would hang the test instead of failing it.
        """
        return {"txid": digest, "height": _RecordingNode.mined_at, "in_mempool": False}

    mined_at: ClassVar[int] = 42

    def close(self) -> None:
        return None


def txid_of(tx: Any) -> str:
    from sccp.chain.tx import txid

    return txid(tx)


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


def _devnet_address() -> str:
    return encode_address(hybrid_keypair_from_seed(bytes([9]) * 32).public_key_bytes, DEVNET)


def _eth_key_file(tmp_path: Path, text: str = "11" * 32) -> Path:
    """Write a mode-600 key file, as the CLI insists on."""
    path = tmp_path / "eth.key"
    path.write_text(text + "\n", encoding="utf-8")
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    return path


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
