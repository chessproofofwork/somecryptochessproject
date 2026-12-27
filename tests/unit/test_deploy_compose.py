"""The deployment's compose file must spell addresses the code still accepts.

`docker compose up` with a stale address literal is not a cosmetic bug: the node
validates `--miner-address` before it binds the port, exits with status 2, and
every service that waits for the node is skipped, so the stack comes up empty and
the redeploy workflow fails on "container ... is unhealthy".

That is exactly what happened when the one-scheme refactor moved addresses to
version 1 — a 33-byte program committing to the 1985-byte hybrid public key.
`docker-compose.yml` kept a version-0 literal from the Ed25519 era, which
`decode_address` now rejects as "unsupported address version 0".
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from deploy import keep_testnet_seats as keeper
from deploy import seed_testnet_demo as seed
from deploy import synthetic_testnet_traffic as traffic
from deploy.init_testnet_stack import DEFAULT_PASSPHRASE, write_stack

from sccp.config import C960_VARIANT, TESTNET
from sccp.crypto.address import validate_address
from sccp.miner.heartbeat import Heartbeat

COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.yml"
"""The stack file the deploy workflow uploads to the VM."""

ADDRESS = re.compile(r"sccpt1[0-9a-z]+")

TRAFFIC = "/app/deploy/synthetic_testnet_traffic.py"
"""The generator's script inside the container, as the traffic service runs it."""

BOOTSTRAP = "/app/deploy/bootstrap_testnet_stack.py"
"""The bootstrap job's script inside the container."""

SEED = "deploy.seed_testnet_demo"
"""The demo pool and bridge seeder module, run with ``python -m``."""

KEEPER = "/app/deploy/keep_testnet_seats.py"
"""The lease-renewal service's script inside the container."""


def _option_arguments(text: str, option: str) -> list[str]:
    """Every argument that follows ``option`` in a compose command list."""
    lines = [line.strip() for line in text.splitlines()]
    arguments: list[str] = []
    for index, line in enumerate(lines[:-1]):
        if line == f"- {option}":
            arguments.append(lines[index + 1].removeprefix("- ").strip())
    return arguments


def test_the_node_mines_to_the_address_the_stack_writes(tmp_path: Path) -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    passphrase = re.search(r"SCCP_STACK_PASSPHRASE:\s*(\S+)", text)
    assert passphrase is not None, "the init service no longer pins the stack passphrase"
    assert passphrase.group(1) == DEFAULT_PASSPHRASE

    arguments = _option_arguments(text, "--miner-address")
    assert len(arguments) == 1, "expected exactly one --miner-address (the node's miner)"

    summary = write_stack(tmp_path, passphrase=passphrase.group(1))
    miners = summary["miners"]
    assert isinstance(miners, list)
    expected = str(miners[0]["address"])

    assert arguments[0] == expected
    assert validate_address(arguments[0], TESTNET)


def test_the_stack_runs_two_miners_per_variant() -> None:
    """Four fixed miners: one standard pair and one chain-registered C960 pair.

    ``chess960`` is a ruleset, not a variant name on testnet. The bootstrap
    registers the shipped token as ``token-0960``, and a miner that names the
    ruleset instead exits before it polls the relay.
    """
    text = COMPOSE.read_text(encoding="utf-8")
    for index in range(1, 5):
        assert f"miner-{index}:" in text, f"miner-{index} service is missing"
    variants = sorted(_option_arguments(text, "--variant"))
    assert variants == ["standard", "standard", C960_VARIANT, C960_VARIANT]
    assert C960_VARIANT not in TESTNET.variant_names()


def test_every_address_literal_in_the_compose_file_is_a_testnet_address() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    literals = ADDRESS.findall(text)
    assert literals, "the node command lost its miner address"
    for literal in literals:
        assert validate_address(literal, TESTNET), f"{literal} is not a testnet address"


