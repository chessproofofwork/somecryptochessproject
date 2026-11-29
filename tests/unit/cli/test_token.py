"""``sccp node token``: token records, holders and local notes."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from sccp.cli import app
from sccp.cli import node as cli_node
from sccp.cli import token as cli_token
from sccp.token_notes import (
    C960_DESCRIPTION,
    UNAPPROVED_DESCRIPTION,
    load_token_notes,
    remember_token_note,
    token_notes_path,
)

from ._helpers import _token_document, _token_overview_document, runner


def test_token_overview_prints_the_record_amounts_clock_and_activities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    paths: list[str] = []

    def fake_document(_node: str | None, path: str) -> dict[str, object]:
        paths.append(path)
        return _token_overview_document()

    monkeypatch.setattr(cli_node, "_node_document", fake_document)
    monkeypatch.setattr(cli_token, "_node_document", fake_document)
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

    monkeypatch.setattr(cli_token, "_node_document", lambda *_args: _token_document())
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

    monkeypatch.setattr(cli_node, "_node_document", lambda *_args: _token_document())
    monkeypatch.setattr(cli_token, "_node_document", lambda *_args: _token_document())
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

    document = _token_overview_document()
    monkeypatch.setattr(cli_token, "_node_document", lambda *_args: document)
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


def test_token_holder_transaction_and_miner_views_share_the_overview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    seen: list[str] = []

    def fake_document(_node: str | None, path: str) -> dict[str, object]:
        seen.append(path)
        return _token_overview_document()

    monkeypatch.setattr(cli_token, "_node_document", fake_document)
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


def test_token_note_commands_have_json_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    monkeypatch.setattr(cli_token, "_node_document", lambda *_args: _token_document())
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
