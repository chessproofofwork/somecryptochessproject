"""How the node builds its HTTP server and how that server stops.

``uvicorn`` owns both, and one of its defaults is wrong for a supervised node:
``Server.capture_signals`` runs the graceful shutdown and then re-raises the
signal it handled, which ends the interpreter inside ``server.run()``. The
supervisor's teardown never runs, so the tip snapshot and the storage release
happen only if the app's lifespan did them -- and on a container stop that is
the difference between the next start replaying the chain and not.

This module is the seam between the process runtime (:mod:`sccp.node.run`) and
uvicorn's own policy, so the workaround is one object with its own tests rather
than a class defined inside a function. ``uvicorn`` is imported inside
:func:`signal_safe_server` so the commands that never serve HTTP -- a keygen, a
wallet transfer -- do not pay for the import.
"""

from __future__ import annotations

import contextlib
import signal
import threading
from collections.abc import Iterator
from typing import Any

SHUTDOWN_TIMEOUT_SECONDS = 5
"""How long uvicorn keeps the socket open draining connections after a stop.

Unbounded by default, which means a client that opened a connection and stopped
reading -- a relay mid-retry, a peer on a stalled TCP window -- keeps the process
alive until its supervisor kills it. A container supervisor reads that as the
node refusing to stop and force-kills it, so every restart spends the whole grace
period in a state that serves nothing: with the timeout the restart is bounded
and the time goes to serving again instead.
"""


def signal_safe_server(config: Any) -> Any:
    """Build the uvicorn server that :meth:`NodeRuntime.serve` serves with.

    ``uvicorn.Server.capture_signals`` runs the graceful shutdown and then
    re-raises the signal it handled with the original handler restored, so the
    interpreter dies inside ``server.run()`` and ``serve``'s ``finally`` never
    runs: no worker joins, no ``Storage.close``, no tip snapshot. ``docker stop``
    and a supervisor's restart are both SIGTERM -- exactly the path where the tip
    snapshot decides whether the next start replays the whole chain -- so the
    runtime installs uvicorn's own handler (same flag, same double-Ctrl-C escape)
    itself and lets the shutdown return, so a signalled node still leaves its
    tip on disk.
    """
    import uvicorn

    class Server(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self) -> Iterator[None]:
            # uvicorn's ``capture_signals`` without the ``raise_signal`` it does
            # after restoring the handlers.
            if threading.current_thread() is not threading.main_thread():
                yield
                return
            handlers = {
                signum: signal.signal(signum, self.handle_exit)
                for signum in (signal.SIGINT, signal.SIGTERM)
            }
            try:
                yield
            finally:
                for signum, handler in handlers.items():
                    signal.signal(signum, handler)

    return Server(config)


__all__ = ["SHUTDOWN_TIMEOUT_SECONDS", "signal_safe_server"]
