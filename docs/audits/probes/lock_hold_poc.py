"""S-01 probe: does an expensive proof admission hold the node-wide write lock?

The claim under test is narrow and checkable: ``NodeService.announce_proof`` hands
the proof to ``Mempool``, whose admission includes the chess replay, and the
question is whether ``self.write_lock`` is held while that replay runs. If it is,
any other write -- including ``ingest_block`` from a peer -- queues behind client
work.

Run from the repository root:

    python docs/audits/probes/lock_hold_poc.py

Two readings, both from the same script:

* **0.73.0 and earlier** print ``ingest_block raised ... after 1.45s`` (roughly
  ``REPLAY_SECONDS``): the lock was held for the whole replay, which is finding
  S-01 in ``docs/audits/CODE_REVIEW_12_8_26.md`` and Appendix A.3 there.
* **0.74.0 and later** print ``ingest_block raised ... after 0.00s`` and
  ``did NOT wait``: the replay runs outside the lock, and only the snapshot and
  the insert take it. The regression test for that is
  ``tests/unit/test_node_concurrency.py::test_a_proof_replay_does_not_hold_the_write_lock``.

The proof here is deliberately *not* a valid proof: the probe is about where the
lock is taken, not about a verdict. The slow part stands in for the replay (a real
replay of a 256 KiB PGN costs the same wall clock without needing a legal game).
"""

from __future__ import annotations

import contextlib
import sys
import threading
import time
from types import SimpleNamespace

sys.path.insert(0, "tests")

from sccp.chain.mempool import Mempool
from sccp.errors import MempoolError
from support import open_test_node

REPLAY_SECONDS = 1.5

service = open_test_node()
print(f"network={service.params.network_id}")


def slow_check_proof(self: object, proof: object, state: object) -> None:
    """Stand in for the chess replay that admission performs."""
    time.sleep(REPLAY_SECONDS)
    raise MempoolError("stand-in replay verdict")


# ``Mempool`` is a slotted class, so the stand-in is installed on the class. This
# is the expensive half of admission in both versions -- inside ``write_lock`` in
# 0.73.0, outside it in 0.74.0 -- so one probe answers for either.
Mempool._check_proof = slow_check_proof  # type: ignore[method-assign]

started = threading.Event()


def submit_proof() -> None:
    started.set()
    try:
        service.announce_proof(
            SimpleNamespace(
                proof_id="a" * 64,
                game_hash="b" * 64,
                network=service.params.network_id,
                model_dump=lambda **_: {},
            )
        )
    except Exception as exc:
        print(f"  proof rejected after the replay: {type(exc).__name__}")


worker = threading.Thread(target=submit_proof, daemon=True)
worker.start()
started.wait()
time.sleep(0.05)  # let the worker take the lock, if it takes one

t0 = time.monotonic()
try:
    service.ingest_block(SimpleNamespace())
except Exception as exc:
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
with contextlib.suppress(Exception):
    service.ingest_block(SimpleNamespace())
print(f"control: ingest_block returned in {time.monotonic() - t1:.3f}s with the lock free")
