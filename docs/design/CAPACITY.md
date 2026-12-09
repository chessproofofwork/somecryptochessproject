# Capacity: what a block costs, measured

> Status: measurements, not promises. Run `python scripts/measure_capacity.py`
> to reproduce them. Consensus limits are in [`PROTOCOL.md`](PROTOCOL.md) 12.5;
> this page is what those limits actually buy.

## 1. Where a block's time goes

Two terms matter: the fixed cost of connecting a block (transactions, proofs,
state bookkeeping) and the cost of `state_root`. The root is a persistent radix
trie (`chain/state_tree.py`), so a connected block re-serialises one leaf per
*changed* key and re-hashes only the branches on those paths, and `State.copy()`
shares the tree instead of rebuilding it.

| State size | `copy()` | copy + 200 leaves + root |
| --- | --- | --- |
| 1,000 accounts | 0.7 ms | 7.3 ms |
| 10,000 accounts | 6.6 ms | 13.7 ms |
| 50,000 accounts | 128.7 ms | 140.2 ms |

The difference between the two columns is the root itself: ~7 ms of leaf
serialisation and path hashing for a 200-account block, and it does not grow with
the ledger (18 branch hashes per touched key at 50,000 leaves).

Before 0.53.0 the root was a flat sort-and-fold over every leaf: 514.7 ms at
50,000 accounts, re-serialising ~2.8 KB of public key per account on every block,
and `State.copy()` was a full snapshot round-trip costing another ~290 ms.

The binding term is now the copy, which is still linear in the account count and
is the next thing to make incremental -- a block that copies 50,000 accounts to
change three of them is doing 129 ms of work to protect a parent state no fork
will ever ask for. A journal (apply to the parent, record undo entries, roll back
on failure) or copy-on-write accounts would remove it; neither is in this pass,
and `measure_capacity.py` prints the number to watch.

`state_root` also has to stay *correct* against a cold rebuild, not just fast.
Every mutation of a committed leaf records its key in `State._dirty`, and
`state_root` additionally compares the leaf count against the registries, so a
leaf added behind the dirty set rebuilds instead of committing a stale root.
`tests/unit/test_chain_state.py` asserts the equality with a from-scratch tree
after each kind of mutation.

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
* **A hash-based third signature leg (SLH-DSA, FIPS 205).** Every number in this
  page is for `0x01` (Ed25519 + ML-DSA-65). The leg `THREAT_MODEL.md` §6 defers is
  10³–10⁴× the verification cost of an Ed25519 signature by published estimates and
  **unmeasured here**: no vetted Python implementation is installed, and
  hand-rolling FIPS 205 is refused (`POST_QUANTUM_REVIEW_12_9_26.md` §4). Step 1 of
  [`PQ_MIGRATION.md`](PQ_MIGRATION.md) is a throwaway benchmark -- one
  SLH-DSA-128s verification over a 1 MiB block's worth of signatures against the
  same block's worth of `0x01` hybrids -- and its result belongs here, because it
  is what would settle `k`, the size caps and the fee floor for a chain that
  accepts `0x02`. The benchmark is now runnable without touching this tree's
  dependencies: `pyca/cryptography` PR #16141 (open, 2026-12-06) exposes exactly
  the SHA2-128s parameter set `0x02` encodes, so a scratch virtualenv built from
  that branch is enough to produce the number.
