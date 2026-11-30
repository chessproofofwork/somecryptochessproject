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
import time
from pathlib import Path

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


def _populated_state(accounts: int) -> State:
    """A state with ``accounts`` funded accounts and one proof-free history."""
    params = _devnet_with_drand_off()
    from sccp.chain.genesis import build_genesis

    _, state = build_genesis(params, timestamp=1_700_000_000)
    for index in range(accounts):
        state.credit_coinbase(f"nobody{index:08d}", 1_000, 1)
    return state


def measure_state_root(sizes: tuple[int, ...] = (1_000, 10_000, 50_000)) -> None:
    print("state_root rebuild (one call per connected block)")
    for size in sizes:
        state = _populated_state(size)
        runs = []
        for _ in range(5):
            start = time.perf_counter()
            state.state_root()
            runs.append(time.perf_counter() - start)
        print(f"  {size:>7} accounts: {statistics.median(runs) * 1e3:8.2f} ms")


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
