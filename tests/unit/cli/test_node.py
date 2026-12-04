"""``sccp node``: running a node and its read-only views."""

from __future__ import annotations

import json
import webbrowser
from pathlib import Path
from typing import Any

import pytest

from sccp.cli import app
from sccp.cli import node as cli_node
from sccp.cli import token as cli_token
from sccp.token_notes import (
    remember_token_note,
    token_notes_path,
)
from sccp.transport import client_for

from ._helpers import _account_document, _devnet_address, _token_document, runner


def test_node_run_serves_the_app(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import FastAPI

    served = capture_server(monkeypatch)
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

    from sccp.node.service import NodeService

    seen: dict[str, Any] = {}
    original = NodeService.open.__func__

    def spy(cls: Any, network: Any, **kwargs: Any) -> NodeService:
        seen["approved_tokens"] = kwargs.get("approved_tokens")
        return original(cls, network, **kwargs)

    monkeypatch.setattr(NodeService, "open", classmethod(spy))
    capture_server(monkeypatch)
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


def test_node_run_forwards_the_startup_flags(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--from-scratch`` and ``--snapshot-keep`` reach ``NodeService.open`` (D-06)."""
    from sccp.node.service import NodeService

    seen: dict[str, Any] = {}
    original = NodeService.open.__func__

    def spy(cls: Any, network: Any, **kwargs: Any) -> NodeService:
        seen.update(kwargs)
        return original(cls, network, **kwargs)

    monkeypatch.setattr(NodeService, "open", classmethod(spy))
    capture_server(monkeypatch)
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "node",
            "run",
            "--network",
            "devnet",
            "--from-scratch",
            "--snapshot-keep",
            "7",
        ],
    )
    assert result.exit_code == 0, result.output
    assert seen["from_scratch"] is True
    assert seen["snapshot_keep"] == 7

    # 0 means "keep every snapshot", which the service spells as ``None``.
    result = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "node", "run", "--network", "devnet", "--snapshot-keep", "0"],
    )
    assert result.exit_code == 0, result.output
    assert seen["snapshot_keep"] is None
    assert seen["from_scratch"] is False


def test_node_run_rejects_a_negative_snapshot_keep(data_dir: Path) -> None:
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "node",
            "run",
            "--network",
            "devnet",
            "--snapshot-keep",
            "-1",
        ],
    )
    assert result.exit_code == 2
    assert "--snapshot-keep must not be negative" in result.output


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

    served = capture_server(monkeypatch)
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
    assert f"mining proof blocks for {_devnet_address()}" in result.output
    assert served["app"] is not None


def test_node_run_can_hide_the_faucet(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:

    served = capture_server(monkeypatch)
    result = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "node", "run", "--network", "devnet", "--no-faucet"],
    )
    assert result.exit_code == 0, result.output
    with client_for(served["app"]) as client:
        response = client.get("/v1/faucet")
    assert response.status_code == 404
    assert response.json()["detail"] == "the faucet is disabled"


def test_node_run_warns_about_a_peer_that_is_down(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    capture_server(monkeypatch)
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


def test_node_run_needs_a_peer_before_it_polls_one(tmp_path: Path) -> None:
    result = runner.invoke(
        app, ["--data-dir", str(tmp_path), "node", "run", "--peer-poll-seconds", "5"]
    )
    assert result.exit_code == 2
    assert "--peer-poll-seconds needs --peer" in result.output


def test_the_relay_client_dials_a_loopback_peer() -> None:
    """A local replica is a legitimate fanout target, so the relay must not pin.

    The discovery client re-resolves and refuses a non-global answer; an
    operator-named peer is dialled as written instead.
    """
    from sccp.node.service import HttpPeerClient

    client = cli_node._relay_client("http://127.0.0.1:18646")
    assert isinstance(client, HttpPeerClient)
    client.close()


def test_node_run_wires_the_gossip_relay(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``--relay`` (default) hands the service a transport; ``--no-relay`` does not."""

    from sccp.node.service import NodeService

    opened: list[NodeService] = []
    original = NodeService.open.__func__

    def spy(cls: Any, network: Any, **kwargs: Any) -> NodeService:
        service = original(cls, network, **kwargs)
        opened.append(service)
        return service

    monkeypatch.setattr(NodeService, "open", classmethod(spy))
    capture_server(monkeypatch)
    command = [
        "--data-dir",
        str(data_dir),
        "node",
        "run",
        "--network",
        "devnet",
        "--port",
        "18645",
        "--peer",
        "http://127.0.0.1:1",
    ]
    relays = runner.invoke(app, command)
    assert relays.exit_code == 0, relays.output
    assert opened[0].relay_client is cli_node._relay_client
    assert opened[0].relay_enabled is True

    leaf = runner.invoke(app, [*command, "--no-relay"])
    assert leaf.exit_code == 0, leaf.output
    assert opened[1].relay_client is None
    assert opened[1].relay_enabled is False


def _serve_normally(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return capture_server(monkeypatch)


def test_node_run_reads_a_peer_file_and_warns_about_one_peer(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve_normally(monkeypatch)
    peers = tmp_path / "peers.txt"
    peers.write_text("# replicas\nhttp://127.0.0.1:1  # down on purpose\n", encoding="utf-8")
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "node",
            "run",
            "--network",
            "devnet",
            "--peer-file",
            str(peers),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "http://127.0.0.1:1" in result.output
    assert "fewer than two peers" in result.output


def test_node_run_refuses_plaintext_on_a_public_interface(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve_normally(monkeypatch)
    result = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "node", "run", "--network", "devnet", "--host", "0.0.0.0"],
    )
    assert result.exit_code == 2
    assert "refusing to serve plaintext" in result.output

    allowed = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "node",
            "run",
            "--network",
            "devnet",
            "--host",
            "0.0.0.0",
            "--i-terminate-tls-elsewhere",
        ],
    )
    assert allowed.exit_code == 0, allowed.output


def test_node_run_passes_tls_files_to_uvicorn(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    served = _serve_normally(monkeypatch)
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("cert", encoding="utf-8")
    key.write_text("key", encoding="utf-8")
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "node",
            "run",
            "--network",
            "devnet",
            "--host",
            "0.0.0.0",
            "--tls-cert",
            str(cert),
            "--tls-key",
            str(key),
        ],
    )
    assert result.exit_code == 0, result.output
    assert served["options"]["ssl_certfile"] == str(cert)
    assert served["options"]["ssl_keyfile"] == str(key)

    half = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "node", "run", "--tls-cert", str(cert)],
    )
    assert half.exit_code == 2
    assert "must be given together" in half.output


