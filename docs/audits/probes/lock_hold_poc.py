"""S-01 PoC: an expensive proof admission holds the node-wide write lock.

The claim under test is narrow and checkable: ``NodeService.announce_proof``
takes ``self.write_lock`` *before* calling ``Mempool.add_proof``, and
``add_proof``'s own docstring says "expensive chess replay therefore happens at
admission". So the lock is held for the duration of a chess replay, and any
other write -- including ``ingest_block`` -- queues behind it.

Run from the repository root:

    python docs/audits/probes/lock_hold_poc.py

The proof here is deliberately *not* a valid proof: the lock is taken before any
validation runs, which is exactly the property being demonstrated. The slow part
stands in for the replay (a real replay of a 256 KiB PGN costs the same wall
clock without needing a legal game).
"""

from __future__ import annotations

import sys
import threading
import time
from types import SimpleNamespace

sys.path.insert(0, "tests")

from support import open_test_node  # noqa: E402

REPLAY_SECONDS = 1.5

service = open_test_node()
print(f"network={service.params.network_id}")

Mempool = type(service.mempool)
real_add_proof = Mempool.add_proof


def slow_add_proof(self: object, proof: object) -> str:
    """Stand in for the chess replay that admission performs under the lock."""
    time.sleep(REPLAY_SECONDS)
    return real_add_proof(self, proof)  # type: ignore[arg-type]


# ``Mempool`` is a slotted class, so the stand-in is installed on the class.
Mempool.add_proof = slow_add_proof  # type: ignore[method-assign]

started = threading.Event()


def submit_proof() -> None:
    started.set()
    try:
        service.announce_proof(SimpleNamespace(network=service.params.network_id))
    except Exception as exc:  # noqa: BLE001 - the failure is expected, the timing is the point
        print(f"  proof rejected after the replay: {type(exc).__name__}")


worker = threading.Thread(target=submit_proof, daemon=True)
worker.start()
started.wait()
time.sleep(0.05)  # let the worker take the lock

t0 = time.monotonic()
try:
    service.ingest_block(SimpleNamespace())
except Exception as exc:  # noqa: BLE001
    waited = time.monotonic() - t0
    print(f"  ingest_block raised {type(exc).__name__} after {waited:.2f}s")
    print(
        f"  write lock held for ~{REPLAY_SECONDS:.2f}s by the proof path"
        if waited > 0.5
        else "  ingest_block did NOT wait: the proof did not hold the lock"
    )
worker.join()

# Control: the same ingest with nothing holding the lock.
t1 = time.monotonic()
try:
    service.ingest_block(SimpleNamespace())
except Exception:  # noqa: BLE001
    pass
print(f"control: ingest_block returned in {time.monotonic() - t1:.3f}s with the lock free")
