"""The guest network watchdog: the repair ladder and the wiring around it.

The failure these pin is the 2026-11-24 outage: systemd-networkd accepts a DHCP
lease, fails to apply it, logs `Failed` and stops retrying. Nothing on the host
notices, so the instance stays `RUNNING` with a dead NIC until someone resets it.

`deploy/host/network-watchdog.sh` runs on a timer and probes the metadata server.
These tests run it against stubs for `ip`, `networkctl`, `systemctl`, `curl` and
`logger`, so every rung is exercised without touching the machine running the
tests.
"""

from __future__ import annotations

import os
import subprocess
import textwrap
from pathlib import Path
from typing import Final

import pytest

ROOT: Final = Path(__file__).resolve().parents[2]
HOST_DIR: Final = ROOT / "deploy" / "host"
SCRIPT: Final = HOST_DIR / "network-watchdog.sh"
INSTALLER: Final = HOST_DIR / "install-network-watchdog.sh"
SERVICE: Final = HOST_DIR / "sccp-network-watchdog.service"
TIMER: Final = HOST_DIR / "sccp-network-watchdog.timer"
WORKFLOW: Final = ROOT / ".github" / "workflows" / "deploy-testnet-miners.yml"

# `ip` answers the two questions the script asks it: does the link still hold an
# IPv4 address, and (when told to) flap it. `FAKE_REPAIR` names the command whose
# success makes the address come back, which is how a rung that repairs the link
# is told apart from one that does not.
_STUBS: Final[dict[str, str]] = {
    "ip": textwrap.dedent(
        """\
        #!/bin/sh
        printf 'ip %s\\n' "$*" >>"$FAKE_LOG"
        case " $* " in
          *" addr "*)
            if [ "${FAKE_ADDR:-1}" = 1 ] || [ -e "$FAKE_RECOVERED" ]; then
              echo "2: ens4    inet 10.20.0.2/32 brd 10.20.0.2 scope global ens4"
            fi
            ;;
        esac
        exit 0
        """
    ),
    "networkctl": textwrap.dedent(
        """\
        #!/bin/sh
        printf 'networkctl %s\\n' "$*" >>"$FAKE_LOG"
        if [ "${FAKE_REPAIR:-}" = networkctl ]; then : >"$FAKE_RECOVERED"; fi
        exit 0
        """
    ),
    "systemctl": textwrap.dedent(
        """\
        #!/bin/sh
        printf 'systemctl %s\\n' "$*" >>"$FAKE_LOG"
        if [ "${FAKE_REPAIR:-}" = systemctl ]; then : >"$FAKE_RECOVERED"; fi
        exit 0
        """
    ),
    "curl": textwrap.dedent(
        """\
        #!/bin/sh
        printf 'curl %s\\n' "$*" >>"$FAKE_LOG"
        [ "${FAKE_PROBE:-1}" = 1 ]
        """
    ),
    "logger": textwrap.dedent(
        """\
        #!/bin/sh
        printf 'logger %s\\n' "$*" >>"$FAKE_LOG"
        exit 0
        """
    ),
}


def run_watchdog(
    tmp_path: Path,
    *,
    addr: bool,
    probe: bool,
    repair: str = "",
    boot_grace: int = 0,
    uptime: str = "999999.00 999999.00",
) -> tuple[int, list[str], str]:
    """Run one timer tick against the stubs; return (exit, calls, output)."""
    stubs = tmp_path / "bin"
    stubs.mkdir(exist_ok=True)
    for name, body in _STUBS.items():
        path = stubs / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)

    calls = tmp_path / "calls.log"
    # Each tick gets its own record: the failure counter persists, the log does
    # not, so an assertion is about this run and not the one before it.
    calls.write_text("", encoding="utf-8")
    sysfs = tmp_path / "sysfs"
    sysfs.mkdir(exist_ok=True)
    (sysfs / "ens4").touch()
    boot_clock = tmp_path / "uptime"
    boot_clock.write_text(f"{uptime}\n", encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "FAKE_LOG": str(calls),
        "FAKE_ADDR": "1" if addr else "0",
        "FAKE_PROBE": "1" if probe else "0",
        "FAKE_REPAIR": repair,
        "FAKE_RECOVERED": str(tmp_path / "recovered"),
        "SCCP_WATCHDOG_IFACE": "ens4",
        "SCCP_WATCHDOG_STATE_DIR": str(tmp_path / "state"),
        "SCCP_WATCHDOG_SETTLE": "0",
        "SCCP_WATCHDOG_TIMEOUT": "1",
        "SCCP_WATCHDOG_BOOT_GRACE": str(boot_grace),
        "SCCP_WATCHDOG_UPTIME": str(boot_clock),
        "SCCP_WATCHDOG_SYSFS": str(sysfs),
    }
    completed = subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode in (0, 1), completed.stderr
    return (
        completed.returncode,
        [line for line in calls.read_text(encoding="utf-8").splitlines() if line],
        completed.stdout,
    )


