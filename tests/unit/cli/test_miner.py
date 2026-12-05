"""``sccp miner``: the unattended miner and its on-chain keys."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sccp.cli import app
from sccp.cli import miner as cli_miner
from sccp.config import DEVNET, UNITS_PER_COIN
from sccp.crypto.address import encode_address
from sccp.crypto.pq import generate_hybrid_keypair
from sccp.crypto.wallet import read_header

from ._helpers import NONCE_SECRET, _new, runner


def test_miner_commands_do_not_refuse_a_hybrid_key() -> None:
    """Every keyfile is hybrid, so the old classical-only guard is gone."""
    import sccp.cli as cli

    assert not hasattr(cli, "_classical_keypair")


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
    from sccp.cli._support import _witness_keys

    keypair = generate_hybrid_keypair()
    path = tmp_path / "witness-2.pub"
    path.write_text(keypair.public_key_hex + "\n", encoding="utf-8")

    pairs = _witness_keys(DEVNET, (), (path,))
    assert pairs == [(encode_address(keypair.public_key_bytes, DEVNET), keypair.public_key_hex)]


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


def test_the_availability_secret_warns_when_it_is_an_argument(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--nonce-secret`` is in ``ps`` and in shell history; the file form is quiet.

    The value is still accepted, because a fresh devnet secret on a laptop is
    not a secret -- but an operator on a shared host should be told once, by the
    tool, rather than by a write-up.
    """
    from sccp.cli._support import _nonce_secret

    assert _nonce_secret("11" * 32, None) == "11" * 32
    assert "--nonce-secret-file" in capsys.readouterr().err

    secret = tmp_path / "nonce.secret"
    secret.write_text("22" * 32 + "\n", encoding="utf-8")
    assert _nonce_secret(None, secret) == "22" * 32
    assert capsys.readouterr().err == ""
    # Not passing either is not a warning: the caller generates a fresh secret.
    assert _nonce_secret(None, None) is None
    assert capsys.readouterr().err == ""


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


def test_miner_renew_extends_the_lease_the_chain_records(
    tmp_path: Path,
    faucet_key: Path,
    env: dict[str, str],
    recorded_node: list[Any],
) -> None:
    """The renewal is built from real chain state, not from a guess.

    The ``renew`` command reads the lease off the local chain and only then
    builds, so this starts from a chain whose first block actually registered the
    faucet key -- the shape a fleet is in when a lease is running out -- and
    checks the transaction it hands the node. An address that is not registered
    is refused, which is the other half: a renewal is never a way to register.
    """
    from sccp.chain.genesis import faucet_keypair
    from sccp.chain.storage import Storage, persist_chain
    from sccp.node.miner import NodeMiner
    from sccp.node.service import NodeService
    from sccp.wallet.service import WalletService

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    keypair = faucet_keypair("devnet")
    service = NodeService.open(DEVNET)
    # Devnet's bootstrap window accepts a registration in its blocks: that is
    # the chain a fleet renews against, not the genesis one.
    wallet = WalletService(DEVNET, service.chain.state, chain=service.chain)
    service.submit_transaction(wallet.build_register(keypair, engine="stockfish-19"))
    assert NodeMiner(service, wallet.address_for(keypair)).mine_once() is not None
    storage = Storage(data_dir / "chain.sqlite")
    try:
        persist_chain(service.chain, storage)
    finally:
        storage.close()
        service.close()

    renew = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "miner",
            "renew",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
            "--extend-epochs",
            "5",
        ],
        env=env,
    )
    assert renew.exit_code == 0, renew.output
    assert "renewed the registration" in renew.stdout
    assert [tx.type for tx in recorded_node] == ["update_registration"]
    assert recorded_node[0].payload["extend_epochs"] == 5


def test_miner_renew_refuses_an_address_the_chain_has_never_registered(
    data_dir: Path,
    faucet_key: Path,
    env: dict[str, str],
    recorded_node: list[Any],
) -> None:
    """A lapsed registration and a missing one are different answers.

    ``update_registration`` extends a lease that exists; it never creates one, so
    a genesis-only chain must say "register before renewing" rather than submit a
    transaction the transaction layer would reject.
    """
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "miner",
            "renew",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
            "--extend-epochs",
            "5",
        ],
        env=env,
    )
    assert result.exit_code == 1
    assert "is not registered" in result.output
    assert recorded_node == []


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

    monkeypatch.setattr(cli_miner, "_local_node", local_node)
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
