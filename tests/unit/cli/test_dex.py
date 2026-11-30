"""``sccp dex``: pools, liquidity and swaps."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sccp.cli import app
from sccp.cli import dex as cli_dex
from sccp.config import UNITS_PER_COIN

from ._helpers import FAST, account_document, runner


def test_dex_tokens_names_the_ticket_and_the_display_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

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
    monkeypatch.setattr(cli_dex, "_node_document", lambda *_args: document)
    result = runner.invoke(app, ["dex", "tokens", "--node", "http://node.test:8645"])
    assert result.exit_code == 0, result.output
    assert (
        f"Gold Coin [token-0042] (GOLD) ticket 0042 standard asset {token_id} cap 21000000 coins"
    ) in result.stdout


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


def test_dex_swap_private_commits_then_reveals_the_same_order(
    tmp_path: Path,
    env: dict[str, str],
    recorded_node: list[Any],
    node_accounts: dict[str, dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--private`` submits a commit, waits for its block, then the matching reveal."""
    from sccp.chain import dex
    from sccp.config import CHESS960_ASSET_ID
    from sccp.protocol.models import TxType

    key = tmp_path / "trader.key"
    created = runner.invoke(
        app, ["wallet", "new", "--out", str(key), "--network", "devnet", *FAST], env=env
    )
    assert created.exit_code == 0, created.output
    address = created.stdout.strip()
    node_accounts[address] = account_document(address, spendable=200 * UNITS_PER_COIN, nonce=7)

    pool_id = "ab" * 32
    documents: dict[str, dict[str, object]] = {
        f"/v1/pools/{pool_id}": {
            "pool_id": pool_id,
            "asset_a": "",
            "asset_b": CHESS960_ASSET_ID,
            "reserve_a": 10 * UNITS_PER_COIN,
            "reserve_b": 20 * UNITS_PER_COIN,
            "total_shares": 1_000,
            "fee_bps": 30,
        },
        "/v1/status": {"height": 40},
    }
    monkeypatch.setattr(cli_dex, "_node_document", lambda _node, path: documents[path])

    result = runner.invoke(
        app,
        [
            "--json",
            "--data-dir",
            str(tmp_path / "no-chain"),
            "dex",
            "swap",
            "--network",
            "devnet",
            "--key",
            str(key),
            "--node",
            "http://node.test:8645",
            "--pool",
            pool_id,
            "--amount-in",
            "1",
            "--min-out",
            "1",
            "--private",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    commit, reveal = recorded_node
    assert commit.type is TxType.SWAP_COMMIT
    assert reveal.type is TxType.SWAP
    # The commitment hides the order; the reveal's salt is what names it, and the
    # two must digest to the same value or the chain would refuse the reveal.
    assert (
        dex.swap_commitment(
            sender=address,
            pool_id=pool_id,
            asset_in="",
            amount_in=reveal.payload["amount_in"],
            min_amount_out=reveal.payload["min_amount_out"],
            deadline_height=reveal.payload["deadline_height"],
            salt=reveal.payload["salt"],
        )
        == commit.payload["commitment"]
    )
    assert commit.payload["expires_at_height"] == reveal.payload["deadline_height"]
    payload = json.loads(result.stdout)
    assert payload["type"] == "swap"
    assert payload["commit_txid"]
    assert payload["commit_height"] == 42


def test_dex_swap_private_needs_room_for_a_second_block(tmp_path: Path) -> None:
    """A one-block deadline could never be revealed: the chain needs a later block."""
    result = runner.invoke(
        app,
        [
            "dex",
            "swap",
            "--network",
            "devnet",
            "--key",
            str(tmp_path / "missing.key"),
            "--pool",
            "ab" * 32,
            "--amount-in",
            "1",
            "--deadline-blocks",
            "1",
            "--private",
        ],
    )
    assert result.exit_code == 2
    assert "at least 2" in result.output


def test_dex_swap_private_needs_the_node_it_polls(tmp_path: Path) -> None:
    """Without ``--node`` there is nothing to ask which block the commit landed in."""
    result = runner.invoke(
        app,
        [
            "dex",
            "swap",
            "--network",
            "devnet",
            "--key",
            str(tmp_path / "missing.key"),
            "--pool",
            "ab" * 32,
            "--amount-in",
            "1",
            "--private",
        ],
    )
    assert result.exit_code == 2
    assert "--private needs --node" in result.output
