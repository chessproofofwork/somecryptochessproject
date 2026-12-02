"""``sccp matchmaker``: the matchmaking relay."""

from __future__ import annotations

from pathlib import Path

import pytest

from sccp.cli import app
from sccp.cli import matchmaker as matchmaker_cli
from sccp.config import DEVNET

from ._helpers import runner


def test_matchmaker_help_lists_run() -> None:
    result = runner.invoke(app, ["matchmaker", "--help"])
    assert result.exit_code == 0
    assert "run" in result.stdout


def test_matchmaker_run_refuses_bad_sweep_settings(tmp_path: Path) -> None:
    config = tmp_path / "relay.json"
    config.write_text("{}", encoding="utf-8")
    result = runner.invoke(
        app, ["matchmaker", "run", "--config", str(config), "--sweep-seconds", "0"]
    )
    assert result.exit_code == 2
    assert "--sweep-seconds must be positive" in result.output


def test_matchmaker_run_needs_a_config_for_the_file_roster() -> None:
    result = runner.invoke(app, ["matchmaker", "run"])
    assert result.exit_code == 2
    assert "--config is required unless --roster-source chain is selected" in result.output


def test_matchmaker_chain_roster_requires_a_node() -> None:
    result = runner.invoke(app, ["matchmaker", "run", "--roster-source", "chain"])
    assert result.exit_code == 2
    assert "--roster-source chain requires --node" in result.output


def test_the_relay_can_build_its_document_from_the_chain_with_no_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: dict[str, object] = {}

    class FakeNode:
        def __init__(self, url: str) -> None:
            self.url = url
            self.closed = False

        def close(self) -> None:
            self.closed = True

    def fake_from_chain(
        node: FakeNode,
        params: object,
        *,
        policy: dict[str, object],
    ) -> dict[str, object]:
        calls["url"] = node.url
        calls["params"] = params
        calls["policy"] = policy
        return {"network": DEVNET.network_id, "roster_source": "chain"}

    monkeypatch.setattr(matchmaker_cli, "NodeClient", FakeNode)
    monkeypatch.setattr(matchmaker_cli, "relay_config_from_chain", fake_from_chain)
    document, node_client = matchmaker_cli._relay_document(
        None,
        "chain",
        "http://node.example:8645",
        DEVNET,
        round_number=None,
        round_seconds=60,
        allow_unwitnessed_rounds=True,
    )

    assert document == {"network": DEVNET.network_id, "roster_source": "chain"}
    assert calls == {
        "url": "http://node.example:8645",
        "params": DEVNET,
        "policy": {"round_seconds": 60, "require_witnesses": False},
    }
    assert node_client is not None
