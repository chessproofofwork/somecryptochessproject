"""A file a healthcheck can read to tell a wedged miner from a quiet one.

``restart: unless-stopped`` only reacts to a process exiting, and the failure
that costs blocks is the other kind: the poll loop stops making progress — a hung
engine, a request that never returns — while the process stays up and looks
healthy from outside. ``sccp miner run --heartbeat-file`` touches this file after
every poll, and ``docker-compose.yml`` gives each miner a healthcheck that reads
its mtime. A stale file makes the container ``unhealthy``, which is what the
deployment's ``autoheal`` sidecar restarts.

The window is deliberately much longer than a poll, a move or a quiet epoch: the
loop ticks whether or not this miner has a game to play, so a stale heartbeat
means the loop itself stopped, not that the chain is slow.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

DEFAULT_HEARTBEAT = Path(os.environ.get("SCCP_MINER_HEARTBEAT", "/tmp/sccp-miner-heartbeat"))
"""Where the deployment's miners keep it, and what their healthcheck reads.

``SCCP_MINER_HEARTBEAT`` moves it, which is how a test runs the compose
healthcheck against a temporary file instead of the real one. The deployment
passes ``--heartbeat-file`` explicitly, so the writer and the reader cannot drift.
"""


class Heartbeat:
    """Touch a file after every poll, and answer whether it is still fresh."""

    def __init__(self, path: Path | str = DEFAULT_HEARTBEAT) -> None:
        self.path = Path(path)
        self._warned = False

    def beat(self) -> None:
        """Record a completed poll.

        Creates the parent directory, so a path in a fresh container works on the
        first beat. Raises ``OSError`` rather than swallowing it: a heartbeat
        nobody can write is a healthcheck that can only ever fail, and the caller
        is about to start a long-running loop.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch()

    def beat_or_warn(self) -> bool:
        """``beat`` for a loop that must keep mining if the file cannot be written.

        Warns once per process: a full disk would otherwise print a line per poll
        forever. The heartbeat is an operational signal, not part of consensus, so
        a miner keeps playing; the healthcheck will go stale and restart it, which
        is the loud failure this exists to produce.
        """
        try:
            self.beat()
        except OSError as error:
            if not self._warned:
                print(f"heartbeat: cannot touch {self.path}: {error}", file=sys.stderr)
                self._warned = True
            return False
        return True

    def age(self, *, now: float | None = None) -> float | None:
        """Seconds since the last beat, or ``None`` when the file does not exist."""
        try:
            stamp = self.path.stat().st_mtime
        except FileNotFoundError:
            return None
        return (time.time() if now is None else now) - stamp

    def fresh(self, seconds: float, *, now: float | None = None) -> bool:
        """Whether the last beat is within ``seconds``; a missing file is stale."""
        age = self.age(now=now)
        return age is not None and age <= seconds
