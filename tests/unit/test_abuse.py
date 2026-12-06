"""The per-client request guard: token budget, pruning and thread safety."""

from __future__ import annotations

import threading

import pytest

from sccp.errors import RateLimitError
from sccp.node.abuse import RequestGuard


def test_take_spends_the_burst_then_limits() -> None:
    guard = RequestGuard(rate=1.0, burst=2)
    guard.take("peer", now=1_000)
    guard.take("peer", now=1_000)
    with pytest.raises(RateLimitError):
        guard.take("peer", now=1_000)


def test_an_unlimited_guard_never_raises() -> None:
    guard = RequestGuard(rate=0.0, burst=0)
    for _ in range(1_000):
        guard.take("peer", now=1_000)


def test_take_is_serialised_so_concurrent_callers_cannot_double_spend() -> None:
    """A shared bucket must hand out exactly ``burst`` tokens under contention (L-06)."""
    guard = RequestGuard(rate=0.001, burst=5)
    successes = 0
    tally = threading.Lock()
    barrier = threading.Barrier(40)

    def worker() -> None:
        nonlocal successes
        barrier.wait()
        try:
            guard.take("shared", now=1_000)
        except RateLimitError:
            return
        with tally:
            successes += 1

    threads = [threading.Thread(target=worker) for _ in range(40)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert successes == 5


def test_prune_survives_concurrent_distinct_clients() -> None:
    """``_prune`` editing the table while other callers insert must not raise (L-06)."""
    guard = RequestGuard(rate=1.0, burst=10, max_clients=8)
    errors: list[Exception] = []
    errors_lock = threading.Lock()
    barrier = threading.Barrier(60)

    def worker(index: int) -> None:
        barrier.wait()
        try:
            guard.take(f"client-{index}", now=1_000)
        except RateLimitError:
            return
        except Exception as exc:  # any escape past the guard is the regression
            with errors_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(60)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(guard.buckets) <= 8