def _service_arguments(text: str, entrypoint: str) -> list[str]:
    """The arguments the service that runs ``entrypoint`` passes to it."""
    lines = text.splitlines()
    markers = (
        f'entrypoint: ["python", "{entrypoint}"]',
        f'entrypoint: ["python", "-m", "{entrypoint}"]',
    )
    start = next(
        (index for index, line in enumerate(lines) if any(marker in line for marker in markers)),
        None,
    )
    assert start is not None, f"no service runs {entrypoint}"
    arguments: list[str] = []
    in_command = False
    for line in lines[start + 1 :]:
        stripped = line.strip()
        if stripped == "command:":
            in_command = True
            continue
        if not in_command or stripped.startswith("#"):
            continue
        if not stripped.startswith("- "):
            break
        arguments.append(stripped.removeprefix("- ").strip().strip('"'))
    return arguments


def test_the_bootstrap_funds_as_many_seats_as_the_traffic_asks_for() -> None:
    """Two numbers in two services: the chain pays for exactly the seats run.

    The bootstrap's `--seat-count` funds the role seats in block 1 and the traffic
    container's `--extra-miners` seats them. A bootstrap that funded fewer leaves
    a seat asking the faucet at run time -- the 2026-11-30 failure -- and one that
    funded more pays for accounts nothing runs.
    """
    text = COMPOSE.read_text(encoding="utf-8")
    funded = _service_arguments(text, BOOTSTRAP)
    seated = _service_arguments(text, TRAFFIC)

    assert funded[funded.index("--seat-count") + 1] == "2"
    assert seated[seated.index("--extra-miners") + 1] == "2"


def test_the_keeper_command_speaks_the_flags_the_keeper_accepts() -> None:
    """Every seat is a standing registration, and this service keeps it on chain.

    A seat cannot lapse (docs/design/NO_BOND.md §3), but a reset chain or a new
    key still needs its `register` / `register_witness` posted. A stale flag here
    would make the keeper exit at start-up and the containers restart it in a
    loop, registering nothing.
    """
    text = COMPOSE.read_text(encoding="utf-8")
    argv = _service_arguments(text, KEEPER)
    assert argv, "the keeper service lost its command"
    parsed = keeper._parser().parse_args(argv)
    assert parsed.node == "http://node:8645"
    assert parsed.keys_dir == Path("/stack/keys")
    assert parsed.passphrase_file == Path("/stack/passphrase")
    assert parsed.poll_seconds > 0
    assert not parsed.once, "a one-shot keeper exits before a later reset can register it"

    block = _service_block(text, "keeper")
    # Read-only: the keeper reads keyfiles and signs, it never writes the stack.
    assert "stack:/stack:ro" in block
    assert "restart: unless-stopped" in block
    assert "condition: service_completed_successfully" in block


def test_the_seed_command_speaks_the_flags_the_seeder_accepts() -> None:
    """The seed service must not exit before the bridge or the pool exists."""
    argv = _service_arguments(COMPOSE.read_text(encoding="utf-8"), SEED)
    assert argv == ["--stack", "/stack", "--node", "http://node:8645"]
    parsed = seed._parser().parse_args(argv)
    assert (parsed.stack.name, parsed.node) == ("stack", "http://node:8645")


