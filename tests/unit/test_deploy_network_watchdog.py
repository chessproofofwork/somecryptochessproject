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
# IPv4 address, and (when told to) flap it. `FAKE_REPAIR` makes the address
# appear once `networkctl` has been called, which is the recovering case.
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
        if [ "${FAKE_REPAIR:-0}" = 1 ]; then : >"$FAKE_RECOVERED"; fi
        exit 0
        """
    ),
    "systemctl": textwrap.dedent(
        """\
        #!/bin/sh
        printf 'systemctl %s\\n' "$*" >>"$FAKE_LOG"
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
    repair: bool = False,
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
    env = {
        **os.environ,
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "FAKE_LOG": str(calls),
        "FAKE_ADDR": "1" if addr else "0",
        "FAKE_PROBE": "1" if probe else "0",
        "FAKE_REPAIR": "1" if repair else "0",
        "FAKE_RECOVERED": str(tmp_path / "recovered"),
        "SCCP_WATCHDOG_IFACE": "ens4",
        "SCCP_WATCHDOG_STATE_DIR": str(tmp_path / "state"),
        "SCCP_WATCHDOG_SETTLE": "0",
        "SCCP_WATCHDOG_TIMEOUT": "1",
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


def test_a_dead_link_escalates_one_rung_per_tick(tmp_path: Path) -> None:
    """reconfigure, then a link flap, then a networkd restart."""
    code, calls, output = run_watchdog(tmp_path, addr=False, probe=False)
    assert code == 1
    assert "networkctl reconfigure ens4" in calls
    assert "rung 1" in output

    code, calls, output = run_watchdog(tmp_path, addr=False, probe=False)
    assert code == 1
    assert "ip link set dev ens4 down" in calls
    assert "ip link set dev ens4 up" in calls
    assert "rung 2" in output

    code, calls, output = run_watchdog(tmp_path, addr=False, probe=False)
    assert code == 1
    assert "systemctl restart systemd-networkd.service" in calls
    assert "rung 3" in output

    # A host that is genuinely cut off keeps trying the cheap rung instead of
    # restarting networkd every minute forever.
    code, calls, output = run_watchdog(tmp_path, addr=False, probe=False)
    assert code == 1
    assert "networkctl reconfigure ens4" in calls
    assert "systemctl restart" not in "\n".join(calls)


def test_a_repair_that_works_clears_the_failure_counter(tmp_path: Path) -> None:
    """The address coming back on the first rung ends the incident."""
    code, calls, output = run_watchdog(tmp_path, addr=False, probe=True, repair=True)

    assert code == 0
    assert "networkctl reconfigure ens4" in calls
    assert "recovered" in output
    assert not (tmp_path / "state" / "failures").exists()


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
    assert "OnUnitActiveSec=60s" in timer
    assert "WantedBy=timers.target" in timer
    assert "/usr/local/sbin/sccp-network-watchdog" in installer
    assert "sccp-network-watchdog.timer" in installer


def test_the_deploy_workflow_installs_the_watchdog() -> None:
    """A rebuilt VM must get the timer back without anyone remembering."""
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "deploy/host/install-network-watchdog.sh" in text
    assert "sudo -n bash /tmp/sccp-host/install-network-watchdog.sh" in text