def test_discovery_options_are_validated(data_dir: Path, tmp_path: Path) -> None:
    without = runner.invoke(
        app, ["--data-dir", str(data_dir), "node", "run", "--seed", "https://a.example.org"]
    )
    assert without.exit_code == 2
    assert "only apply with --discover" in without.output

    empty = tmp_path / "empty.json"
    empty.write_text('{"format": 1, "network": "devnet", "peers": []}', encoding="utf-8")
    no_seeds = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "node",
            "run",
            "--network",
            "devnet",
            "--discover",
            "--seed-file",
            str(empty),
        ],
    )
    assert no_seeds.exit_code == 2
    assert "at least one seed" in no_seeds.output

    foreign = tmp_path / "foreign.json"
    foreign.write_text(
        '{"format": 1, "network": "testnet", "peers": ["https://a.example.org"]}',
        encoding="utf-8",
    )
    wrong_network = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "node",
            "run",
            "--network",
            "devnet",
            "--discover",
            "--seed-file",
            str(foreign),
        ],
    )
    assert wrong_network.exit_code == 2
    assert "seed list is for" in wrong_network.output

    # A publisher's name travels with the refusal, and one bad list of several is
    # still refused: several files are unioned, not "first one wins".
    named = tmp_path / "named.json"
    named.write_text(
        '{"format": 1, "network": "testnet", "publisher": "someone-else",'
        ' "peers": ["https://b.example.org"]}',
        encoding="utf-8",
    )
    local = tmp_path / "local.json"
    local.write_text(
        '{"format": 1, "network": "devnet", "publisher": "me", "peers": ["https://a.example.org"]}',
        encoding="utf-8",
    )
    mixed = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "node",
            "run",
            "--network",
            "devnet",
            "--discover",
            "--seed-file",
            str(local),
            "--seed-file",
            str(named),
        ],
    )
    assert mixed.exit_code == 2
    assert "someone-else" in mixed.output
    assert "seed list is for 'testnet'" in mixed.output