def test_the_traffic_command_speaks_the_flags_the_generator_accepts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale flag would make the traffic service exit before it sends anything."""
    argv = _service_arguments(COMPOSE.read_text(encoding="utf-8"), TRAFFIC)
    assert argv, "the traffic service lost its command"
    captured: dict[str, object] = {}

    def fake_run(client: httpx.Client, **kwargs: object) -> list[traffic.CycleReport]:
        captured.update(kwargs)
        return []

    monkeypatch.setattr(traffic, "run", fake_run)
    assert traffic.main(argv) == 0

    options = captured["options"]
    assert isinstance(options, traffic.Options)
    assert (options.node, options.relay) == ("http://node:8645", "http://relay:8646")
    # The two extra roles are seated, kept up, and given the witness keys a claim
    # needs: the slow seat produces flags and the alternate engine diversifies the
    # roster, so neither is a churn demo here.
    assert options.extra_miners == 2
    assert options.max_extra_online == 2
    assert options.extra_miner_churn is False
    assert options.witness_key_files == traffic.EXTRA_WITNESS_KEY_FILES
    assert options.witness_urls == ("http://witness-2:8647", "http://witness-3:8648")


def test_the_public_relay_builds_its_roster_from_the_chain() -> None:
    """A deploy that keeps the static roster would gate the open arena again."""
    relay = _service_block(COMPOSE.read_text(encoding="utf-8"), "relay")
    assert _option_arguments(relay, "--roster-source") == ["chain"]
    assert _option_arguments(relay, "--node") == ["http://node:8645"]


def test_the_stack_runs_three_clock_witnesses() -> None:
    """The relay signs, and two independent services audit and co-sign.

    Without the relay's ``--witness-key`` no receipt is signed, so a flagged game
    cannot become a bond-backed timeout claim: the whole timeout path is dead on
    the deployment. The two extra witnesses are what make the role redundant.
    """
    text = COMPOSE.read_text(encoding="utf-8")
    assert "- --witness-key" in text
    assert "/stack/keys/witness-1.key" in text
    for name in ("witness-2:", "witness-3:"):
        assert name in text, f"{name} service is missing"
    for index in (1, 2, 3):
        # Four miners, two witness services and the extra miner fleet each read
        # the public key file.
        assert text.count(f"/stack/keys/witness-{index}.pub") == 7
    assert text.count("- --relay-witness-key-file") == 18
    assert (
        _option_arguments(text, "--witness-url")
        == [
            "http://witness-2:8647",
            "http://witness-3:8648",
        ]
        * 5
    )
    assert "8647:8647" not in text and "8648:8648" not in text, (
        "the witnesses are internal evidence sources, not a published API"
    )


def _service_block(text: str, name: str) -> str:
    """The lines of one compose service, from its header to the next sibling."""
    lines = text.splitlines()
    start = lines.index(f"  {name}:")
    block: list[str] = []
    for line in lines[start + 1 :]:
        if line.strip() and not line.startswith("    "):
            break
        block.append(line)
    return "\n".join(block)


def test_a_wedged_node_or_relay_is_restarted_not_left_running() -> None:
    """`restart:` fires on exit; the failures here never exit.

    On 2026-11-28 the node was alive at 24% CPU, replaying, and had never bound
    8645: the host answered, every container said `running`, and the public API
    returned 502 for hours. The healthcheck is what notices; the autoheal sidecar
    is what acts on it.
    """
    text = COMPOSE.read_text(encoding="utf-8")
    sidecar = _service_block(text, "autoheal")
    assert "willfarrell/autoheal:" in sidecar, "the restart-on-unhealthy sidecar is gone"
    assert "/var/run/docker.sock:/var/run/docker.sock" in sidecar
    assert "AUTOHEAL_CONTAINER_LABEL: autoheal" in sidecar

    # The miners belong on this list for the same reason the node does: a seat that
    # wedges stops producing blocks while its container still reports `running`, so
    # only its own healthcheck can see it (see the heartbeat test below).
    labelled = ("node", "relay", "miner-1", "miner-2", "miner-3", "miner-4")
    for name in labelled:
        assert 'autoheal: "true"' in _service_block(text, name), f"{name} opted out of autoheal"

    # The witnesses and the generators stay unlabelled on purpose: they are
    # read-only observers, a restart cannot fix a clock witness whose key the relay
    # does not trust, and their failures already surface as refused claims and a
    # flat height rather than as a container state.
    for name in ("witness-2", "witness-3", "traffic", "drip"):
        assert "autoheal" not in _service_block(text, name)


def test_the_node_healthcheck_covers_a_replay() -> None:
    """A start period shorter than a replay makes autoheal fight the replay."""
    node = _service_block(COMPOSE.read_text(encoding="utf-8"), "node")
    period = re.search(r"start_period:\s*(\d+)s", node)
    assert period is not None, "the node healthcheck lost its start period"
    assert int(period.group(1)) >= 300, (
        "a node replaying chain.sqlite takes minutes; a shorter start period lets "
        "autoheal restart it mid-replay, a loop that never finishes"
    )
    # 2026-12-11: 300s of start period plus 12 retries ten seconds apart is
    # seven minutes to the second, and the testnet restarted the node on exactly
    # that cadence for hours. The node was not wedged -- a burst of
    # `GET /v1/finality` polls was replaying PGNs and verifying drand pairings on
    # every worker thread. Fewer retries means a busy node is shot before it can
    # answer, and the restart is what empties the caches that made it busy.
    retries = re.search(r"retries:\s*(\d+)", node)
    assert retries is not None, "the node healthcheck lost its retry budget"
    assert int(retries.group(1)) >= 30, (
        "a burst of finality walks holds every worker for tens of seconds; a "
        "shorter retry budget turns that into a restart, not a slow answer"
    )


def _miner_healthchecks(text: str) -> list[str]:
    """The `python -c` payload each miner's healthcheck runs."""
    payloads: list[str] = []
    for index in range(1, 5):
        block = _service_block(text, f"miner-{index}")
        match = re.search(r'^\s+- "([^"]*sccp\.miner\.heartbeat[^"]*)"$', block, re.MULTILINE)
        assert match is not None, f"miner-{index} lost its heartbeat healthcheck"
        payloads.append(match.group(1))
    return payloads


