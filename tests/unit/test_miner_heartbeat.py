"""A wedged miner has to be visible from outside the process.

``restart: unless-stopped`` only fires when a process exits, and the miner failure
that costs blocks is the one where it never exits: the poll loop stalls inside an
engine call or a request that never returns, the container stays ``running``, and
no block is announced again. The heartbeat file is the one signal a healthcheck
can read from outside the process.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sccp.miner.heartbeat import Heartbeat


def test_a_beat_creates_the_file_and_its_parent(tmp_path: Path) -> None:
    heartbeat = Heartbeat(tmp_path / "run" / "miner-1")
    assert heartbeat.age() is None, "a file nobody wrote must not look fresh"
    heartbeat.beat()
    assert heartbeat.path.exists()
    assert heartbeat.fresh(5)


def test_a_silent_loop_goes_stale(tmp_path: Path) -> None:
    heartbeat = Heartbeat(tmp_path / "beat")
    heartbeat.beat()
    beat_at = heartbeat.path.stat().st_mtime
    assert heartbeat.fresh(300, now=beat_at + 299)
    assert not heartbeat.fresh(300, now=beat_at + 301)


def test_beat_raises_so_the_cli_can_refuse_at_startup(tmp_path: Path) -> None:
    blocker = tmp_path / "blocked"
    blocker.write_text("a file, not a directory", encoding="utf-8")
    with pytest.raises(OSError):
        Heartbeat(blocker / "beat").beat()


def test_an_unwritable_file_warns_once_and_keeps_the_miner_running(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A full disk is not a reason to stop playing: the healthcheck reports it."""
    blocker = tmp_path / "blocked"
    blocker.write_text("a file, not a directory", encoding="utf-8")
    heartbeat = Heartbeat(blocker / "beat")
    assert heartbeat.beat_or_warn() is False
    assert heartbeat.beat_or_warn() is False
    warnings = capsys.readouterr().err.strip().splitlines()
    assert len(warnings) == 1, "a beating loop would print one line per poll"
    assert "cannot touch" in warnings[0]