def test_a_healthy_link_is_left_alone(tmp_path: Path) -> None:
    """A passing probe touches nothing, so a normal migration is a no-op."""
    code, calls, _ = run_watchdog(tmp_path, addr=True, probe=True)

    assert code == 0
    assert not [call for call in calls if call.startswith(("networkctl", "systemctl"))]
    assert "ip link" not in "\n".join(calls)
    assert not (tmp_path / "state" / "failures").exists()


def test_a_dead_link_walks_every_rung_in_one_tick(tmp_path: Path) -> None:
    """reconfigure, then a link flap, then a networkd restart -- all in one run.

    Recovery used to need three ticks, one rung each. A tick has to be able to
    finish the job on its own: on 2026-12-21 the last tick was at 00:45:35 and no
    tick came after it, so no rung ran at all.
    """
    code, calls, output = run_watchdog(tmp_path, addr=False, probe=False)

    assert code == 1
    assert "networkctl reconfigure ens4" in calls
    assert "ip link set dev ens4 down" in calls
    assert "ip link set dev ens4 up" in calls
    assert "systemctl restart systemd-networkd.service" in calls
    assert "rung 1" in output and "rung 2" in output and "rung 3" in output
    assert "still unreachable after every rung" in output
    assert "recovered" not in output
    # The counter survives for the journal trail; the link is still down.
    assert (tmp_path / "state" / "failures").read_text(encoding="utf-8").strip() == "1"


def test_a_link_that_only_comes_back_after_the_restart_recovers_in_that_tick(
    tmp_path: Path,
) -> None:
    """The `Failed` case: only rung 3 clears it, so the ladder must reach it.

    On systemd 252 `networkctl reconfigure` and a link flap are no-ops on a link
    that has logged `Failed`, so the daemon restart is the one rung that repairs
    this outage and it has to happen inside the same tick.
    """
    code, calls, output = run_watchdog(tmp_path, addr=False, probe=True, repair="systemctl")

    assert code == 0
    assert "systemctl restart systemd-networkd.service" in calls
    assert "recovered on rung 3" in output
    assert not (tmp_path / "state" / "failures").exists()


def test_a_repair_that_works_ends_the_tick_without_the_heavier_rungs(
    tmp_path: Path,
) -> None:
    """A link the cheap rung fixes is not flapped and networkd is not restarted."""
    code, calls, output = run_watchdog(tmp_path, addr=False, probe=True, repair="networkctl")

    assert code == 0
    assert "networkctl reconfigure ens4" in calls
    assert "recovered on rung 1" in output
    assert "ip link" not in "\n".join(calls)
    assert "systemctl restart" not in "\n".join(calls)
    assert not (tmp_path / "state" / "failures").exists()


def test_a_machine_seconds_past_boot_is_not_treated_as_an_outage(
    tmp_path: Path,
) -> None:
    """A calendar tick lands wherever the minute falls, including mid-DHCP.

    The boot grace used to be the timer's `OnBootSec=90s`; with a wall-clock
    schedule it belongs in the script, or the first tick of every boot would
    restart a DHCP client that is mid-request.
    """
    code, calls, output = run_watchdog(
        tmp_path, addr=False, probe=False, boot_grace=90, uptime="34.51 12.00"
    )

    assert code == 0
    assert not [call for call in calls if call.startswith(("networkctl", "systemctl"))]
    assert "ip link" not in "\n".join(calls)
    assert not (tmp_path / "state" / "failures").exists()
    assert output == ""

    # Past the grace the same link is an outage and the ladder runs.
    code, calls, output = run_watchdog(
        tmp_path, addr=False, probe=False, boot_grace=90, uptime="95.00 12.00"
    )
    assert code == 1
    assert "rung 1" in output