def _run_healthcheck(payload: str, heartbeat: Path) -> int:
    """Run a healthcheck payload the way Docker does, against ``heartbeat``."""
    result = subprocess.run(
        [sys.executable, "-c", payload],
        env={**os.environ, "SCCP_MINER_HEARTBEAT": str(heartbeat)},
        capture_output=True,
        check=False,
    )
    return result.returncode


def test_a_wedged_miner_is_restarted_by_its_heartbeat(tmp_path: Path) -> None:
    """A miner that stops polling never exits, so its healthcheck measures progress.

    `sccp miner run --heartbeat-file` touches the file after every poll: a hung
    engine or a request that never returns stops the touches while the process and
    its container stay up, which is the one miner failure `restart:` cannot see.

    This runs the payload the compose healthcheck actually executes, so a typo in
    that one-liner fails here instead of during an outage.
    """
    text = COMPOSE.read_text(encoding="utf-8")
    payloads = _miner_healthchecks(text)
    assert len(set(payloads)) == 1, "the four miners must agree on what health means"

    # The healthcheck reads `DEFAULT_HEARTBEAT` while the miner writes the path it
    # was given; a drift between the two restarts a healthy miner forever.
    arguments = _option_arguments(text, "--heartbeat-file")
    assert arguments == ["/tmp/sccp-miner-heartbeat"] * 4

    # Docker only judges a container unhealthy after start_period plus the retries,
    # and the loop ticks whether or not this seat has a game, so five minutes of
    # silence is a stopped loop rather than a quiet epoch.
    period = re.search(r"start_period:\s*(\d+)s", _service_block(text, "miner-1"))
    assert period is not None, "the miner healthcheck lost its start period"
    assert int(period.group(1)) >= 300

    heartbeat = tmp_path / "heartbeat"
    assert _run_healthcheck(payloads[0], heartbeat) == 1, "a missing heartbeat is unhealthy"

    Heartbeat(heartbeat).beat()
    assert _run_healthcheck(payloads[0], heartbeat) == 0, "a polling miner is healthy"

    stale = time.time() - 301
    os.utime(heartbeat, (stale, stale))
    assert _run_healthcheck(payloads[0], heartbeat) == 1, "a silent loop must go unhealthy"