def test_node_policy_prints_what_this_node_holds(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The policy is the node's, not consensus: read it instead of guessing."""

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
        "read_rate_per_second": 50.0,
        "read_burst": 200,
    }
    asked: list[str] = []

    def fake_node(node: str | None, path: str, payload: Any = None) -> dict[str, Any]:
        asked.append(path)
        return document

    monkeypatch.setattr(cli_node, "_node_document", fake_node)
    result = runner.invoke(app, ["node", "policy", "--node", "http://node.test:8645"], env=env)
    assert result.exit_code == 0, result.output
    assert asked == ["/v1/policy"]
    assert "proof bytes:         4194304" in result.stdout
    assert "pending per sender:  128" in result.stdout
    assert "writes per second:   20" in result.stdout
    assert "proofs per second:   50" in result.stdout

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


def test_node_account_prints_balances_assets_htlcs_and_a_browser_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    address = "sccpt1" + "1" * 50
    paths: list[str] = []

    def fake_document(_node: str | None, path: str) -> dict[str, object]:
        paths.append(path)
        return _account_document(address)

    monkeypatch.setattr(cli_node, "_node_document", fake_document)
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

    address = "sccpt1" + "2" * 50

    def fake_document(_node: str | None, _path: str) -> dict[str, object]:
        return _account_document(address)

    opened: list[str] = []

    def fake_open(url: str) -> bool:
        opened.append(url)
        return True

    monkeypatch.setattr(cli_node, "_node_document", fake_document)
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

    monkeypatch.setattr(cli_node, "_node_document", fake_document)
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

    def unexpected(*_args: Any, **_kwargs: Any) -> dict[str, object]:
        raise AssertionError("a rejected limit must not reach the node")

    monkeypatch.setattr(cli_node, "_node_document", unexpected)
    monkeypatch.setattr(cli_token, "_node_document", unexpected)
    result = runner.invoke(
        app,
        ["--network", "devnet", "--data-dir", str(tmp_path), *arguments],
    )
    assert result.exit_code == 2
    assert message in result.stderr


def test_node_read_commands_print_status_mempool_difficulty_epoch_and_peers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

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

    monkeypatch.setattr(cli_node, "_node_document", fake_document)
    monkeypatch.setattr(cli_node, "_node_array", lambda *_args: peers)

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

    monkeypatch.setattr(cli_node, "_node_document", fake_document)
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

    monkeypatch.setattr(cli_node, "_node_document", fake_document)
    monkeypatch.setattr(cli_node, "_transaction_in_block", lambda *_args: body)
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

    monkeypatch.setattr(cli_node, "_node_document", mempool_document)
    pending = runner.invoke(app, ["--network", "devnet", "node", "tx", txid_value])
    assert pending.exit_code == 0, pending.output
    assert "in mempool:   True" in pending.stdout
    assert "height:" not in pending.stdout

    monkeypatch.setattr(
        cli_node,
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

    monkeypatch.setattr(cli_node, "_node_document", fake_document)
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
    monkeypatch.setattr(cli_node, "_node_document", lambda *_args: partial)
    missing = runner.invoke(app, ["--network", "devnet", "node", "match", "match-8"])
    assert missing.exit_code == 0, missing.output
    assert "transcript:   not held by this node" in missing.stdout


def test_node_miner_rating_prints_the_record_and_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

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

    monkeypatch.setattr(cli_node, "_node_document", fake_document)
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


def test_node_tokens_and_local_token_notes_list_what_this_machine_approved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    token = _token_document()
    token["approved"] = False
    monkeypatch.setattr(
        cli_node,
        "_node_document",
        lambda *_args: {"network": "devnet", "tokens": [token]},
    )
    monkeypatch.setattr(
        cli_token,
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


def capture_server(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Stand in for uvicorn's server so ``node run`` returns immediately.

    The supervisor is :class:`sccp.node.run.NodeRuntime`; it builds a
    ``uvicorn.Server`` from a config and runs it. Replacing the server (rather
    than patching a module-level ``uvicorn.run``) is what keeps this a test of
    the real runtime path, including its start/stop of the workers (audit D-13).
    """
    import uvicorn

    captured: dict[str, Any] = {}

    class _Server:
        should_exit = False
        started = False

        def __init__(self, config: Any) -> None:
            captured["app"] = config.app
            captured["host"] = config.host
            captured["port"] = config.port
            captured["options"] = {
                "ssl_certfile": config.ssl_certfile,
                "ssl_keyfile": config.ssl_keyfile,
                "proxy_headers": config.proxy_headers,
            }

        def run(self) -> None:
            captured["ran"] = True

    monkeypatch.setattr(uvicorn, "Server", _Server)
    return captured