def test_the_probe_is_the_metadata_server_not_dns(tmp_path: Path) -> None:
    """No DNS, no off-host dependency: the DHCP server is the liveness target."""
    text = SCRIPT.read_text(encoding="utf-8")
    assert "169.254.169.254" in text
    assert "Metadata-Flavor: Google" in text

    _, calls, _ = run_watchdog(tmp_path, addr=True, probe=True)
    assert calls[0].startswith("ip ")


@pytest.mark.parametrize("script", [SCRIPT, INSTALLER])
def test_the_shell_scripts_parse(script: Path) -> None:
    subprocess.run(["bash", "-n", str(script)], check=True)


def test_the_timer_runs_the_installed_script() -> None:
    """The three files have to agree, or the timer silently does nothing."""
    service = SERVICE.read_text(encoding="utf-8")
    timer = TIMER.read_text(encoding="utf-8")
    installer = INSTALLER.read_text(encoding="utf-8")

    assert "ExecStart=/usr/local/sbin/sccp-network-watchdog" in service
    assert "TimeoutStartSec=" in service
    assert "Unit=sccp-network-watchdog.service" in timer
    assert "OnCalendar=" in timer
    assert "WantedBy=timers.target" in timer
    assert "/usr/local/sbin/sccp-network-watchdog" in installer
    assert "sccp-network-watchdog.timer" in installer


def _directives(unit: str) -> list[str]:
    """Unit-file settings without the comments that explain them."""
    return [
        line.strip()
        for line in unit.splitlines()
        if line.strip() and not line.lstrip().startswith(("#", ";"))
    ]


def test_the_tick_is_kept_by_the_clock_not_by_the_last_run() -> None:
    """`OnUnitActiveSec=` re-arms only when the triggered unit finishes.

    `timer_trigger_notify()` calls `timer_enter_waiting()` when the triggered unit
    reaches inactive or failed, and that is the only place the next elapse of a
    relative timer is computed -- the elapse is state re-derived from the previous
    run. On 2026-12-21 that stopped: 8,239 clean ticks at a 65 s cadence, the last
    one at 00:45:35, and then none for the 2,310 s of guest monotonic time that
    followed while journald was still writing. A calendar elapse comes from the
    clock and exists whatever the previous run's unit did.
    """
    directives = _directives(TIMER.read_text(encoding="utf-8"))

    assert "OnCalendar=*-*-* *:*:00" in directives
    assert not [line for line in directives if line.startswith("OnUnitActiveSec=")]


def test_the_tick_does_not_wait_for_networkd_to_start() -> None:
    """A watchdog that queues behind the daemon it watches is not one.

    `Wants=systemd-networkd.service` pulled networkd into the tick's transaction,
    and `After=` then held the tick behind networkd's start job. Rung 3 already
    restarts networkd when that is what the link needs.
    """
    directives = _directives(SERVICE.read_text(encoding="utf-8"))

    assert "After=systemd-networkd.service" in directives
    assert "Wants=systemd-networkd.service" not in directives


def test_the_installer_restarts_the_timer_so_a_new_schedule_takes() -> None:
    """`enable --now` on a running timer is a no-op: it keeps its old elapse."""
    installer = INSTALLER.read_text(encoding="utf-8")

    assert "systemctl enable sccp-network-watchdog.timer" in installer
    assert "systemctl restart sccp-network-watchdog.timer" in installer


def test_the_deploy_workflow_installs_the_watchdog() -> None:
    """A rebuilt VM must get the timer back without anyone remembering."""
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "deploy/host/install-network-watchdog.sh" in text
    assert "sudo -n bash /tmp/sccp-host/install-network-watchdog.sh" in text