def _service_names(text: str) -> list[str]:
    """Every service under ``services:``, in file order."""
    lines = text.splitlines()
    start = lines.index("services:")
    names: list[str] = []
    for line in lines[start + 1 :]:
        if line and not line.startswith(" "):
            break
        match = re.fullmatch(r"  ([a-z0-9-]+):", line)
        if match is not None:
            names.append(match.group(1))
    return names


def _anchor_block(text: str, name: str) -> str:
    """The lines of one top-level ``x-`` anchor, from its header to the next key."""
    lines = text.splitlines()
    start = next(index for index, line in enumerate(lines) if line.startswith(f"{name}:"))
    block: list[str] = []
    for line in lines[start + 1 :]:
        if line.strip() and not line.startswith(" "):
            break
        block.append(line)
    return "\n".join(block)


def _limit(block: str, key: str) -> int | None:
    """One ``mem_limit`` (MiB) or ``pids_limit`` (processes) value, or ``None``."""
    match = re.search(rf"^\s+{key}:\s*\"?(\d+)([mg]?)\"?\s*$", block, re.MULTILINE)
    if match is None:
        return None
    value, unit = int(match.group(1)), match.group(2)
    return value * 1024 if unit == "g" else value


def _effective_limit(text: str, name: str, key: str) -> int:
    """A service's cap: its own, or the shared anchor's when it inherits."""
    own = _limit(_service_block(text, name), key)
    if own is not None:
        return own
    anchor = _limit(_anchor_block(text, "x-sccp-service"), key)
    assert anchor is not None, f"the x-sccp-service anchor has no {key}"
    return anchor


def test_every_service_is_bounded_in_memory_and_processes() -> None:
    """A runaway must not take the whole 8 GB guest down with it.

    Fifteen containers share an `e2-standard-2` (docs/operations/RUNBOOK.md) and
    nothing in this file capped one of them. On 2026-12-27 the relay answered 13
    366 requests a minute and the node a proof storm, the guest stopped
    answering ssh, and no single container was to blame: each could grow until
    the host thrashed, and the kernel's OOM killer picks the largest process on
    the box, which here is the node. The caps are backstops sized above what a
    healthy stack uses, so reaching one means a leak or a loop, not a busy epoch.
    """
    text = COMPOSE.read_text(encoding="utf-8")
    names = _service_names(text)
    assert "node" in names and "autoheal" in names, "the compose file lost its services"

    anchor = _anchor_block(text, "x-sccp-service")
    assert (_limit(anchor, "mem_limit") or 0) >= 256, "the anchor caps nothing worth capping"
    assert (_limit(anchor, "pids_limit") or 0) >= 64

    # Everything but the sidecar takes the anchor; a service that left it would
    # silently opt out of both caps.
    for name in names:
        if name == "autoheal":
            assert "<<: *sccp-service" not in _service_block(text, name)
            continue
        assert "<<: *sccp-service" in _service_block(text, name), (
            f"{name} is off the shared anchor, and with it the memory and process caps"
        )

    sidecar = _service_block(text, "autoheal")
    assert (_limit(sidecar, "mem_limit") or 0) >= 64, "autoheal needs its own cap"
    assert (_limit(sidecar, "pids_limit") or 0) >= 32

    # The node holds the chain in memory and replays chain.sqlite into it on
    # start: a cap below 2 GiB turns a busy node into the OOM killer's first
    # pick, and its thread pool plus a healthcheck is more than a few processes.
    assert _effective_limit(text, "node", "mem_limit") >= 2048
    assert _effective_limit(text, "node", "pids_limit") >= 256

    # The traffic generator budgets 256 MiB for each `sccp miner run` seat it
    # starts (`host_capacity`): a seat at or below that is a healthy miner the
    # kernel kills, and `traffic` runs two of them as children.
    for name in ("miner-1", "miner-2", "miner-3", "miner-4", "traffic"):
        assert _effective_limit(text, name, "mem_limit") >= 512, (
            f"{name} is capped below the 256 MiB per-seat budget plus its own work"
        )
