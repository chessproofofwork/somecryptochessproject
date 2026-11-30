# Capacity: what a block costs, measured

> Status: measurements, not promises. Run `python scripts/measure_capacity.py`
> to reproduce them. Consensus limits are in [`PROTOCOL.md`](PROTOCOL.md) 12.5;
> this page is what those limits actually buy.

## 1. Where a block's time goes

Two terms matter: the fixed cost of connecting a block (transactions, proofs,
state bookkeeping) and the cost of `state_root`, which is recomputed from every
leaf on each connected block.

| State size | `state_root` rebuild | per leaf |
| --- | --- | --- |
| 1,000 accounts | 12.4 ms | ~12 µs |
| 10,000 accounts | 100.1 ms | ~10 µs |
| 50,000 accounts | 514.7 ms | ~10 µs |

The rebuild is linear in the ledger's size and is paid by **every** block, so it
is the first thing that will bind as the account count grows: at 50,000 accounts
a node spends half a second per block rebuilding a root it could have updated.
The fix is an incremental tree (keep the leaves and the internal nodes across
`State.copy()`, and route mutations through the methods that own them), not a
bigger timeout. Until then `connect_block` computes the root **once** per block
instead of once for the comparison and again for the failure message.

Connecting the shipped testnet bootstrap -- nineteen real blocks carrying
funding, registration, availability and reveal transactions, no proofs:

| Measure | Value |
| --- | --- |
| Block size | 951 B – 45,092 B |
| `connect_block` median | 0.63 ms |
| `connect_block` max | 3.48 ms |
| Headroom to `max_block_bytes` (1 MiB) | 23× the largest bootstrap block |

## 2. Where a proof's time goes

Verifying one win proof (two hybrid signatures over the certificate, the
beacon-selected opening, a full PGN replay and the result commitment) costs tens
of milliseconds in the unit suite (`pytest tests/unit/test_verification.py
--durations`); at the mainnet ceiling of `k_max = 10` that is a few hundred
milliseconds of CPU per block, against a 600 s target block interval. Proofs are
not the binding term.

## 3. What bounds `k`

`max_block_bytes` (1 MiB on every shipped network) bounds `k` in practice, not
the reverse. A proof's size is dominated by its PGN: an ordinary 400-ply game is
a few kilobytes, while the model accepts up to `max_pgn_bytes = 262,144` -- 26×
a long game. Ten such proofs would exceed a 1 MiB block, so the parameter to
revisit before anyone raises `k` is **`max_pgn_bytes`**, not `k_max`.

That is why `MAINNET.k_max` is left at 10 in this pass: the measurement does not
justify a cap, and capping `k` would remove the retarget's only lever for a
chain that is producing blocks too slowly. The recorded numbers are the input to
the next decision:

| Parameter | Value | Why it is not the cap |
| --- | --- | --- |
| `MAINNET.k_max` | 10 | 10 × a normal proof is ~300 KB and a few hundred ms; inside both limits |
| `max_block_bytes` | 1,048,576 | 23× the largest bootstrap block; the real per-block ceiling |
| `max_pgn_bytes` | 262,144 | the one limit that can make a *single* proof dominate a block |

## 4. What is not measured yet

* **A block at the `k` ceiling.** The bootstrap chain carries no proofs, and the
  test suite verifies proofs one at a time. Building a synthetic block with ten
  maximum-size proofs is the next measurement, and would settle `max_pgn_bytes`.
* **Sustained throughput.** These are single-block costs on one machine, not a
  soak test. The 30-day testnet run in [`IMPLEMENTATION_PLAN.md`](IMPLEMENTATION_PLAN.md)
  2.1 is where the real numbers come from.
* **Memory and disk.** SQLite snapshot growth and the per-block mempool scan are
  cheap at testnet size and unmeasured at mainnet size.
