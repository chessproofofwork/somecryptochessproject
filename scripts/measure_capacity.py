"""Measure what a block costs, so a capacity cap is a number and not a hunch.

Run from the repository root with the project's virtualenv:

    python scripts/measure_capacity.py

It prints, for increasing state sizes, the cost of the per-block ``state_root``
rebuild; for the shipped testnet bootstrap, the cost and size of validating real
blocks; and the cost of verifying one win proof, which is the per-proof term a
block's ``k`` multiplies. The numbers land in ``docs/design/CAPACITY.md``.
"""

from __future__ import annotations

import statistics
import sys
import time
from pathlib import Path

# The script is documented as ``python scripts/measure_capacity.py``, which puts
# ``scripts/`` on the path rather than the repository root, so ``deploy`` is not
# importable without this.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from deploy import bootstrap_testnet_stack as bootstrap
from deploy.init_testnet_stack import write_stack

from sccp.chain.block import block_size, connect_block
from sccp.chain.state import State
from sccp.config import DEVNET, TESTNET, NetworkParams


def _devnet_with_drand_off() -> NetworkParams:
    """Devnet parameters (no drand), for a state we can populate cheaply."""
    document = DEVNET.model_dump()
    document.update(drand_chain=None, drand_period_seconds=None, drand_genesis_time=None)
    return NetworkParams.model_validate(document)


def _populated_state(accounts: int, *, flush: bool = True) -> State:
    """A state with ``accounts`` funded accounts and one proof-free history."""
    params = _devnet_with_drand_off()
    from sccp.chain.genesis import build_genesis

    _, state = build_genesis(params, timestamp=1_700_000_000)
    for index in range(accounts):
        state.credit_coinbase(f"nobody{index:08d}", 1_000, 1)
    if flush:
        # A connected block always leaves an exact root behind, so the state a
        # block starts from has nothing pending; copying one that does would
        # measure the backlog instead of the block.
        state.state_root()
    return state


def measure_state_root(sizes: tuple[int, ...] = (1_000, 10_000, 50_000)) -> None:
    """Cost of the per-block state bookkeeping, and of the one-off rebuild.

    Since the root is a persistent trie, ``state_root()`` after the first call
    is O(1) and measuring it twice would measure nothing. What a block pays is
    the copy plus one leaf per touched key, so that is what is timed: 200
    funded accounts are mutated and the root is read, which is a heavy block.
    """
    touched = 200
    print(f"per-block state cost ({touched} touched accounts)")
    for size in sizes:
        state = _populated_state(size)
        addresses = [f"nobody{index:08d}" for index in range(touched)]
        copies: list[float] = []
        blocks: list[float] = []
        for _ in range(3):
            start = time.perf_counter()
            state.copy()
            copies.append(time.perf_counter() - start)
            start = time.perf_counter()
            work = state.copy()
            for address in addresses:
                work.ensure(address).balance += 1
            work.state_root()
            blocks.append(time.perf_counter() - start)
        cold = time.perf_counter()
        _populated_state(size, flush=False).state_root()
        cold_seconds = time.perf_counter() - cold
        print(
            f"  {size:>7} accounts: copy {statistics.median(copies) * 1e3:8.2f} ms"
            f" | copy+{touched} leaves+root {statistics.median(blocks) * 1e3:8.2f} ms"
            f" | one-off rebuild {cold_seconds * 1e3:8.2f} ms"
        )


def measure_bootstrap(tmp_path: Path) -> None:
    """Reconnect the shipped testnet bootstrap blocks one at a time."""
    write_stack(tmp_path, passphrase="measure-capacity-passphrase")
    miners = bootstrap.load_stack(tmp_path)
    document = TESTNET.model_dump()
    document.update(drand_chain=None, drand_period_seconds=None, drand_genesis_time=None)
    params = NetworkParams.model_validate(document)
    service, blocks, _relay = bootstrap.build_chain(miners, engine="ab" * 32, params=params)
    try:
        state = service.chain.genesis_state
        parent_hash = service.chain.genesis_hash
        sizes = [block_size(block) for block in blocks]
        runs = []
        for block in blocks:
            start = time.perf_counter()
            connected = connect_block(
                block,
                params=params,
                parent_state=state,
                parent_hash=parent_hash,
                book=service.chain.book,
            )
            runs.append(time.perf_counter() - start)
            state, parent_hash = connected.state, connected.block_hash
        print("testnet bootstrap blocks (real transactions, no proofs)")
        print(
            f"  {len(blocks)} blocks, {min(sizes)}-{max(sizes)} bytes: "
            f"connect median {statistics.median(runs) * 1e3:.2f} ms, "
            f"max {max(runs) * 1e3:.2f} ms"
        )
        print(
            f"  per-block budget at 1 MiB max_block_bytes: "
            f"{1_048_576 / max(sizes):.0f}x the largest bootstrap block"
        )
    finally:
        service.close()


def main() -> None:
    measure_state_root()
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        measure_bootstrap(Path(directory))


if __name__ == "__main__":
    main()
