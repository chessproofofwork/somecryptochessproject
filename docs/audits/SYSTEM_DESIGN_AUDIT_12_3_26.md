# System design review — 2026-12-03 (layering, concurrency, storage, capacity)

| | |
| --- | --- |
| **Reviewer** | Cline (AI-assisted review), steered and spot-checked by the project owner |
| **Date** | 2026-12-03 |
| **Target** | commit `a5776d1` (branch `audit-12-3-26`, version `0.59.0`) |
| **Scope** | The *shape* of `src/sccp` rather than its rules: the package graph and dependency direction (101 modules, 42,506 lines), the concurrency model (one uvicorn process, three daemon threads, four locks), the persistence layer (`chain/storage.py` and what `Chain` keeps in memory), and the capacity assumptions in `docs/design/CAPACITY.md` and `IMPLEMENTATION_PLAN.md` where they meet the code |
| **Out of scope** | Consensus arithmetic and its proofs (covered by `CODE_REVIEW_12_3_26.md`), chess/engine correctness, tokenomics, `src/web/**`, `deploy/**`, `contracts/**`, the ETH bridge's receipt verification internals, and the wire format (`PROTOCOL.md`) except where the code contradicts it |
| **Method** | Whole-repository import-graph extraction from the AST (cycles, fan-in, package edges), then a read of every module that owns state or a thread; timed and memory measurements of the retained-state cost with the real `State`/`Account` classes; a reproduction of the store's transaction semantics under `isolation_level=None`; a proof-of-concept for the torn-tip startup path; plus the full suite, `ruff` and `mypy` |
| **Baseline** | `ruff check src tests` -> `All checks passed!`; `mypy src` -> `Success: no issues found in 101 source files`; `pytest -q` -> **1,768 tests, 0 failures, 0 errors, 0 skips, exit 0**. Green before and after this review: none of the findings below is a test failure, which is what makes them design findings rather than bugs. |

The previous two audits in this directory asked whether particular rules were
*implemented correctly*. This one asks whether the pieces are put together in a
way that can survive the system's own success, and the answer is mostly yes with
three structural exceptions.

The good part is real and unusual: there is exactly one verification path for a
win proof (`protocol/verification.py:verify_win_proof`) and the chain, the
mempool and the offline CLI all call it; serialisation is canonical with a
single domain table mirrored into the browser (`src/web/src/lib/canonical.ts`);
fork choice is by earned work with a deterministic tie-break; the trie keeps a
dirty set *and* cross-checks itself against a cold rebuild; the store replays
blocks through the same validation a node uses instead of trusting what it
wrote. Those choices are why the bug-level audits keep finding small, local
defects rather than architectural ones.

The three structural exceptions are all about *size over time*, which no unit
test can see:

* **`Chain` keeps one full `State` per block, forever** (D-01). At 50,000
  accounts that is ~20 MiB per block; at mainnet's 600-second block time it is
  ~2.8 GiB per day of chain, ~1 TiB per year, with no pruning path. Blocks are
  *time*-cheap (~93 ms each) and *memory*-existential.
* **Nothing in the repository ever sends a gossip envelope** (D-03). The node
  verifies, applies and *plans* a fanout, then hands the plan to whichever client
  called `POST /v1/gossip`, which drops it. The network is pull-only in practice
  while the code and docs describe a push mesh.
* **The store is not transactional** (D-02). `isolation_level=None` plus
  `with self._connection:` is autocommit, so a crash between `save_block`'s two
  commits leaves a database whose tip disagrees with its blocks, and
  `restore_chain` treats that as fatal rather than recoverable.

Everything else here is Medium or below: two package-level import cycles where
the layering claims otherwise, a snapshot cache that is parsed and then
discarded, a proof context rebuilt per proof so a block costs
O(k × (accounts + games)), no height index, and two god objects.

---

## 1. Summary

| ID | Severity | Area | Finding |
| --- | --- | --- | --- |
| D-01 | **High** | Memory / capacity | `Chain.add_block` stores a `StoredBlock` carrying a full `State` for **every** block ever seen, side branches included, and nothing ever evicts one (`chain/chain.py:251-259`). Each retained state duplicates the whole `accounts` dict (`chain/state.py:1838-1872`). Measured: **0.4 / 3.9 / 20.1 MiB** per retained state at 1k/10k/50k accounts, i.e. ~56 MiB/day at 1k accounts and ~2.8 GiB/day at 50k on mainnet's 600 s blocks. No pruning command, no retention parameter, no test that notices. |
| D-02 | **High** | Storage | `Storage` opens SQLite with `isolation_level=None` (`chain/storage.py:102-103`) and wraps writes in `with self._connection:` (`:160-190`), which under autocommit opens **no transaction** (verified: `in_transaction` is `False` inside the block, and a raised exception leaves the row committed). A crash between the `INSERT blocks` commit and the `meta.tip` commit leaves the tip behind the block table, and `restore_chain` raises `StorageError: ... the database is inconsistent` (`:395-400`) — the node does not start. Reproduced on this commit. |
| D-03 | **High** | Network topology | No module in `src/sccp` calls `sign_envelope` or posts to `/v1/gossip` except the tests. `NodeService.handle_gossip` verifies, applies and returns a `fanout` plan (`node/service.py:2010-2069`); the plan is serialised to the HTTP caller and dropped. Propagation depends on the client that submitted the object and on periodic `sync_from` pulls, so `PeerTable` trust gating, abuse scoring and `choose_fanout` currently gate a push path no process implements. |
| D-04 | Medium | Verifier surfaces | The two ways to build a `ProofContext` are not equivalent. `chain/block.py:_proof_context` passes `variants=work.variant_params()` (`:675`), so consensus can verify a proof for a chain-registered **token** variant; `protocol/verification.py:context_from_document` (`:517-637`) has no `variants` argument and no document key for it, and `verify_win_proof` then falls back to `params.variant(...)` (`:181-184`), which raises `ConfigError` -> `ProofFailure.CERTIFICATE`. `sccp verify proof` therefore cannot verify the token proofs the chain accepts. |
| D-05 | Medium | Block-validation cost | `check_proof` builds a **fresh** `ProofContext` per proof (`chain/block.py:790`), and that context rebuilds `public_keys()` (O(accounts)), `known_game_hashes()` and `known_proof_ids()` (each a new frozenset over every settled game, `chain/state.py:1161-1167`) and `variant_params()`. A `k`-proof block costs O(k × (accounts + games)) inside a rule that is meant to be O(k). The same replay rule is also enforced twice — from fresh arguments in `check_proof` (`:744-746`) and from the context's stale copies (`verification.py:491-493`). |
| D-06 | Medium | Startup / snapshots | `restore_chain` loads the latest snapshot, parses the whole state document out of JSON, replays **every** block anyway, and then only *compares* the snapshot's root to the replayed one (`chain/storage.py:357-401`). The cache cannot shorten startup; it makes startup strictly more expensive (parse + full replay) while the node writes a full-state snapshot every `snapshot_interval` blocks (`node/service.py:1965-1969`; 100 on mainnet, 200 on testnet, 100 on devnet). |
| D-07 | Medium | Data structures | There is no height index. `Chain.block_at_height` materialises the entire adopted branch per call (`chain/chain.py:162-166`), `is_main_chain` walks every ancestor per call (`:168-172`), and the API layer calls them per request and per item (`node/service.py:786-800`, `:1585`). This is the same family as `CODE_REVIEW_12_3_26.md` M-03 and extends it: the cost is structural, not route-specific. |
| D-08 | Medium | Layering | `sccp.light` imports `sccp.node.p2p` (`light/client.py:39`, for `validate_peer_url`) and `sccp.node` imports `sccp.light` for the proof/header models and verification it serves (`node/service.py`, `node/api/light.py`). Two packages that claim a direction depend on each other, and consensus-adjacent verification for the light client lives in the *client* package. |
| D-09 | Low | Layering | `config` is not a leaf: it imports the ruleset registry (`config.py:16-29`), while `chess/gameplay.py:26`, `chess/openings.py:30`, `chess/pgn.py:38` and `chess/variants.py:32` import `config` back — a package cycle, though the module graph stays acyclic because `chess/rulesets.py` is deliberately config-free. Cost: `import sccp.config` takes ~0.16 s and loads python-chess, and 49 of 101 modules import `config`. |
| D-10 | Medium | Concurrency | One `threading.RLock` (`node/service.py:433`) guards five methods (`:716`, `:1849`, `:1857`, `:1872`, `:1888`). `Chain`, `Mempool`, `PeerTable`, `GossipCache`, `RequestGuard`, `transcripts`, `beacons`, `_finality_attestations` and `_ratings` have no lock at all, and derived caches are computed outside it (`_minted_subsidy`, `:562-583`). `add_transcript` (`:1876`) inserts into `transcripts` while `_transcript_for_game` (`:1835`) iterates it, which is a `RuntimeError` under the request thread pool. |
| D-11 | Medium | Structure | `NodeService` (2,257 lines) performs a dozen jobs and is the process's only concurrency boundary; `State` (1,917 lines, 72 methods) is at once the ledger, the trie owner, the snapshot format, the epoch/roster registry, the token registry and the DEX/HTLC book. Both are the de facto specification of the system and neither can be exercised without the other. |
| D-12 | Low | Layering | Shared wire types live in the miner package: `witness/service.py:38` imports `ClockBundle`, `MatchView` from `miner/matchmaker.py`, and `node/miner.py:24` imports `BlockBuilder` from `miner/block_builder.py`. A relay and a node therefore depend on a package named "miner" for types that are neither. |
| D-13 | Low | Runtime | The production runtime lives in the CLI (`cli/node.py`, 1,252 lines: uvicorn bootstrap, peer replication, discovery, in-process mining, shutdown) and its thread bodies are marked `# pragma: no cover - runs in the node process`. There is no `sccp.node.run(...)` a library user or a test can call, so the process-level concurrency, backoff and shutdown paths sit outside the suite that gates everything else. |
| D-14 | Medium | Upgrades | `docs/design/UPGRADE.md:15-16` says "a parameter change that needs an activation height is a `header.version` bump" and that the network id alone answers "which rules was this block built under". The code instead gates shipped rules on `NetworkParams.balance_invariant_height` / `roster_recency_height` (`config.py:551`, `:562`, `:594-611`) with `HEADER_VERSION` unchanged (`block.py:569`), and that height is committed by neither the genesis hash nor the header — two nodes with the same `genesis_hash` can disagree about block 50,000 with no version signal. `version` is exact-match with no feature bits (so upgrades cannot be staged), and `sync_from` ignores the `protocol_version` that `/v1/status` publishes (`node/service.py:588`, `:2075-2082`). |
| D-15 | Medium | Storage details | `blocks.tip` is written on every `save_block` (`chain/storage.py:180-184`) and read by nothing (`tip_hash()` reads `meta`), so every accepted block runs `UPDATE blocks SET tip = 0` over the **whole table**. Measured: the WAL after that one statement equals the entire table (41.4 MB WAL for a 41.2 MB table), so a 1 GB chain writes ~1 GB per block for a dead boolean. WAL is enabled (`:107`) on the only connection, and nothing prunes `snapshots` by default. |

**Severity.** **High** is "the design cannot hold once the chain is used as
intended, at mainnet parameters"; **Medium** is "a design decision that will be
expensive to reverse and is already costing correctness or clarity"; **Low** is
"the layering is not what the tree claims"; **Info** is "no defect, but the code
says something different from what it means".

### 1.1 Resolution status

Every finding below has been addressed on branch `audit-12-3-26`. The section for
each one is left as written -- it is the record of what was wrong -- and the
column on the right says what replaced it.

| ID | Closed by |
| --- | --- |
| D-01 | `Chain.state_window`: the tip's last four states stay resident, older ones are reconnected from the nearest retained ancestor by `Chain.state_of`. Genesis is never evicted; `Mempool` still holds one projection. Tests pin the bound and the reconnect-equals-replay contract (`tests/unit/test_chain_chain.py`). |
| D-02 | `Storage._write` is one explicit `BEGIN IMMEDIATE` … `COMMIT` under a lock; `restore_chain` repairs a torn tip instead of refusing to start. |
| D-03 | `NodeService._relay` dials the fanout plan with an injected `relay_client`; `--relay/--no-relay` wires it. Envelopes, not local writes -- documented in PROTOCOL.md §14.2. |
| D-04 | `context_from_document` carries the variant registry, so the offline verifier agrees with the chain. |
| D-05 | `_proof_context` is built once per block and the replay rule is checked once. |
| D-06 | `restore_chain` seeds the chain from the newest snapshot and replays only the tail; the snapshot is checked against its own block header, the first block after it attests the rest, and `--from-scratch` skips the cache. `save_snapshot(keep=…)` bounds retention. |
| D-07 | `Chain._main` is a height index rebuilt when the tip moves, so `block_at_height` and `is_main_chain` are O(1). |
| D-08 | The URL validator moved to `sccp/peer_url.py`, so `sccp.light` no longer imports `sccp.node`: the light client -> node edge is gone and the remaining node -> light edge points one way. |
| D-09 | The variant registry is `sccp/variants.py`, a leaf with no third-party imports; `sccp.chess.rulesets` registers the board factories lazily. `tests/architecture` pins that `import sccp.config` loads no chess. |
| D-10 | One guarded façade: mutating entry points take `NodeService.write_lock`, derived caches are keyed by tip and published after the work. |
| D-11 | `tests/architecture/test_size_budgets.py` pins file length and method count; the extraction order (views → sync → registries) is recorded there. |
| D-12 | `MatchView` and `ClockBundle` are `sccp/protocol/match.py`; the witness no longer imports `sccp.miner` (`tests/architecture`). |
| D-13 | `sccp/node/run.py`: `NodeRuntime` starts the workers, serves, and joins them on `stop()`. The `# pragma: no cover` thread bodies are gone and `tests/unit/test_node_run.py` serves a real socket and asserts the teardown. |
| D-14 | The genesis header commits `rules_hash` (a digest of every consensus-relevant `NetworkParams` field), `Chain` refuses a genesis that names another rule set, `/v1/status` publishes the digest and `sync_from` refuses a peer that disagrees. |
| D-15 | `blocks.tip` (and its table-wide `UPDATE`) is gone; schema 2 migrates a version-1 database by dropping the column. |

---

## 2. The design as built

### 2.1 Package graph

Extracted from the AST of all 101 modules (`Appendix A.1`). The counts are
import-statement edges, not distinct imported names.

| Package | Depends on | Role |
| --- | --- | --- |
| `serialization` | `errors` | canonical JSON, domain separation; a leaf |
| `transport` | `errors` | HTTP/JSON helpers; a leaf |
| `version` | `errors` | build metadata; a leaf |
| `token_notes` | `config` | note encoding |
| `ratings` | `chain`, `errors` | Elo/Glicko replay |
| `crypto` | `config`, `errors`, `serialization` | hybrid keys, hashing, signatures |
| `chess` | `config`, `errors`, `protocol`, `serialization` | rules, PGN, openings, variants |
| `protocol` | `chess`, `config`, `crypto`, `errors`, `serialization` | pairing, beacons, proofs, wire models |
| `chain` | `chess`, `config`, `crypto`, `errors`, `protocol`, `serialization` | blocks, state, mempool, trie, storage |
| `light` | `chain`, `config`, `crypto`, `errors`, **`node`**, `protocol`, `serialization` | light client |
| `miner` | `chain`, `chess`, `config`, `crypto`, `errors`, `protocol`, `serialization`, `wallet` | block builder, matchmaker, engine miner |
| `wallet` | `chain`, `chess`, `config`, `crypto`, `errors`, `protocol` | keys, signing, node client |
| `witness` | `config`, `crypto`, `errors`, **`miner`**, `protocol` | clock relay |
| `bridge` | `config`, `crypto`, `errors`, `protocol`, `serialization` | ETH lock receipts, order book |
| `node` | `bridge`, `chain`, `chess`, `config`, `crypto`, `errors`, **`light`**, **`miner`**, `protocol`, `ratings`, `serialization`, `version`, `wallet` | HTTP service, p2p, APIs, in-process miner |
| `devnet`, `cli` | nearly everything | composition roots |
| `config` | **`chess`**, `errors`, `serialization` | frozen `NetworkParams` |

Fan-in (modules importing a module): `errors` 69, `config` 49,
`protocol.models` 40, `serialization` 28, `crypto.address` 21.

The direction is mostly right: `serialization`/`errors` at the bottom, then
`crypto`, then `protocol`, then `chain`; the actor packages (`miner`, `wallet`,
`witness`, `light`, `bridge`) sit above `chain`; `node` composes them; `cli`
composes `node`. A DFS over the module graph finds **no module-level cycle**,
which is a real achievement at this size and is worth protecting with a test —
a one-line `import sccp.node` inside `chain/` would not be caught today.

Two **package-level** cycles exist, and both are load-bearing rather than
accidental: `config ↔ chess` (D-09) and `light ↔ node` (D-08).

### 2.2 The process

`cli/node.py:node_run` is the whole topology:

* one **uvicorn** process serving the FastAPI app (`_serve_node`), whose non-async
  routes run on the anyio thread pool — 40 concurrent sync handlers by default —
  with `/v1/proofs` and `/v1/gossip` behind two-slot `anyio.CapacityLimiter`s
  (`node/app.py:299`, `:304`) and every write route behind a per-route body cap
  (`node/app.py:47-54`, enforced by `BodyLimitMiddleware` at `:96-158`);
* a **peer-replication** daemon thread (`_start_peer_replication`) that calls
  `sync_from` on a poll interval;
* a **discovery** daemon thread (`_start_peer_discovery`) that expands the peer
  table from seeds;
* optionally an **in-process miner** (`_start_node_miner` → `NodeMiner.run`),
  i.e. block production shares the serving process and its memory;
* one **SQLite file**, opened once with `check_same_thread=False` and shared by
  all of the above.

So the concurrency surface is: 40 request threads plus two or three background
threads, all touching one `NodeService` whose only lock guards five write
methods (D-10), plus `Matchmaker` and `OrderBook` which have locks of their own.

Nothing pushes. `/v1/gossip` is a receive endpoint: it verifies the envelope,
applies it to the ledger, computes a fanout and returns it (D-03).

---

### 2.3 What the design gets right

Worth stating explicitly, because a review that only lists defects distorts the
picture. Each of these is a decision that removes a whole class of failure:

1. **One verification path.** `verify_win_proof` is the only implementation of
   the proof rules; `chain/block.py:check_proof` and the mempool both call it,
   and `sccp verify proof` calls it with a document-built context. A bug there is
   one bug, not three.
2. **Canonical serialisation with one domain table.** `serialization.py` is the
   only place that decides bytes, and its domain constants are mirrored verbatim
   in `src/web/src/lib/canonical.ts` with shared vectors, so the browser and the
   node cannot drift silently.
3. **Deterministic ordering everywhere it matters.** Mempool admission orders by
   fee-per-byte with an address tie-break; swap fills are planned once per block
   from the pre-block state (`block.py:1008-1011`), so transaction order inside a
   block cannot change prices.
4. **Fork choice on earned work, tie-broken by hash.** Two nodes that hear the
   same blocks in a different order adopt the same tip without coordination.
5. **Bounded attacker-reachable memory where the attacker is obvious.** The
   orphan pool is capped by size and deduplicated (`chain/chain.py:284-300`), the
   gossip cache is time-bounded, and `RequestGuard` is a token bucket per client.
6. **The trie checks itself.** A dirty set makes `state_root` incremental, and
   the same method cross-checks the leaf count against the registries so a missed
   `mark_dirty` rebuilds rather than committing a stale root
   (`chain/state.py:1198-1299`, asserted in `tests/unit/test_chain_state.py`).
7. **Storage is not trusted.** `restore_chain` replays every block through
   `Chain.add_block`, so the database cannot inject state a node would not have
   computed. D-06 objects to the *cost* of this, not the principle.
8. **Finality is a transaction, not a protocol.** Checkpoint signatures are
   collected off-chain and submitted as an ordinary transaction, so the p2p
   surface did not grow a second message type.
9. **The light client starts from a pinned genesis and verifies headers from
   genesis**, then verifies proofs against roots it derived itself — the only
   component in the tree that re-derives a rule instead of applying it.
10. **The design docs are honest about what is unmeasured.** `CAPACITY.md` §4
    lists memory and disk as unmeasured; that is exactly where D-01 and D-06 live,
    which is a credit to the document, not a criticism of it.

---

## 3. Findings

### D-01 (High) — Every block keeps its own full state, forever

**Where.** `src/sccp/chain/chain.py:251-259` (the store), `:158-166` (the only
way back out), `src/sccp/chain/state.py:1838-1872` (`copy`), and the absence of
any eviction in either file.

**What happens.** `Chain.blocks` is a `dict[str, StoredBlock]`, and `StoredBlock`
carries a `state` field. `add_block` connects the block, keeps the produced state
and inserts it:

```python
# chain/chain.py:242-259
connected: ConnectedBlock = connect_block(
    block, params=self.params, parent_state=parent.state, ...
)
stored = StoredBlock(
    block=block,
    block_hash=hash_hex,
    parent_hash=parent.block_hash,
    height=block.header.height,
    chain_work=parent.chain_work + connected.work,
    state=connected.state,
)
self.blocks[hash_hex] = stored
```

Nothing removes an entry, ever. Not on a reorg: the abandoned branch keeps its
states and stays reachable through `get()`. Not on restart: the store is rebuilt
by replaying every block, and each replay keeps its state. Not by a CLI command:
`sccp chain prune` prunes SQLite snapshots, not the in-memory map.

`Mempool` compounds it. `reset` rebases on a new tip by taking
`tip_state.copy()` as its projection (`chain/mempool.py:500-524`), so each block
leaves a second copy in the pool, and a miner keeps a third while it builds.
`State.copy` shares the trie but clones every account with its four mutable
containers (`chain/state.py:148-176`) and re-copies `proofs`, `proof_ids`,
`matches`, `miner_stats`, `epochs`, `pools` and `htlcs`. Each retained state is
a full replica of the ledger *and* of the settled-game indexes.

**Impact.** The per-block *time* cost is small at mainnet parameters — one copy
plus one root update, ~93 ms at 50,000 accounts (A.6, tabulated in §4.1 below) —
but a mainnet block arrives every 600 s, so the copy is 0.02 % of a block
interval. The *memory* cost of the same copy is permanent, and it is paid per
block forever:

| Accounts | Retained per state | Per day (600 s blocks) | Per year |
| --- | --- | --- | --- |
| 1,000 | 0.4 MiB | 56 MiB | 20 GiB |
| 10,000 | 3.9 MiB | 556 MiB | 198 GiB |
| 50,000 | 20.1 MiB | 2.8 GiB | 1.0 TiB |

On testnet, with `target_block_seconds=30` (`config.py:740`), multiply by 20: a
50,000-account testnet at full block rate needs ~57 GiB per day of chain, which
is why the 30-day soak in `IMPLEMENTATION_PLAN.md` §2.1 cannot reach mainnet
scale on one host and will report "no problem" on a ledger two orders of
magnitude smaller than the one that matters.

Two details make the situation worse than the table:

* the per-state figure **grows with chain age even at a fixed account count**,
  because `proofs`, `proof_ids` and `matches` are copied per state and grow with
  every settled game — one million settled games is one million dict entries per
  retained block;
* the account count only goes up. Memory is therefore O(height × accounts), a
  product of two monotone functions, with a constant of ~400 bytes.

**Evidence.** `Appendix A.2` measures it with the real classes (tracemalloc
snapshot diff around `state.copy()`, which excludes the shared trie and counts
only what the copy retains):

```
accounts=  1000 copies= 200 copy=   4.021 ms  traced=    82.3 MB  per_copy=    401.8 KB
accounts= 10000 copies=  50 copy=  38.894 ms  traced=   202.5 MB  per_copy=   3954.2 KB
accounts= 50000 copies=  10 copy= 193.174 ms  traced=   211.2 MB  per_copy=  20628.9 KB
```

**Remediation.** Three options, in increasing order of work; the first two are
independent and cheap:

1. **Stop storing states for blocks nobody asks about.** `StoredBlock.state` is
   read in exactly two places: `add_block` (for the parent) and `Chain.state`
   (for the tip). A `blocks` entry that kept `(block, block_hash, parent_hash,
   height, chain_work)` and looked its state up from a `dict[str, State]` keyed
   by hash — filled only for the tip, the tip's ancestors back to a checkpoint,
   and the blocks currently being connected — makes retention a parameter
   (`state_window`, 2–16) instead of a property of the chain.
2. **Reconstruct on reorg instead of retaining.** A branch that is abandoned
   today can be reconnected by replaying from the fork point; that costs a few
   hundred milliseconds and happens rarely. Retaining every branch's states to
   make reorgs O(1) is the wrong trade at mainnet sizes.
3. **Make the account clone incremental (the `CAPACITY.md` §1 plan).** A journal
   with undo entries removes the copy from the hot path entirely, which also
   removes the per-state replica of the ledger, because a fork's state can then
   be `(parent state, undo log)` rather than a full dict.

`Mempool` should then hold a projection *reference* plus its own overlay rather
than a full copy, so the pool stops doubling the per-block cost.

**Tests to add.** A regression that pins the invariant, not the number:
`len([s for s in chain.blocks.values() if s.state is not None]) <= state_window`
after connecting 100 blocks with reorgs, plus a replay test that abandons a
branch, reconnects it, and asserts the same state root as when it was first
connected — that is the behavioural contract the retention exists for. A
`tracemalloc` ceiling after 1,000 blocks on a 1,000-account fixture would catch a
regression in CI at a tolerance of ±20 %.

**Why the suite is green.** Every fixture builds a chain of height 0–5
(`tests/conftest.py` blocks end at height 3), where retaining every state costs
kilobytes. No test connects a thousand blocks, and none measures memory.

---

### D-02 (High) — The store's "transactions" are autocommit, and a torn write is fatal

**Where.** `src/sccp/chain/storage.py:102-103` (the connect), `:104-160`
(`save_block`), `:160-190` (the second phase), `:322-337` (`persist_chain`),
`:357-401` (`restore_chain`).

**What happens.** Two things combine.

First, the connection is opened in autocommit mode:

```python
# chain/storage.py:102-103
self._connection = sqlite3.connect(
    self.path, isolation_level=None, check_same_thread=False
)
```

Under `isolation_level=None` the `sqlite3` module never opens a transaction
implicitly, and `with connection:` — which is what every write method uses —
only *commits* if a transaction happens to be open and otherwise does nothing at
all. It does not `BEGIN`. Verified on this commit:

```python
conn = sqlite3.connect(path, isolation_level=None)
with conn:
    conn.execute("INSERT INTO t VALUES (1)")
    print(conn.in_transaction)          # False
    raise RuntimeError("boom")
# after the exception: SELECT count(*) FROM t -> 1
```

So the `with` blocks in `save_block` are decoration. Each `execute` is its own
durable transaction.

Second, saving a block is two commits that must be one: the `blocks` row (and its
`tip` column) are written in the first phase, and `meta.tip` plus
`meta.height` in the second (`:160-190`). A crash — or a `KeyboardInterrupt`, or
the OOM killer, or a `SIGTERM` that lands between them — leaves a database where
the block exists and the tip does not point at it.

**Why the docstring is wrong, not just the code.** `Storage`'s class docstring
(`:91-92`) states "The connection is opened in autocommit mode and every write is
wrapped in an explicit transaction." The first half is true and contradicts the
second: in autocommit mode, `with connection:` is the one transaction API that
does not work, because `sqlite3` has no transaction to commit. The intended
pattern with `isolation_level=None` is `conn.execute("BEGIN IMMEDIATE")` …
`conn.execute("COMMIT")`, or dropping the `isolation_level` argument and letting
`with connection:` do its job. The comment at `:98-101` shows what the autocommit
flag was actually for — sharing one connection across FastAPI worker threads
because `NodeService.write_lock` serialises writes. That is a real constraint, but
it argues for a `threading.Lock` around the connection *plus* a real transaction,
not for autocommit.

**Consequence, reproduced.** Three statements are meant to be atomic
(`:167-186`): the `INSERT OR REPLACE INTO blocks`, the `UPDATE blocks SET tip`,
and the two `set_meta` calls. Interrupt any two of them and the store is left
with a `blocks` row that `meta.tip` does not point at. `restore_chain`
(`:395-400`) then refuses to start:

```
StorageError: stored tip 3b1f...c2a is not the heaviest block (9d4e...77b);
the database is inconsistent
```

That message is *correct*: the store really is inconsistent. But the node has
done it to itself, and the only recovery is `sqlite3` by hand or deleting the
database — for a fault the process can detect exactly and repair exactly (the
heaviest block is the tip). The proof of concept is `Appendix A.3`.

The same window exists in `persist_chain`: it writes every adopted block with
`tip=False` and only marks one as tip afterwards (`:330-336`), so a crash
mid-loop leaves blocks past the recorded tip, and the equality check at `:396`
fires on that shape too. Both halves of the write path are failure points.

**Impact.** Low frequency, high cost, and it interacts with D-01: the `blocks`
table grows without bound, so the failure window scales with how long the node
has been running and how much it has to replay. A node that has been up for a
year takes minutes to replay and *then* refuses to start. WAL with
`synchronous=NORMAL` (`:107-108`) does not save it: those settings prevent
corruption, not a lost or reordered commit.

**Remediation.** Three changes, none of them large:

1. Give the class a private `threading.Lock` and wrap each logical write in an
   explicit transaction:

   ```python
   with self._lock:
       self._connection.execute("BEGIN IMMEDIATE")
       try:
           ...the writes...
       except BaseException:
           self._connection.execute("ROLLBACK")
           raise
       self._connection.execute("COMMIT")
   ```

   `BEGIN IMMEDIATE` takes the write lock up front, which is exactly what the
   `check_same_thread=False` comment is asking for. A small `_write()` context
   manager on `Storage`, used by `save_block`, `save_snapshot`, `set_meta` and
   `prune_snapshots`, keeps every call site unchanged.
2. Make `persist_chain` one transaction, so "adopted branch plus tip" is a single
   durable fact. It also turns syncing 512 blocks into one fsync instead of 1,025.
3. Keep the `restore_chain` equality check, but as a detector *with a repair*:
   log it loudly, set `meta.tip` to the heaviest block, and continue — a store
   that can prove its own tip is worth repairing in place. Reserve the hard error
   for a tip that is missing from `blocks` entirely, where repair is not obvious.

**Tests to add.** `test_save_block_is_atomic`: run `save_block(tip=True)` with
`set_meta` monkeypatched to raise, then assert the block row, the `blocks.tip`
column and `meta.tip` are all either old or new, never mixed.
`test_restore_after_torn_write`: write the block row, roll `meta.tip` back with
`UPDATE meta`, then assert whichever contract is chosen. `test_persist_chain_is_one_transaction`:
a failure at block 3 of 10 leaves zero rows.

**Why the suite is green.** `tests/unit/test_chain_storage.py` covers the happy
path and one cross-thread write (`:229`), and its error paths raise *before* the
first `execute`, so no test ever observes a partially written store. Nothing
asserts durability; the round-trip tests only check that a fresh `Storage` on the
same path sees the same tip.

---

### D-03 (High) — The network has a receive path and no send path

**Where.** `src/sccp/node/service.py:2010-2069` (the handler), `:2031`/`:2040`
(the docstring: "return the fanout plan", "fanout goes to trusted peers only"),
`src/sccp/node/p2p.py:228-253` (`sign_envelope`), `:254-276`
(`verify_envelope`), `:599-616` (`choose_fanout`), `:632-680` (`fetch_blocks`),
and the absence of any production caller of the former.

**What happens.** `POST /v1/gossip` is a receive endpoint. It verifies the
envelope, applies the object, records it in `GossipCache`, computes
`choose_fanout(self.peers.eligible(...))` — and returns that plan to the HTTP
caller in `GossipResult.fanout` (`src/sccp/node/models.py:423-435`). The node
never dials the peers in the plan. Nothing in `src/sccp` signs an envelope:
`sign_envelope` is defined, is thoroughly tested in `tests/unit/test_gossip.py`,
and has **no production caller** (`grep -rn 'sign_envelope(' src/sccp` returns
one line, the definition). `p2p.py` issues exactly one kind of outbound request,
`fetch_blocks`, which is pull-based sync. There is no `sccp node gossip` or
relay flag either.

And the pull half is off by default: `--peer-poll-seconds` defaults to `0.0`
(`cli/node.py:478-487`), which means "sync once at startup and then stop". A node
started with `--peer` and no `--peer-poll-seconds` never learns anything again.

So in a real deployment: a wallet POSTs a transaction to one node, and that is
the only node that knows about it. Propagation depends on the client POSTing to
several nodes, or on an operator configuring `--peer-poll-seconds` to poll peers.

**Impact.**

* **Latency is the poll interval, or infinite.** With `target_block_seconds=30`
  on testnet (1 s on devnet) and a 30 s poll, a transaction submitted to a
  non-mining node has a coin-flip chance of reaching the miner before the next
  block; with the default poll of zero it never arrives. The mempool is not shared with anyone.
* **The relay security machinery polices a path no process implements.**
  `PeerTable`'s trust gating (`p2p.py:373-413`: private hosts refused unless
  operator-nominated, one-address diversity check), `GossipCache` dedupe bounds,
  `RequestGuard` token buckets, `MAX_REQUEST_BYTES` for `/v1/gossip`
  (`node/app.py:53`) and the abuse scoring in `node/abuse.py` all exist to police
  a relay. They are not wrong — the *receive* path is real and
  attacker-reachable — but the fanout half is unreachable, so `choose_fanout`
  could return `()` for every call and no test would fail, because tests call it
  directly.
* **The docs describe a topology that does not exist.** `BIG_PICTURE.md` and
  `PROTOCOL.md` describe gossip relay; `cli/node.py:182-183` says, in the present
  tense, that an operator-named peer "is the only kind of peer gossip is relayed
  to", about a relay no code performs; `p2p.py:7` describes the module as
  containing "the HTTP client ... so gossip and sync are testable without
  sockets", and only the sync client is there.
* **It hides correctness questions that only appear with a sender.** Once a
  sender exists: do not relay an object you rejected; do not relay back to the
  peer it came from (the `exclude` argument at `:2060` exists, but only a caller
  can supply it); drop the cache entry when a reorg invalidates the object; bound
  outbound concurrency so a popular node does not fork-bomb. Each is a test that
  cannot be written today because there is no sender to test.

**Remediation.** A `broadcast(...)` in `node/p2p.py` that takes
`GossipResult.fanout`, signs with the node's own keypair and POSTs concurrently
under a small cap, plus a `--relay/--no-relay` flag on `sccp node run`, is perhaps
80 lines; the decisions it needs are already made and tested. If the intended
design is client-side propagation, the honest fix is the opposite one: delete
`choose_fanout`, the `fanout` field, the relay half of `PeerTable`'s policy and
the prose that promises a mesh, and state in `ARCHITECTURE.md` that SCCP is a
pull network with client-side submission. Either way the present state — a fully
built relay that returns its plan to the caller — has to change, because it reads
as implemented.

**Tests to add.** A two-node test over loopback: node A accepts `/v1/gossip` for
a transaction, and node B's mempool holds the txid within one broadcast round.
Without sockets, a recording transport: assert exactly `fanout` outbound
requests, none to the sender, each signed by the node's own identity and accepted
by the receiver's `verify_envelope`.

**Why the suite is green.** `tests/unit/test_gossip.py` calls `sign_envelope`
directly to build inputs for `handle_gossip` — the right test for the receive
path — and asserts on `result.fanout` as a value. No test asks whether anything
was sent, because nothing sends.

---
### D-04 (Medium) — The offline verifier cannot verify what the chain accepts

**Where.** `src/sccp/chain/block.py:634-689` (`_proof_context`, note
`variants=work.variant_params()` at `:675`) versus
`src/sccp/protocol/verification.py:517-637` (`context_from_document`) and
`:180-184` (the fallback), plus `src/sccp/cli/verify.py:61-105` (the only caller
of `context_from_document`).

**What happens.** `ProofContext.variants` exists precisely so a proof for a
*chain-registered token* variant can be verified: `State.variant_params()` returns
built-ins plus every registered token (`chain/state.py:1115-1120`), and
`verify_win_proof` prefers it over the network's built-in table
(`verification.py:181-182`). Consensus passes it. The offline path does not:

```python
# verification.py:625-637 -- the ProofContext built from a document
return ProofContext(
    params=params, beacon=beacon, roster=roster, public_keys=public_keys,
    book=book, quotas=quotas, availability=availability,
    drand_verifier=drand_verifier, expected_drand_round=expected_round,
    seen_game_hashes=..., seen_proof_ids=...,
)          # <- no variants, and the document schema has no key for one
```

`context_from_document`'s docstring lists the document keys and there is no
variant registry among them. `sccp verify proof` has flags for `--book` and
`--network` and nothing else.

**Impact.** For a token variant (`proof.variant` = a registered token's name),
`context.variants` is `None`, so `verify_win_proof` calls
`params.variant(proof.variant)`, which raises `ConfigError: unknown variant ...`
(`config.py`), which becomes `ProofFailure.CERTIFICATE`. The proof is rejected as
malformed when it is valid. So:

* a third party cannot audit a token-variant settlement offline, which is the one
  thing `sccp verify proof` is for — "verify this block yourself, without trusting
  the node";
* `state.variant()` already handles this case for consensus
  (`chain/state.py:1059-1073`, falling back to `self.tokens`), so the *rule* is
  implemented in one place and applied in two, and only one of them is complete;
* the divergence is invisible in tests because every proof fixture is standard or
  a built-in variant.

**Remediation.** Add a `"variants"` key to the context document: a map of
`name -> VariantParams` for any variant that is not built in, validated the way
the rest of the document is (`_context_error` on a bad entry) and passed through
`context_from_document` into `ProofContext.variants`. This also exposes a second
gap worth fixing at the same time: **nothing produces the context document**. The
node serves `/v1/epochs/{epoch}` and `/v1/epochs/{epoch}/beacon`
(`node/api/chain.py:81-95`) but no route or CLI command emits the roster +
availability + quotas + keys document that `sccp verify proof --context` expects,
so an outside auditor has to assemble it by hand from three endpoints and a
snapshot. An `GET /v1/epochs/{epoch}/verification-context` (or
`sccp chain export-context --epoch N`) is the other half of "verify it yourself".

Separately, `verify_win_proof`'s `ConfigError -> ProofFailure.CERTIFICATE`
mapping (`:183-184`) should not conflate "this proof names a variant that does not
exist" with "this verifier was not told about a variant that does". The second is
a `ProofFailure.CONTEXT`, and an error taxonomy is only worth having if it
distinguishes the two.

**Tests to add.** A round-trip: register a token variant on a fixture chain,
settle a proof for it, build the document, verify offline through
`context_from_document`, and assert success. Then the negative case: the same
proof with the `variants` key removed must fail as a *context* error, not a
certificate error.

**Why the suite is green.** `tests/unit/test_verification.py` does exercise
`context_from_document` (`:190-242`), but every fixture is standard chess or a
built-in variant, for which the `params.variant(...)` fallback is correct. The
gap is only visible for a chain-registered token, which no verification test
constructs — `tests/unit/test_registered_token.py` covers registration and
minting, not offline proof verification of a token settlement.

---

### D-05 (Medium) — A block's proof rule is O(k × chain), not O(k)

**Where.** `src/sccp/chain/block.py:1023-1040` (the loop and its per-proof
`frozenset` copies), `:789-792` (a fresh context per proof), `:634-689`
(`_proof_context`), `src/sccp/chain/state.py:1148-1167` (`public_keys`,
`known_game_hashes`, `known_proof_ids`), `protocol/verification.py:490-494` (the
second uniqueness check).

**What happens.** The uniqueness rule is "this game and this proof id are not
already on the chain". It is enforced twice — once from sets the caller passes in
(`block.py:744-747`), and once from the copies inside the context
(`verification.py:491-494`) — and both copies are rebuilt **per proof**:

```python
# chain/block.py:1023-1036 -- inside the per-proof loop
opponents: set[str] = set()
game_hashes = set(work.proofs)          # once per block, O(settled games)
proof_ids = set(work.proof_ids)
for proof in proofs:
    check_proof(..., game_hashes=frozenset(game_hashes),   # per proof, O(games)
                     proof_ids=frozenset(proof_ids))       # per proof, O(games)

# chain/block.py:789-790 -- per proof
verify_win_proof(proof, _proof_context(work, params, proof.epoch, book))
# chain/block.py:669-675 -- _proof_context's four rebuilds, per proof:
#   public_keys=work.public_keys()          O(accounts)
#   seen_game_hashes=work.known_game_hashes()   frozenset over every settled game
#   seen_proof_ids=work.known_proof_ids()       frozenset over every settled game
#   variants=work.variant_params()              O(built-ins + tokens)
```

Four full-ledger copies per proof, for a check that only needs membership. At
mainnet size this is ~8 ms per proof (measured below) and several megabytes of
transient allocation, all of it garbage a moment later.

**Measured** (A.6, this commit — the four `_proof_context` rebuilds only, no chess):

| Accounts | Settled games | Cost per proof |
| --- | --- | --- |
| 1,000 | 1,000 | 0.08 ms |
| 10,000 | 20,000 | 1.20 ms |
| 50,000 | 100,000 | 8.05 ms |

A block with four proofs pays ~32 ms here, plus the caller's own `frozenset`
copies (`block.py:1029-1031` rebuilds `game_hashes` and `proof_ids` per proof as
well) — a third of the ~93 ms a 50,000-account block spends in `State.copy`
(§4.1), for a rule whose per-proof cost should be a dict lookup. It is also
quadratic in the wrong direction: the cost grows with chain age, so a block that
spent ~93 ms of copy on day 1 spends more every month, on a schedule set by the
number of games ever played rather than by the block being validated.

**Impact.** Not a security hole, and not the bottleneck today — but it is the
kind of cost that turns into a consensus-critical one: `max_block_gas`-style
limits are counted in proofs and transactions, while the machine cost of a block
now depends on ledger size. A miner with a fast machine and a small ledger can
process blocks the network's slowest validating node cannot keep up with, and the
failure shows up as "the node falls behind" rather than "the rule is expensive".

**Remediation.** Pass the sets, once, per block:

1. Hoist `public_keys()`, `known_game_hashes()`, `known_proof_ids()` and
   `variant_params()` into a per-block cache. Only the beacon, roster, quotas and
   availability vary by epoch, and a block's proofs may span epochs inside
   `claim_window` — so key the cache by epoch and build at most one context per
   distinct epoch in a block (usually one). The three ledger-wide sets are
   identical for every proof in the block and should be computed once.
2. Delete the duplicate uniqueness check. Keep the one in `verify_win_proof`
   (it is the shared rule) and drop the `game_hashes`/`proof_ids` arguments from
   `check_proof`, or vice versa — but not both against freshly copied sets.
3. `opponents` is already correct (mutated per iteration, `frozenset` per proof
   is bounded by `k`), so leave it.

Option 1 alone is a ~40 % reduction in validation cost at 100,000 games and turns
the cost back into O(k).

**Tests to add.** A source-level guard is more honest than a timing test:
`test_proof_validation_builds_one_context_per_block` monkeypatches
`Chain`-side `_proof_context` and counts calls for a 5-proof block (expect 1, not
5). That test fails today and pins the invariant forever without being flaky.

**Why the suite is green.** Fixtures have a handful of accounts and settle one or
two games, where all four costs are nanoseconds. Timing tests would be flaky, and
no test counts how many times a context is built.

---

### D-06 (Medium) — The snapshot cache cannot shorten startup, and startup is what will break

**Where.** `src/sccp/chain/storage.py:340-354` (`_cached_state`), `:357-401`
(`restore_chain`), `:292-319` (`latest_snapshot`),
`src/sccp/node/service.py:1965-1969` (the write path), `src/sccp/config.py:544` /
`:734` / `:832` (`snapshot_interval`).

**What happens.** A node writes a full-state snapshot every `snapshot_interval`
blocks (100 on mainnet, 200 on testnet, 100 on devnet). On startup, `restore_chain`:

```python
# chain/storage.py:375-394
storage.bind_network(params)
chain = Chain(params=params, genesis_block=genesis_block, genesis_state=genesis_state)
snapshot = _cached_state(storage, params)        # parses the whole state JSON
for block in storage.iter_blocks():             # ...then replays EVERY block
    chain.add_block(block)
if snapshot is not None:
    replayed = chain.get(snapshot.block_hash)
    ...compare state roots, log a warning on mismatch...
```

The snapshot is parsed, materialised as a `State`, and then used only as a
cross-check on a replay that ran from genesis anyway. So startup costs *more*
than no snapshot: the same full replay plus a full state parse — and, because of
D-01, the replay retains a state per block while it runs.

**Impact.** Startup is O(height) block connections, each O(accounts) for the state
copy — at ~93 ms of copy per block (50,000 accounts, §4.1), a year of mainnet
blocks is 52,560 blocks, ~1.4 hours of CPU before any validation work is counted,
during which memory climbs with D-01's per-block retention. That is the
compounding failure: **the node that has been up longest — the one you least want
to interrupt — is the one that cannot restart.** Operators will meet it as an OOM
kill during restart, which reads as a memory bug rather than a startup design.

The current comment is a coherent position: the replay is authoritative and the
snapshot is only a cache (`:343-348`). But a cache that cannot be *used* is a
liability, because it is written on a schedule, occupies disk, and is checked by a
mechanism that already did the work.

**Remediation.** Start the replay at the snapshot, which is safe for a reason the
code already relies on: `block.py:1157-1161` rejects a block whose header
`state_root` differs from the root of the state it produces, and that root covers
the whole trie. The **first block after the snapshot therefore attests to the
entire snapshot state** — a wrong balance, a missing account or a stale registry
changes that block's computed root and the replay aborts with
`BlockFailure.STATE_ROOT`, exactly as today. Concretely:

1. insert the snapshot's `StoredBlock` into `chain.blocks` (it already is one,
   built by `latest_snapshot`);
2. replay only blocks with `height > snapshot.height`, in height order
   (`iter_blocks` already orders by height);
3. keep the existing root comparison as a cheap assertion for a snapshot at the
   tip.

A year of mainnet startup becomes seconds instead of hours, and "do not trust the
disk" survives, because trust is still established by a signature over a state
root rather than by a row's provenance. Add `--from-scratch` for the operator who
wants the paranoid path, and give `prune_snapshots(keep=…)` a default retention in
`node run`, so the store cannot keep one full state per `snapshot_interval` blocks forever.

**Tests to add.** `test_restore_starts_at_the_snapshot`: build 20 blocks with a
snapshot at 10, record the heights `Chain.add_block` sees, assert 11–20 only.
`test_restore_rejects_a_corrupt_snapshot`: flip one balance in the snapshot JSON
and assert startup fails at the first post-snapshot block with a state-root
mismatch — the security argument, written down as a test.
`test_restore_without_a_snapshot_is_unchanged` for the existing path.

**Why the suite is green.** Every storage test persists a chain of height ≤ 5, so
"replay everything" and "replay from the snapshot" are the same work, and the
tests assert the outcome (same chain), which both paths produce.

---

### D-07 (Medium) — No height index, so every block lookup walks the chain

**Where.** `src/sccp/chain/chain.py:147-156` (`ancestors`), `:158-160`
(`main_chain`), `:162-166` (`block_at_height`), `:168-172` (`is_main_chain`),
`:174-191` (`finality_checkpoint_at`).

**What happens.** `Chain` keeps `blocks: dict[hash, StoredBlock]` and a `_tip`
hash. There is no `height -> hash` index, so height-addressed reads rebuild the
adopted branch:

```python
# chain/chain.py:158-172
def main_chain(self) -> list[StoredBlock]:
    return list(reversed(self.ancestors(self._tip)))

def block_at_height(self, height: int) -> StoredBlock | None:
    if height < 0 or height > self.height:
        return None
    return self.main_chain()[height]        # O(height) allocation per lookup

def is_main_chain(self, block_hash_hex: str) -> bool:
    ...
    return any(stored.block_hash == block_hash_hex
               for stored in self.ancestors(self._tip))   # another O(height) walk
```

`ancestors` is a fine API, but the three derived accessors are used as if they were
O(1). `node/service.py` calls `main_chain()` in **nine** places, and eight of them are
request handlers or per-block work:

* `_minted_subsidy` (`:562`, walk at `:577`) — called while ingesting **every** block, and it walks the
  whole adopted branch to total the subsidy;
* `blocks(...)` (`:811`) and `block_bodies(...)` (`:828`) materialise the whole branch
  to slice off the end;
* `headers(...)` (`:1710`) and `body_proof(...)` (`:1780`) do the same for paged sync,
  so a peer syncing the chain walks it once per page — O(pages × height);
* `games(...)` (`:1585`) builds `{stored.height: stored for stored in
  self.chain.main_chain()}` — that is the index `Chain` should own, rebuilt on every
  request;
* `token_overview` (`:1236`), `difficulty` (`:1340`) and `transaction` (`:1670`) each
  walk it to answer a question about one block;
* `block(reference)` (`:786-800`) does one `block_at_height` **and** one
  `is_main_chain` — two full branch walks to answer one `GET /v1/blocks/{height}`.

Outside the node, `cli/chain.py:280`, `ratings.py:170` and `wallet/service.py:202` also
iterate `main_chain()` to answer "how many blocks", "replay ratings" and "history".

**Impact.** Asymptotically wrong, and it allocates a list of *every* block on
every call — at 52,560 blocks, 52,560 pointers plus the walk, per request, on the
request thread pool. The practical symptom is an explorer or wallet that gets
slower every week, and a block lookup whose latency grows with chain length.
`CODE_REVIEW_12_3_26.md` M-03 recorded the API-level cost of one route; the point
here is the cause: a missing index in the data structure, which every route
inherits.

**Remediation.** Keep `self._by_height: dict[int, str]`, maintained in the two
places that already change the adopted branch (where `_tip` is set: adopt and
reorg), and implement `block_at_height` as a dict lookup with a walk fallback for
side branches. `is_main_chain` becomes
`self._by_height.get(stored.height) == block_hash_hex`. `main_chain()` stays a
genuine full-branch read and is used only where a caller really wants all of it.
Twenty lines, and every route above becomes O(1) or O(limit).

**Tests to add.** A property test that random reorgs leave `_by_height` consistent
with `ancestors(tip)` — the only place this cache can lie, so pin it directly —
and a counter test: monkeypatch `ancestors` and assert
`GET /v1/blocks/{height}` never calls it.

**Why the suite is green.** Fixtures are height ≤ 5 and nothing asserts call
counts, so O(height) and O(1) are indistinguishable.

---

### D-08 (Medium) — The light client depends on the node, so it ships the server

**Where.** `src/sccp/light/client.py:39` (`from sccp.node.p2p import
validate_peer_url`), `src/sccp/node/service.py:75-76`,
`src/sccp/node/api/light.py:15-16` (the reverse edges).

**What happens.** The package graph has a two-way edge. The node imports the light
client's wire models when it *serves* light clients:

```python
# node/service.py:75-76
from sccp.light.headers import HeaderPage
from sccp.light.proofs import BodyProofView, StateProofView, ...
```

and the light client imports the node's URL validator when it *talks* to them:

```python
# light/client.py:39
from sccp.node.p2p import validate_peer_url
```

**Impact.** One function import is enough to make the client library depend on the
whole server package, because `src/sccp/node/__init__.py:3-27` re-exports `NodeService`
from `sccp.node.service`, and that module imports the FastAPI application modules.
Measured:

```
$ .venv/bin/python -X importtime -c 'import sccp.light'
... sccp.node: 173 ms ... fastapi: 108 ms ... sccp.light.client: 666 ms ... sccp.light: 669 ms

$ .venv/bin/python -c "import sccp.light, sys; print('fastapi:', 'fastapi' in sys.modules)"
fastapi: True
```

(Repeated runs vary by ±25 % — one run put `sccp.light` at 783 ms — and the ratios do
not: `sccp.node` is always the largest avoidable block inside the client's import.)

So a wallet, an explorer backend or a browser-side verifier that wants to check a
state proof installs and imports FastAPI, Starlette, pydantic-settings and the node
service — a server dependency tree for a client library. It is ~0.7 s of import
time before the first header is fetched, and it means a light client cannot be
packaged for a browser or an embedded target without vendoring `sccp.node`.

There is a supporting smell: the *verification* code a node serves (`headers.py`,
`proofs.py` — `verify_state_proof`, `verify_body_proof`) lives in the client
package, so the trust-critical half is under `light` and the serving half is under
`node`. The dependency direction encodes that inversion.

**Remediation.** Two small moves, in order:

1. `validate_peer_url` is a URL rule, not a node rule — move it to
   `sccp/transport.py` (which both sides already import) or `sccp/net.py`, and the
   `light -> node` edge disappears.
2. Give `node/api/light.py` and `service.py` the light *protocol* models from
   `sccp.protocol` (or a new `sccp/light/protocol.py` that imports nothing from
   `node`), so `node -> light` is a dependency on a leaf, not on a client.

Then enforce it with an import-linter contract that `sccp.light.*` may not import
`sccp.node.*` — the rule the design intends, made checkable (`mypy` will not catch
this; only a layering test will).

**Tests to add.** `test_light_does_not_import_the_server`: a subprocess
`python -c "import sccp.light, sys; assert 'fastapi' not in sys.modules"`. It fails
today in one line and passes after the fix, and it is the cheapest possible
regression guard for a whole class of packaging mistakes.

**Why the suite is green.** The import works, and slower is not a failure. No test
looks at `sys.modules`, and installing FastAPI is not an error when FastAPI is a
declared dependency of the project.

---

### D-09 (Low) — `config` is not a leaf, and `NetworkParams` cannot be imported without python-chess

**Where.** `src/sccp/config.py:16-29`, `src/sccp/chess/gameplay.py:26`,
`src/sccp/chess/openings.py:30`, `src/sccp/chess/pgn.py:38`,
`src/sccp/chess/variants.py:32`, `src/sccp/chess/rulesets.py:30-33`.

**What happens.** `config` — the parameter layer everything else is written
against — imports the ruleset registry:

```python
# config.py:16-29
from sccp.chess.rulesets import (
    CHESS960_VARIANT as CHESS960_VARIANT,
)
from sccp.chess.rulesets import (
    canonical_opening_line, normalise_token_start_fen,
    opening_line_fits, ruleset_for, supported_rules, ...
)
```

and four `chess` modules import `config` back for `NetworkParams` / `VariantParams`.
At package level that is a cycle: `config <-> chess`.

The module graph is *not* cyclic, and the code says so on purpose —
`chess/rulesets.py:30-33` records the rule ("configuration imports the registry to
validate a variant, so the dependency must point one way") and `chess/__init__.py`
re-exports nothing so importing `rulesets` does not pull in the game loop. That is a
good local decision, and it is why this is a **Low** rather than a Medium: the
dependency is one-way where it matters, so nothing breaks. What remains is the cost
of the edge, which is larger than it looks.

**Impact.** `sccp.chess.rulesets` imports `chess` (python-chess), so
`import sccp.config` loads a chess library. Measured on this commit:

```
$ .venv/bin/python -X importtime -c 'import sccp.config'
...     chess: 23 ms ... sccp.chess.rulesets: 57 ms ... sccp.config: 161 ms
```

~0.16 s and a third-party game engine before you can read `block_time_seconds`.
`NetworkParams` is imported by 49 of the 101 modules in `sccp`, including the CLI
help path, `token.py` note rendering and the witness — none of which need a board.
And the edge is semantic, not incidental: `NetworkParams` validation calls
`opening_line_fits` and `normalise_token_start_fen`, so *network parameter
validation invokes the chess library*. That is what makes the layer boundary
confusing to a reader: the deepest module in the tree knows about PGN.

**Remediation.** Move the two things `config` actually needs into the parameter
layer: the `VariantRules` dataclass and the registry (with `register_variant_rules`,
`ruleset_for`, `supported_rules`) to `sccp/variants.py` or `sccp/protocol/
variants.py`; leave the *implementations* (python-chess board factories, opening
book) in `sccp.chess.rulesets`, which registers them at import. Then `config`
depends on a leaf, `chess` depends on `config`, and the cycle is gone at both the
module and the package level. The `opening_line_fits` check belongs in
`VariantRules` as a method — the registry already owns "does this opening fit".
This is a mechanical move (one file split, one import rewrite) and worth doing
before more code adopts the current shape.

**Tests to add.** `test_config_imports_without_chess`:
`python -c "import sccp.config, sys; assert 'chess' not in sys.modules"`. Plus an
import-linter contract `sccp.chess.* -> sccp.config` only, never the reverse.

**Why the suite is green.** The import succeeds. Import cost and dependency
direction are not observable in a passing test, and every test already has
python-chess installed because the package declares it.

---

### D-10 (Medium) — One lock guards five writes; the rest of the node is shared mutable state

**Where.** `src/sccp/node/service.py:433` (`write_lock`), locked at `:716`,
`:1849`, `:1857`, `:1872`, `:1888`; unlocked shared fields at `:408` (`transcripts`),
`:409` (`beacons`), `:410` (`peers`), `:411` (`gossip`), `:438` (`syncing`), `:445`
(`_ratings`), `:447` (`_minted_subsidy_cache`), `:449` (`_finality_attestations`).

**What happens.** Every route in `node/api/` except two is a plain `def`
(`node/api/chain.py:31`, `:44`, `:57`, `:67`, …), so FastAPI runs it in the anyio worker
thread pool — **the node is genuinely multi-threaded**, not an event loop pretending
otherwise. Against that reality the synchronisation story is one `RLock` around five
methods:

```python
# locked: submit_finality_attestation :716, submit_transaction :1849,
#         faucet_request :1857, announce_proof :1872, ingest_block :1888
write_lock: threading.RLock = field(default_factory=threading.RLock, ...)
```

Everything else on the object is a bare dict or bool mutated by whichever thread
happens to be handling the request, while other threads iterate it. Three concrete
consequences, in order of how easy they are to hit:

**1. A derived cache can be stored under the wrong tip — permanently.**
`_rating_ledger` reads the tip hash twice:

```python
# node/service.py:1371-1375
cached = self._ratings
if cached is not None and cached[0] == self.chain.tip_hash:   # read 1
    return cached[1]
ledger = build_ledger(self.chain)                            # walks the chain
self._ratings = (self.chain.tip_hash, ledger)                 # read 2
```

A block that lands between the two reads is cached as if the ledger had been built
at the *new* tip, so the explorer serves pre-block ratings until the next block
changes the key again — and the docstring above it promises the opposite ("a cache
keyed by the tip hash cannot go stale"). `_minted_subsidy` (`:562-583`) has the same
shape: the key is read once (`:571`) and `main_chain()` is walked afterwards
(`:577`), so a reorg mid-walk is cached under the pre-reorg key. Both are one-line
fixes — read the tip once, build, then publish — but the design should not require
every future cache to rediscover that.

**2. A write path the lock does not cover.** `add_transcript` (`:1876-1884`)
assigns into `self.transcripts` with no lock, while `game()` (`:1515`) and
`match()` (`:1625`) iterate/read the same dict from request threads.
`dict.__setitem__` during `for transcript in self.transcripts.values()` (`:1835`) is
a `RuntimeError: dictionary changed size during iteration`, not a torn value. It is
latent today only because nothing in `src/` calls `add_transcript` — the method is an
unused library hook — which is itself worth knowing: `/v1/matches/{id}/transcript`
(`api/chess.py:94-97`) reads `service.transcript()`, and `transcripts` is never
populated, so that route answers 404 for every match a stock node serves. The first
caller of `add_transcript` (a relay, a witness bridge) inherits an unlocked data
race.

**3. A block is visible before the node is consistent with it.** `_ingest_block`
mutates the chain first and reconciles everything afterwards:

```python
# node/service.py:1926-1955
reorg = self.chain.add_block(block, now=now)     # new state is live
stored = self.chain.get(digest)
...
self.mempool.reset(self.chain.state)             # or rebroadcast(...)
for proof in block.proofs:
    self.mempool.remove_proof(proof.proof_id)
...
self._persist(stored)                            # SQLite last
```

Readers take no lock, so between `:1926` and `:1951` a `GET /v1/games` sees the
game in `chain.state.proofs` **and** still in `mempool.proofs` and lists it twice
(pending and settled) — `games()` builds both lists in one response (`:1585-1612`).
Between `:1926` and `:1955` the in-memory chain is ahead of SQLite, so a crash there
leaves the node serving a block it cannot restore: the mirror image of D-02, which is
the same window seen from the disk side.

**Impact.** Small windows, and most reads are safe for a reason worth stating: a
`State` is replaced, never mutated, so a reader holding `chain.state` has a consistent
snapshot (that copy-on-write discipline is one of the things the design gets right —
§2.3). The exposure is exactly the *mutable side tables* and the multi-read sequences
above, i.e. the half of the object the lock does not name. In-tree,
`witness/service.py:154`, `miner/matchmaker.py:576` and `bridge/orders.py:429` all
carry their own lock, so the pattern is understood; the node object — the process's
concurrency boundary — is the one place it is not applied uniformly.

**Remediation.** Make the boundary explicit instead of growing one lock:

1. Fix the two caches now (read the tip once, build, publish) and have
   `_ingest_block` persist *before* publishing to readers, so disk is never behind
   memory.
2. Guard `transcripts`, `beacons`, `peers` and `_finality_attestations` with the same
   `write_lock` — cheap, uncontended operations — or replace the shared dicts with the
   copy-on-write swap the ledger already uses.
3. Long term, one writer: an `apply` queue drained by the ingest thread, with request
   threads reading an immutable snapshot reference. That is also what makes D-01's
   per-block state retention unnecessary.

**Tests to add.** A threaded test that runs `GET /v1/games` and `POST /v1/blocks` in a
loop for a few seconds, asserting no `RuntimeError` and no duplicate game hash. A unit
test for `_rating_ledger` with a `Chain` wrapper that advances the tip on the second
`tip_hash` access, asserting the cached value matches the key it is stored under.

**Why the suite is green.** `TestClient` calls are synchronous, one at a time, so no
two threads are ever inside `NodeService` in a test; and the caches are exercised at
height ≤ 5, where a rebuild is free, so a stale cache is invisible.

---

### D-11 (Medium) — Two god objects hold the specification of the system

**Where.** `src/sccp/node/service.py` (2,257 lines, 84 methods) and
`src/sccp/chain/state.py` (1,917 lines, 72 methods).

**What happens.** `NodeService` is one dataclass that is at once: the ingest path
(`_ingest_block`, `apply_gossip`), the read model for nine route groups (blocks,
games, matches, ratings, accounts, epochs, difficulty, peers, status), the sync
engine (`sync_from`, `_pull_*`), the finality collector, the faucet, the order book
front end, the light-client server side, the abuse/limiter wiring and the derived
caches. `State` is one dataclass owning nineteen committed mappings — `accounts`,
`proofs`, `proof_ids`, `matches`, `miner_stats`, `epochs`, `availability`, `reveals`,
`witnesses`, `timeout_claims`, `difficulty`, `timestamps`, `minted`, `burned`,
`minted_assets`, `pools`, `htlcs`, `swap_commits`, `tokens` (`state.py:920-975`) —
plus the merkle tree (`_tree`), the cache-coherence protocol for it (`_dirty`,
`mark_*_dirty`, `_flush_dirty`), the snapshot format (`from_snapshot`,
`to_snapshot`) and the proof format (`state_proof`).

**Impact.** Three design costs, in increasing order of seriousness:

* **It cannot be exercised in pieces.** A test for the epoch roster has to stand up
  a `State` with accounts, params and a tree; a test for the games route has to
  stand up a `NodeService` with a chain, mempool, storage and clock. This is the
  structural reason so much of the suite uses *end-to-end* fixtures at height ≤ 5
  instead of unit-level ones — and why the O(height)/O(accounts) findings in this
  audit are invisible to it.
* **Nineteen maps and one hand-maintained invariant.** Every mutation of a committed
  leaf must call the matching `mark_*_dirty` so `state_root()` (via `_flush_dirty`,
  `state.py:1241-1257`) commits it. The rule is documented in a comment and defended
  by a leaf-count check that falls back to `mark_all_dirty()` (`:1213-1223`) — a
  good backstop, and the fact that it exists is the tell: a missed mark would be a
  silent root divergence, i.e. a chain split. Splitting the registries into their own
  versioned sub-objects (`EpochRegistry`, `TokenRegistry`, `PoolBook`, …) that each
  own their leaves would make "did you mark it?" a local question.
* **Every consumer learns everything.** Because the object is the only handle, a
  route handler reaches into whatever it needs, which is how a read route ends up
  walking the whole chain (D-07) or poisoning a cache (D-10). Narrow interfaces
  (`BlockReader`, `GameReader`) would make those costs visible at the call site.

The state side is harder to split than the node side, and the trie/dirty-set design is
genuinely careful — this is a "do it before it grows" finding, not a defect. The node
side is the easier win: most of the 84 methods are projections from `State` to a
`*View` model, and a `views.py` module taking `(params, state)` would take a third of
the file out of the concurrency boundary.

**Remediation.** Extract in this order: (1) `node/views.py` — the `*View` projections,
which are pure functions of state; (2) `node/sync.py` — `sync_from` and the pull
helpers, which do not need to be methods on the object that serves requests;
(3) `chain/registries.py` — the epoch/roster and token registries as leaf-owning
objects behind `State`. Each step shrinks the surface the lock has to cover.

**Tests to add.** Not a test but a guard: a `tests/architecture/` check on method count
per class and on file length, so the next 500 lines are a decision rather than a
reflex. The behavioural tests to add are the ones the split would *enable*: unit tests
for the registries with no `Chain` in sight.

**Why the suite is green.** Size is not a tested property, and end-to-end fixtures
make the coupling a feature: one object is convenient to assert against when the
assertion is "the route answers".

---

### D-12 (Low) — Wire types live in the `miner` package

**Where.** `src/sccp/witness/service.py:38` (`from sccp.miner.matchmaker import
ClockBundle, MatchView`), `src/sccp/node/miner.py:24`
(`from sccp.miner.block_builder import BlockBuilder, DrandAttestation`),
`src/sccp/miner/matchmaker.py:184` (`MatchView`), `:209` (`ClockBundle`).

**What happens.** Two model classes that are pure wire format and belong to no
particular role — `MatchView` (the public state of a session) and `ClockBundle`
(everything the relay observed about one match's clock, i.e. the
`clock_evidence.receipts` payload of a timeout claim) — are defined inside
`sccp/miner/matchmaker.py`, a 1,694-line HTTP relay application. Both subclass
`ProtocolModel`, so they are serialised into a witness-signed artefact and parsed by
consensus code; the *type* is protocol, the *file* is a server.

The direction is at least one-way — `sccp/miner` imports nothing from `sccp.node` —
so this is an inversion, not a cycle. But it is an expensive inversion:

```
$ .venv/bin/python -X importtime -c 'import sccp.witness.service'
... fastapi: 344 ms ... sccp.witness.service: 651 ms ... sccp.witness: 657 ms
```

The standalone witness — an attestation daemon that needs two pydantic models and an
ed25519 key — imports FastAPI because the models live next to a web app's routes.
`sccp.node.miner.py` likewise imports the miner package to build blocks, which is
defensible (it *is* mining) but means the block builder's type surface is a miner
concern rather than a chain concern.

**Impact.** Low, and mostly about dependency clarity rather than cost: for anyone
building the witness as a separate service, that edge drags the whole FastAPI tree in. It
also puts a *consensus-reachable* type (`ClockBundle` is the evidence a timeout claim is
judged on) in a file whose only other job is tournament scheduling, so a change to relay
routing and a change to a signed artefact are reviewed in the same module. Nothing is
broken today; what is lost is the ability to say "these types are protocol" and check it.

**Remediation.** Move `MatchView`, `ClockBundle` and any other `ProtocolModel`
defined in `matchmaker.py` to `sccp/protocol/match.py` (or `sccp/protocol/
models.py`, which already holds the other wire types), and re-export them from
`matchmaker` for compatibility. Same rule as D-08: a wire type is not an
implementation detail of whichever process happened to need it first, and an
import-linter contract (`sccp.witness`, `sccp.node` may not import `sccp.miner`) makes
it stick.

**Tests to add.** `test_witness_imports_without_a_web_framework` (the same
`sys.modules` check as D-08) once the models move.

**Why the suite is green.** The import resolves and the models validate; nobody
measures what a module drags in.

---

### D-13 (Low) — The process has no library entry point, so its concurrency is untested

**Where.** `src/sccp/cli/node.py:234-258` (`_start_peer_replication`), `:273-316`
(`_start_peer_discovery`), `:318-349` (`_start_node_miner`), `:370-397`
(`_serve_node`), `:400-407` (`_stop_worker`), `:409-713` (`node_run`);
`src/sccp/node/app.py:270` (`create_app`).

**What happens.** `create_app` builds an ASGI app and stops there — nothing in
`sccp.node` starts or stops a node. The supervisor lives in the CLI command: it
starts a peer-replication thread, a discovery thread, optionally an in-process
miner, hands the app to `uvicorn.run(..., proxy_headers=..., ssl_certfile=...)`, and
tears the threads down on exit. The two thread bodies are explicitly outside the
suite:

```python
# cli/node.py:240, :301
def replicate() -> None:  # pragma: no cover - runs in the node process
def loop() -> None:       # pragma: no cover - runs in the node process
```

and the serving path is tested by replacing the server:

```python
# tests/unit/cli/test_node.py:33-34
monkeypatch.setattr(uvicorn, "run", fake_run)
```

which is a reasonable way to test the *wiring* (`:24-39` asserts host, port and that
the app is a `FastAPI`) but necessarily skips everything that happens after the
socket opens.

**Impact.** The parts of the process this audit is most worried about are exactly the
parts with no test: a replication thread mutating `service.syncing` and calling
`sync_from` while request threads read (D-10), a discovery thread adding peers to
`PeerTable` concurrently with `/v1/peers`, a miner thread calling `ingest_block` on
its own schedule, and the shutdown path (a `daemon=True` thread reading storage while
`uvicorn` returns). None of it is reachable from a test without shelling out to a
subprocess, and none of it is reachable from a library user at all: an embedder who
wants a node inside their own process must re-implement `node_run`'s supervisor (or
copy 300 lines of it) and inherit the thread-unsafety by hand.

**Remediation.** Move the supervisor out of the CLI into `sccp/node/run.py` as
`serve(service, *, host, port, tls=..., peers=..., discovery=..., miner=...)` with an
explicit `stop()` and a `contextlib.ExitStack` for teardown; leave `node_run` as
argument parsing that calls it. Then the threads become testable in-process (start,
wait for one iteration with a `threading.Event`, assert, stop), and the TLS and
proxy decisions stay where they are but stop being CLI-only. Two of the three
`# pragma: no cover` markers can go away as a result.

**Tests to add.** `test_serve_starts_and_stops_its_workers`: build a service on a
devnet genesis, call `serve(..., port=0, discovery=None)` in a thread, poll
`/v1/status`, call `stop()`, assert every non-daemon thread joined and the port is
free. That single test covers the whole class of shutdown bugs this design currently
cannot see.

**Why the suite is green.** The code is genuinely excluded from coverage, by comment,
and the tests that exist assert on a mock of the transport rather than the process.

---

### D-14 (Medium) — Two different activation mechanisms, and the one the docs promise is not the one the code uses

**Where.** `docs/design/UPGRADE.md:11-16`, `:32-35`; `src/sccp/config.py:551`,
`:562`, `:594-611` (`balance_invariant_active`, `roster_recency_active`);
`src/sccp/chain/block.py:569` (`header.version != HEADER_VERSION`);
`src/sccp/chain/tx.py:1656`, `:1699`, `src/sccp/chain/state.py:1442`, `:1529`,
`:1542`; `src/sccp/node/service.py:588`, `:2075-2082`.

**What happens.** `UPGRADE.md` states the model in two sentences and then contradicts
it:

> | `NetworkParams` | `src/sccp/config.py`, frozen | every consensus constant is in one
> immutable object, so "which rules was this block built under" is answerable from the
> network id alone |
> …
> There is no on-chain activation-height field, and this page does not add one: a
> parameter change that needs an activation height is a `header.version` bump.
> — `UPGRADE.md:12-16`

The code does have activation heights, and they are **not** version bumps:

```python
# config.py:551, :562
balance_invariant_height: int | None = Field(default=None, ge=1)
roster_recency_height: int | None = Field(default=None, ge=1)

# config.py:594-611
def balance_invariant_active(self, height: int) -> bool:
    return self.balance_invariant_height is None or height >= self.balance_invariant_height
def roster_recency_active(self, height: int) -> bool:
    return self.roster_recency_height is None or height >= self.roster_recency_height
```

Two shipped rules (the fee-coverage invariant, the roster-recency pairing hint —
`IMPLEMENTATION_PLAN.md:85-86`) activate at a height that lives in a Python field.
`header.version` is unchanged (`HEADER_VERSION = 1`, `block.py:92`), and a header must
match it exactly (`block.py:569`), so the block that switches the rule on looks
identical to the block before it.

**Impact.** The activation height is **not committed by anything a node checks**. It
is not in the genesis document (which carries allocations, tokens and pools, not
`NetworkParams`), and it is not in the header, so two nodes on the same network with
the same `genesis_hash` can disagree about block 50,000 and no field in that block says
why. One node applies the fee rule, the other does not, and the divergence surfaces as
a validation error with no version signal — which is exactly the *silent* fork that
`UPGRADE.md:11` says `header.version` exists to prevent ("the switch that makes a hard
fork visible instead of silent"). `UPGRADE.md:32-36` handles this by process ("every
operator upgrades, then the network crosses the activation height") — which is a real
answer for a coordinated network, but it means the immutability claim in the same table
("which rules was this block built under is answerable from the network id alone") is
false for any rule gated this way: the network id no longer identifies the rule set.

The second half of the finding is that the version mechanism cannot be staged.
`version` is a single integer compared for equality, with no feature bits, so two
independent changes cannot be rolled out separately (both bump `1 -> 2`, and their
activation heights are indistinguishable in the header), and a node cannot advertise
"old rules, aware of new ones". Meanwhile `sync_from` will pull blocks from a peer
speaking any `protocol_version`: `/v1/status` publishes one (`node/service.py:588`) and the
pull path reads only `network` and `height` (`:2075-2082`), so a node with a stale
binary keeps syncing happily and only discovers the incompatibility at the activation
block.

**Remediation.** Pick one mechanism and put it where both nodes agree on it:

* Either commit the rule set: include a `rules_hash` (a digest of the consensus-relevant
  `NetworkParams` fields) in the genesis block header, so a node on a different rule
  set fails at *connect*, not at height N — cheap, and it makes the existing
  `*_active(height)` predicates safe.
* Or follow the documented mechanism and turn each activation into a
  `HEADER_VERSION` bump, keeping `NetworkParams` genuinely version-free.

Either way, `sync_from` should compare `protocol_version` (and the rules hash) against
its own before planning a pull, and `/v1/status` already publishes the field to compare.
If feature bits are wanted later, `version` should become a bitfield now, while the
only value in the wild is `1`.

**Tests to add.** `test_a_peer_on_another_rule_set_is_refused_at_sync`: two services
with different `balance_invariant_height`, `sync_from` the second from the first, assert
a refusal before any block is adopted. `test_the_rules_hash_is_in_the_genesis_header`
once the digest exists — it fails today because there is nothing to hash.

**Why the suite is green.** All three shipped networks leave both heights at `None`:

```
$ .venv/bin/python -c "from sccp.config import MAINNET, TESTNET, DEVNET; ..."
mainnet None None
testnet  None None
devnet   None None
```

and `tests/unit/test_chain_tx.py:177` asserts exactly that
(`assert DEVNET.balance_invariant_height is None`), so the suite pins the *off* state.
The predicates themselves are unit-tested by forcing a height through
`model_copy` (`test_chain_tx.py:159`, `test_chain_block.py:566`,
`test_chain_state.py:275`) — the gap is not the rule, it is the network-level
consequence: no test has two nodes with different rule sets meet, and no test would
notice if the genesis hash failed to commit the difference, because today nothing tries
to commit it.

---

### D-15 (Medium) — The `blocks.tip` column makes every block rewrite the whole chain to the WAL

**Where.** `src/sccp/chain/storage.py:66-85` (`_SCHEMA`), `:160-186` (`save_block`),
`:107` (`PRAGMA journal_mode=WAL`), `:196-215` (`prune_snapshots`),
`src/sccp/cli/chain.py:167-222` (`chain prune`).

**What happens.** The `blocks` table carries a `tip` flag in addition to
`meta.tip`, and `save_block` maintains it with a table-wide update:

```python
# chain/storage.py:180-186
if tip:
    self._connection.execute("UPDATE blocks SET tip = 0")     # every row
    self._connection.execute(
        "UPDATE blocks SET tip = 1 WHERE hash = ?", (stored.block_hash,)
    )
    self.set_meta("tip", stored.block_hash)
    self.set_meta("height", str(stored.height))
```

Nothing reads the column — `tip_hash()` reads `meta.tip` (`:277-279`) and there is no
`SELECT ... tip FROM blocks` anywhere in `src/`. So every accepted block rewrites
**every row of the blocks table**, in WAL mode, for a flag nobody consults. Measured
on a table of the same shape (`/tmp/tipcol.py`, on-disk WAL, `synchronous=NORMAL`):

```
  200 blocks,   4.1 MB: UPDATE tip=0   2.0 ms | wal after the update:  4.2 MB
 1000 blocks,  20.6 MB: UPDATE tip=0  22.9 ms | wal after the update: 20.7 MB
 2000 blocks,  41.2 MB: UPDATE tip=0  23.6 ms | wal after the update: 41.4 MB
```

The WAL after one update is exactly the size of the table — that is the write
amplification, and it scales linearly with chain length. A 1 GB chain writes ~1 GB to
the WAL **per block**, and the autocheckpoint then has to move it into the main file.

**Impact.** At mainnet's 600 s blocks this is sustained background I/O that buys
nothing and grows with the archive: an operator with a two-year chain is writing tens
of gigabytes per day to keep a dead boolean current, on the same disk as the block that
matters. On a 1 s devnet with a populated chain it is the dominant write. It also
doubles the blast radius of D-02: the crash window now includes a whole-table rewrite,
and a torn WAL makes the `tip` column disagree with `meta.tip` — which is precisely the
"second tip that can disagree" the column was presumably added to avoid.

Two smaller points belong in the same finding. `journal_mode=WAL` buys nothing today
because the store has one connection (`:102-104`) used from many threads; WAL's
advantage is concurrent readers, and there are none — the real reason it is set is
probably `synchronous=NORMAL` (safe enough under WAL, and faster). And nothing prunes
by default: `prune_snapshots` must be run by hand (`chain prune --snapshots`, default
`--keep 2`, `cli/chain.py:181`), so `snapshots` accumulates one full-state document per
`snapshot_interval` forever unless an operator notices. The docstring at `:185-189`
explains why block bodies are archival and should not be pruned — that reasoning is
sound; the absence of a *default* for snapshots is not.

**Remediation.** Three small changes, in order of payoff:

1. Delete the `tip` column and the two `UPDATE`s (`:180-184`); `meta.tip` already is the
   answer, is one row, and is what `restore_chain` checks. If a query ever needs "the
   tip block", `SELECT block_json FROM blocks WHERE hash = (SELECT value FROM meta WHERE
   key='tip')` costs nothing.
2. Keep the snapshot table bounded automatically: after `save_snapshot`, call
   `prune_snapshots(keep=max(2, snapshot_retention))`, or add a `snapshot_keep` to
   `NetworkParams` and honour it in `_persist` (`node/service.py:1965-1971`).
3. Drop `journal_mode=WAL` or document why it is there; with one connection it is a
   file-format choice, not a concurrency one.

**Tests to add.** `test_saving_a_block_does_not_rewrite_earlier_rows`: open a storage,
save 5 blocks, and assert `PRAGMA data_version` / a row-touch counter is unchanged for
earlier rows (or simply that `save_block` issues no statement mentioning `UPDATE blocks
SET tip` — a `sqlite3.Connection.set_trace_callback` assertion is the cleanest form).
`test_snapshots_are_bounded_by_default`.

**Why the suite is green.** Storage tests use `:memory:` databases of height ≤ 5, so the
whole-table update costs microseconds and the WAL never materialises; nothing asserts on
SQL trace, so a write that touches every row is invisible.

---

## 4. Capacity: what these findings add to `CAPACITY.md`

[`CAPACITY.md`](../design/CAPACITY.md) asks what a **block** costs and answers in
milliseconds. This audit asked what a **chain** costs and answered in megabytes. The
measurements agree; the conclusions do not, because they are about different
quantities.

### 4.1 The numbers that match

`CAPACITY.md` §1 records `State.copy()` at 0.7 / 6.6 / 128.7 ms for 1,000 / 10,000 /
50,000 accounts. Re-measured on this commit (A.6, three ledger shapes):

| Accounts | `CAPACITY.md` §1 | Bare accounts | With seats | With assets | Verdict |
| --- | --- | --- | --- | --- | --- |
| 1,000 | 0.7 ms | 1.38 ms | 0.74 ms | 0.48 ms | agrees within 2× (sub-millisecond noise) |
| 10,000 | 6.6 ms | 12.34 ms | 8.21 ms | 8.81 ms | agrees within 1.3× / 1.9× |
| 50,000 | 128.7 ms | 93.41 ms | 92.75 ms | 95.08 ms | agrees; `CAPACITY.md` is conservative |

Same shape, same slope of roughly 1.9 µs per account, and the 50,000-account row — the
one that matters — reproduces within 3 % across shapes and runs. The 1,000-account row
is where the noise lives: repeat runs move it by a factor of two, and nothing in the
argument depends on it.

Nothing in §1 is wrong, and the `state_root` numbers it prides itself on (a root that
does not grow with the ledger) hold up: the per-proof context rebuild in §4.3 below is
the only term that grows with the ledger per *proof*, and it is not in this table
because it is not part of the copy.

### 4.2 Where the accounting stops short

§1 closes with the right diagnosis — "the binding term is now the copy … and is the next
thing to make incremental" — but prices the copy only as CPU per block. The same copy is
also **retained**: `Chain.add_block` keeps the produced `State` for every block, forever
(D-01). An object that costs 92 ms once costs 20.1 MiB of RSS for the life of the node;
per mainnet day that is 2.8 GiB at 50,000 accounts, per year 1.0 TiB, against a time
cost of 0.02 % of a block interval. The 92 ms is affordable, the 20 MiB is not — so the
remediation `CAPACITY.md` recommends (a journal with undo entries, or copy-on-write
accounts) is right, but the reason is retention, not block time. Removing the copy from
the hot path *and* keeping the states would save nothing that matters.

Put the two costs side by side for one fully-used mainnet year (52,560 blocks):

| Resource | One year at mainnet parameters | Binding? |
| --- | --- | --- |
| Block bodies ≤ 1 MiB (`max_block_bytes`) | ≤ 51 GiB on disk | no — a normal bootstrap-sized block is 45 KB, so ~2.2 GiB realistically |
| Retained states at 50,000 accounts | 1.0 TiB of RSS | **yes, by three orders of magnitude** |
| Retained states at 1,000 accounts | 20 GiB of RSS | yes, on any small host within weeks |

The storage design is sound; the memory design is the one that cannot reach mainnet.
D-01 is the only capacity finding that needs a design change rather than a parameter.

### 4.3 Proofs, `k`, and `max_pgn_bytes`

§2 concludes that proofs are not the binding term, and §3 that `max_block_bytes` is the
real per-block ceiling. Both hold; two sharpenings belong next to them.

**The per-proof cost is not flat.** `_proof_context` rebuilds three ledger-wide indexes
*inside* the per-proof loop (D-05). Measured against the shipped parameters (A.6, one
rebuild per proof):

| Accounts | Settled games | `public_keys()` | `known_game_hashes()` | `known_proof_ids()` | Total |
| --- | --- | --- | --- | --- | --- |
| 1,000 | 1,000 | 0.06 ms | 0.01 ms | 0.01 ms | **0.08 ms** |
| 10,000 | 20,000 | 0.56 ms | 0.33 ms | 0.31 ms | **1.20 ms** |
| 50,000 | 100,000 | 3.95 ms | 2.19 ms | 1.91 ms | **8.05 ms** |

At `k_max = 10` on a 50,000-account chain with 100,000 settled games, one block spends
~80 ms rebuilding indexes that cannot change while the block is being validated, on top
of ten verifications. (Repeat runs put the 50,000-account total between 8.0 and 8.7 ms,
so treat the per-block figure as ~80–90 ms; the growth curve, which is the point, is
stable.) Against a 600 s block interval that is still noise, so §2's
conclusion survives — but the term is linear in the ledger and in `k`, so D-05 belongs in
§2 as the shape of the cost, and in the DoS discussion as the part an attacker
amplifies.

**`max_pgn_bytes` and `max_block_bytes` are exactly 4:1.** 262,144 × 4 = 1,048,576, so
four maximum-length proofs fill a block. At `k_max = 10` the *mean* proof must stay
under ~105 KB for the block to fit. That sharpens §3's "the parameter to revisit is
`max_pgn_bytes`, not `k_max`": `k` is not merely bounded in practice by block size, it
is bounded at four worst-case proofs, and the shipped `k_max = 10` is reachable only for
proofs a quarter of the maximum length.

### 4.4 The gaps `CAPACITY.md` §4 lists

§4 names three things not yet measured. This audit closes two of them, and in both cases
the measurement is a defect rather than a number:

| §4 gap | What this audit measured | Finding |
| --- | --- | --- |
| "Memory and disk" | 0.4 / 3.9 / 20.1 MiB retained per block (A.2); the WAL grows by the whole table on every block (A.4) | D-01, D-15 |
| "A block at the `k` ceiling" | still open — nothing in the suite builds a ten-proof block | D-05 predicts ~80–90 ms + 10 × verification at 50,000 accounts |
| "Sustained throughput" | still open — needs the soak in §4.5 | — |

### 4.5 The soak in `IMPLEMENTATION_PLAN.md` §2.1

The 72-hour run in §2.1 is the right instrument, and the arithmetic says it will find
D-01 within hours: testnet targets 30 s blocks (`config.py:740`), so 72 hours is 8,640
blocks, and each retained state is 0.4 MiB at 1,000 accounts — ~3.4 GiB of RSS growth
over the run, ~33 GiB at 10,000 accounts. But §2.1's metric list ("height, peer count,
mempool depth, relay sessions and faucet grants") omits **RSS** and **database size**,
which are precisely the two quantities this audit predicts will fail first. Add both and
the soak becomes a capacity measurement instead of a smoke test.

Record the parameters alongside the result, too: testnet ships `k_max = 5`,
`snapshot_interval = 200` and a 30 s target, against mainnet's 10, 100 and 600 s. A soak
that passes at testnet parameters says nothing about the mainnet constants unless the
difference is written down next to it.

---

## 5. What to fix, in what order

Fifteen findings, three of them High. The order below is by *cost of being wrong later*,
not by severity: cheap fixes come first where they also make the next measurement
honest, and expensive ones come first where deferring them makes the code larger.

### 5.1 P0 — before the next public testnet

| # | Action | Closes | Effort | What breaks if it waits |
| --- | --- | --- | --- | --- |
| 1 | Bound retained state: keep states for a `state_window` and replay to reconnect a branch | D-01 | ~1 day | RSS is O(height × accounts); the 72-hour soak either OOMs or runs on a ledger too small to be evidence |
| 2 | Real transactions around each logical write (`BEGIN IMMEDIATE` … `COMMIT`) and a self-healing `restore_chain` | D-02 | ~½ day | A power cut leaves a database that refuses to start, recoverable only by deleting it |
| 3 | Delete `blocks.tip` and the table-wide `UPDATE` that maintains it | D-15 | ~1 hour | Every block writes the whole chain to the WAL |
| 4 | Either announce blocks and transactions to peers, or delete the claim that the node does | D-03 | 1–2 days | A transaction reaches a miner only if the client posted it there; "two or more independent miners" cannot work |
| 5 | Carry the variant registry in `context_from_document` | D-04 | ~½ day | `sccp verify proof` rejects proofs the chain accepts |
| 6 | Hoist `_proof_context` out of the per-proof loop | D-05 | ~1 hour | Negligible at mainnet, a cheap amplification on devnet |

Items 1–3 are independent and together are under two days of work. Item 1 changes a
class of behaviour (`main_chain`, `get`, reorg replay), so it should land while the code
that depends on it is still small.

### 5.2 P1 — before mainnet

| # | Action | Closes |
| --- | --- | --- |
| 7 | Serve `block_at_height` from an index (`blocks(height)`, or `meta` plus a range scan) instead of walking parents | D-07 |
| 8 | Either restore from the latest snapshot and replay only the tail, or delete the snapshot path and say startup is a replay | D-06 |
| 9 | Feature bits in `header.version`, and activation heights committed by the header or the genesis hash | D-14 |
| 10 | Move the wire types (`MatchView`, `ClockBundle`, peer DTOs) into `sccp/wire`, then drop `light → node` | D-08, D-12 |
| 11 | Extract the runtime from `cli/node.py` into a library entry point | D-13 |

Item 9 is a protocol change and needs its own document; it should land **before** any
`*_height` is ever set on a shipped network, because the fields exist, the predicates
consult them, and nothing commits them.

Item 11 is not cosmetic: it is what makes item 12 testable.

### 5.3 P2 — quality

| # | Action | Closes |
| --- | --- | --- |
| 12 | Give every mutable structure its own lock, or put one guarded façade in front of `NodeService` | D-10 |
| 13 | Split `NodeService` and `State` along the seams in D-11 (finality, faucet, ingest, indexing) | D-11 |
| 14 | Stop importing `chess` from `config` on the hot path (function-level import or a ruleset descriptor) | D-09 |

### 5.4 Sequencing, and three things not to do

* **D-13 before D-10.** Lock discipline cannot be tested through a `# pragma: no cover`
  CLI path; the concurrency test has to be able to construct the runtime directly.
* **D-01 before D-06/D-07.** Retention decides what `get`, `main_chain` and reorg replay
  may assume. Doing the index first means writing it against a data model that is about
  to change.
* **D-12 before D-08.** Moving the wire types is one mechanical change that fixes both
  the `miner` package's ownership of wire DTOs and half of the `light → node` edge.
* **Do not add pruning for block bodies.** `storage.py:185-189` is right: a pruned body
  cannot be re-served to a peer or an explorer. Only snapshots are a cache.
* **Do not raise `k_max` before `max_pgn_bytes`.** Four maximum-length proofs already
  fill a 1 MiB block (§4.3).
* **Do not wire `protocol_version` into `sync_from` on its own.** Today it is the
  constant `1`; checking it without a version to negotiate is theatre. It belongs with
  item 9.

---

# Appendix A — reproductions

Every number in this document comes from one of the scripts below, run from the
repository root with `.venv/bin/python` against this commit. They use the shipped
classes rather than replicas, except A.4, which reproduces the schema `Storage` creates
because driving real `StoredBlock`s through a thousand-block database is slower than the
thing being measured.

## A.1 The package graph

Static AST walk — no import of the code, so it runs in under a second and cannot be
confused by an import side effect.

```python
import ast, collections, pathlib

root = pathlib.Path("src/sccp")
mods = {}
for path in sorted(root.rglob("*.py")):
    rel = path.relative_to(root).with_suffix("")
    name = ".".join(rel.parts)
    if name.endswith(".__init__"):
        name = name[:-9]
    mods[name] = path

edges = collections.defaultdict(set)
for name, path in mods.items():
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level:
                parts = name.split(".")[:-node.level] + (node.module.split(".") if node.module else [])
            else:
                parts = (node.module or "").split(".")
            target = ".".join(parts)
            if target.startswith("sccp"):
                edges[name].add(target[5:].lstrip("."))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("sccp"):
                    edges[name].add(alias.name[5:])

pkg = collections.defaultdict(collections.Counter)
for src, targets in edges.items():
    for target in targets:
        if target:
            pkg[src.split(".")[0]][target.split(".")[0]] += 1
print("PACKAGE EDGES (from -> to: count)")
for source in sorted(pkg):
    inner = ", ".join(f"{t}({c})" for t, c in sorted(pkg[source].items()) if t != source)
    print(f"{source:12s} -> {inner}")
print(f"\nMODULES COUNT: {len(mods)}")
```

Output (the table in §2.1 is this, re-sorted by depth):

```
PACKAGE EDGES (from -> to: count)
__init__     -> version(1)
bridge       -> config(2), crypto(2), errors(4), protocol(1), serialization(1)
chain        -> chess(4), config(10), crypto(7), errors(12), protocol(18), serialization(9)
chess        -> config(4), errors(7), protocol(2), serialization(2)
cli          -> bridge(3), chain(15), chess(4), config(10), crypto(10), devnet(1), errors(8),
                miner(9), node(7), protocol(7), serialization(1), token_notes(3), wallet(6),
                witness(1)
config       -> chess(1), errors(1), serialization(1)
crypto       -> config(2), errors(4), serialization(4)
devnet       -> chain(3), chess(1), config(1), crypto(2), errors(1), miner(3), node(2),
                protocol(2), transport(1), wallet(1)
light        -> chain(5), config(2), crypto(1), errors(3), node(1), protocol(3), serialization(1)
miner        -> chain(12), chess(7), config(5), crypto(8), errors(5), protocol(12),
                serialization(2), wallet(2)
node         -> bridge(5), chain(16), chess(1), config(5), crypto(7), errors(10), light(4),
                miner(1), protocol(11), ratings(1), serialization(1), version(2), wallet(1)
protocol     -> chess(6), config(5), crypto(6), errors(8), serialization(6)
ratings      -> chain(1), errors(1)
serialization -> errors(1)
token_notes  -> config(1)
transport    -> errors(1)
version      -> errors(1)
wallet       -> chain(5), chess(1), config(1), crypto(2), errors(1), protocol(3)
witness      -> config(1), crypto(2), errors(1), miner(1), protocol(2)

MODULES COUNT: 101
```

(Long lines are re-wrapped here for page width; the script prints one line per package.)

A depth-first search over the *module* graph reports no cycle. A search over the
*package* graph finds exactly two, both of them the ones §2.1 names: `node → light → node`
(`node` imports `light` 4 times, `light` imports `node` once) and `config → chess → config`.

## A.2 What one retained state costs

`tracemalloc` snapshot diff around `State.copy()`, with the source state built first and
collected, so the measured bytes are what the *copy* retains (the shared trie is not
re-charged). Accounts are the real `Account` model with every field a live account uses.

```python
import gc, time, tracemalloc

from sccp.chain.state import Account, State
from sccp.config import MAINNET


def base(n: int) -> State:
    accounts = {
        f"acct{i:06d}": Account(
            balance=10**9,
            nonce=3,
            public_key="ab" * 32,
            registered_until_epoch=42,
            engine="stockfish-17",
        )
        for i in range(n)
    }
    return State(params=MAINNET, height=1000, accounts=accounts)


def measure(n: int, copies: int) -> None:
    state = base(n)
    state.state_root()
    gc.collect()
    tracemalloc.start()
    before = tracemalloc.take_snapshot()
    started = time.perf_counter()
    kept = [state.copy() for _ in range(copies)]
    elapsed = time.perf_counter() - started
    gc.collect()
    current, _peak = tracemalloc.get_traced_memory()
    after = tracemalloc.take_snapshot()
    tracemalloc.stop()
    total = sum(stat.size_diff for stat in after.compare_to(before, "lineno"))
    print(
        f"accounts={n:>6} copies={copies:>4} "
        f"copy={elapsed / copies * 1000:8.3f} ms  "
        f"traced={current / 1e6:8.1f} MB  per_copy={total / copies / 1024:9.1f} KB"
    )
    del kept


for accounts, copies in ((1_000, 200), (10_000, 50), (50_000, 10)):
    measure(accounts, copies)
```

Output:

```
accounts=  1000 copies= 200 copy=   4.021 ms  traced=    82.3 MB  per_copy=    401.8 KB
accounts= 10000 copies=  50 copy=  38.894 ms  traced=   202.5 MB  per_copy=   3954.2 KB
accounts= 50000 copies=  10 copy= 193.174 ms  traced=   211.2 MB  per_copy=  20628.9 KB
```

Two caveats, both in the direction of *understating* the problem:

* the `copy=` times are inflated by tracing itself (roughly 2×); the audit-quotable
  timings are the untraced ones in §4.1, which are what `CAPACITY.md` measures;
* the fixture has no `proofs`, `proof_ids` or `matches`, so it measures a state with a
  ledger and no settled games. Real states grow with every settled game (D-01), which is
  why the table in §3 is a lower bound.

The `per_copy` and `traced` columns reproduce exactly on re-run — they are byte
counts — while the `copy=` times move by ~10 % run to run (a second run gave 3.58 /
35.33 / 196.39 ms). That is why the retained-memory figures in D-01 and §4.2 are
quoted from `per_copy` and the timed figures are rounded.

Reproduce the scaling with the shape of the ledger varied (seats registered, assets
issued) via A.6; all three shapes land within 3 % of each other at 50,000
accounts (93.4 / 92.8 / 95.1 ms), so the copy is dominated by the account dict and not
by any one container.

## A.3 The torn tip write

Fault model: the `INSERT OR REPLACE INTO blocks` at `storage.py:167-178` commits, and the
`set_meta("tip", …)` at `:185` does not — a crash, `SIGTERM`, or the OOM killer landing
between them. With `isolation_level=None` there is no transaction spanning the two, so
this state is reachable by construction (D-02).

```python
from pathlib import Path

from sccp.chain.chain import Chain
from sccp.chain.genesis import faucet_keypair, load_genesis
from sccp.chain.mempool import Mempool
from sccp.chain.storage import Storage, persist_chain, restore_chain
from sccp.config import DEVNET
from sccp.errors import StorageError
from sccp.miner.block_builder import BlockBuilder

block, state = load_genesis(Path("genesis/devnet.json"), DEVNET)
keypair = faucet_keypair("devnet")
stamp = DEVNET.genesis_timestamp or 1_700_000_000


def extend(chain: Chain, timestamp: int) -> None:
    pool = Mempool(params=DEVNET, tip_state=chain.state, book=chain.book)
    built = BlockBuilder(params=DEVNET, chain=chain, mempool=pool, keypair=keypair).build(
        timestamp=timestamp
    )
    chain.add_block(built)


# A chain at height 1, persisted and consistent.
chain = Chain(params=DEVNET, genesis_block=block, genesis_state=state)
extend(chain, stamp + 1)
storage = Storage("/tmp/poc_torn_tip.db")
persist_chain(chain, storage)
print(f"after persist_chain: height {chain.height}, meta.tip={storage.tip_hash()[:12]}...")

# The fault: block 2's row is written, its tip/height meta update is not.
extend(chain, stamp + 2)
storage.save_block(chain.tip, tip=False)
print(f"torn write: {storage.block_count()} block rows, meta.tip still {storage.tip_hash()[:12]}...")

try:
    restore_chain(DEVNET, block, state, storage)
except StorageError as exc:
    print(f"restore_chain refuses to start: StorageError: {exc}")

# The same fault on the first block ever written: no tip was recorded, so the
# consistency check at storage.py:395-400 has nothing to compare and cannot fire.
fresh = Storage("/tmp/poc_torn_tip_fresh.db")
genesis_only = Chain(params=DEVNET, genesis_block=block, genesis_state=state)
extend(genesis_only, stamp + 1)
fresh.save_block(genesis_only.tip, tip=False)
print(f"fresh db: {fresh.block_count()} block row(s), meta.tip={fresh.tip_hash()}")
print(f"restore_chain accepted it silently, height {restore_chain(DEVNET, block, state, fresh).height}")
```

Output:

```
after persist_chain: height 1, meta.tip=ef69338f19f3...
torn write: 3 block rows, meta.tip still ef69338f19f3...
restore_chain refuses to start: StorageError: stored tip ef69338f19f3... is not the
    heaviest block (28d5bf406603...); the database is inconsistent
fresh db: 1 block row(s), meta.tip=None
restore_chain accepted it silently, height 1
```

(Hashes truncated here; the run prints them whole.)

The second case is the one worth noting: the check at `:395-400` only fires when
`meta.tip` *exists*. If the crash lands on the first block a node ever persists,
`stored_tip` is `None`, the check is skipped, and the node starts on a store whose tip
was never recorded — the same fault, silently accepted. A self-healing
`restore_chain` (walk to the heaviest block, rewrite `meta`, log loudly) fixes both
cases; a `BEGIN IMMEDIATE` … `COMMIT` around the write makes the first case unreachable.

## A.4 The `blocks.tip` write amplification

`Storage`'s `blocks` table as `_SCHEMA` creates it (`storage.py:71-78`), filled with
20 KB payloads — an ordinary block body — then the two statements `save_block` runs for
every tip (`:180-184`), timed on a real file with the same pragmas `Storage` sets
(`journal_mode=WAL`, `synchronous=NORMAL`).

```python
import json, os, sqlite3, time

SCHEMA = """
CREATE TABLE blocks(
    hash TEXT PRIMARY KEY, height INTEGER NOT NULL, parent_hash TEXT NOT NULL,
    chain_work TEXT NOT NULL, block_json TEXT NOT NULL, tip INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def build(rows: int, payload_bytes: int) -> sqlite3.Connection:
    path = os.environ.get("TIP_BENCH_PATH", ":memory:")
    if path != ":memory:" and os.path.exists(path):
        os.unlink(path)
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.executescript(SCHEMA)
    payload = json.dumps({"pad": "0" * payload_bytes})
    connection.execute("BEGIN")
    for index in range(rows):
        connection.execute(
            "INSERT OR REPLACE INTO blocks(hash, height, parent_hash, chain_work,"
            " block_json, tip) VALUES(?, ?, ?, ?, ?, 0)",
            (f"{index:064x}", index, f"{index - 1:064x}", "1", payload),
        )
    connection.execute("COMMIT")
    return connection


def timed(connection, statement, args=()) -> float:
    started = time.perf_counter()
    connection.execute(statement, args)
    return (time.perf_counter() - started) * 1000.0


for rows, payload_bytes in ((200, 20_000), (1_000, 20_000), (2_000, 20_000)):
    connection = build(rows, payload_bytes)
    megabytes = connection.execute("PRAGMA page_count").fetchone()[0] * 4096 / 1e6
    clear = timed(connection, "UPDATE blocks SET tip = 0")
    mark = timed(connection, "UPDATE blocks SET tip = 1 WHERE hash = ?", (f"{rows - 1:064x}",))
    meta = timed(connection, "INSERT OR REPLACE INTO meta(key, value) VALUES('tip', 'y')")
    print(f"{rows:5d} blocks, {megabytes:6.1f} MB: UPDATE tip=0 {clear:7.1f} ms | "
          f"UPDATE tip=1 {mark:6.1f} ms | meta {meta:5.1f} ms")
    wal = os.environ["TIP_BENCH_PATH"] + "-wal"
    if os.path.exists(wal):
        print(f"        wal after the update: {os.path.getsize(wal) / 1e6:.1f} MB")
    connection.close()
```

Output (`TIP_BENCH_PATH=/tmp/tipbench.db`):

```
  200 blocks,   4.1 MB: UPDATE tip=0   2.0 ms | UPDATE tip=1  0.1 ms | meta 0.0 ms
        wal after the update:  4.2 MB
 1000 blocks,  20.6 MB: UPDATE tip=0  22.9 ms | UPDATE tip=1  0.1 ms | meta 0.0 ms
        wal after the update: 20.7 MB
 2000 blocks,  41.2 MB: UPDATE tip=0  23.6 ms | UPDATE tip=1  0.1 ms | meta 0.0 ms
        wal after the update: 41.4 MB
```

The two facts to take from it: the `UPDATE` grows with the table, and the WAL it leaves
behind is *exactly the table*. On the same data the `meta` write is 0.0–0.1 ms because
it touches one row. That is the whole argument for D-15 in two columns.

The WAL sizes above reproduce byte for byte on re-run; the `UPDATE` timings do not —
a second run gave 4.5 / 20.7 / 25.7 ms, and the 1,000-block row is the noisiest because
SQLite's checkpoint lands differently each time. The growth with table size is the
finding; the individual milliseconds are indicative.

## A.5 What is not reproduced here

* The `import` cost numbers in D-08 and D-09 come from `python -X importtime`, which is
  wall-clock sensitive and was run on an idle machine; treat them as order-of-magnitude.
* The 2,257-line `NodeService` and 1,917-line `State` counts in D-11 are `wc -l` plus a
  `grep -c '    def '` on this commit.
* Nothing in this appendix measures a *network*. Every number is one machine, one
  process, no peers — which is the same caveat `CAPACITY.md` §4 carries, and the reason
  §4.5 argues for the soak.

## A.6 The two §4 tables: copy cost and proof-context rebuild

The §4.1 and §4.3 numbers come from two short probes. Neither drives a chain: they
build a `State` of a chosen shape, take the median of three timings, and stop. That is
enough, because both findings are about how a cost *scales*, not about a block.

Copy cost by ledger shape (§4.1, untraced — this is the table `CAPACITY.md` is compared
against):

```python
import statistics, time

from sccp.chain.state import Account, State
from sccp.config import MAINNET


def build(n: int, shape: str) -> State:
    accounts = {}
    for i in range(n):
        address = f"acct{i:06d}"
        if shape == "bare":
            accounts[address] = Account(balance=10**9, nonce=0)
        elif shape == "seat":
            accounts[address] = Account(
                balance=10**9,
                nonce=0,
                public_key="ab" * 32,
                registered_until_epoch=42,
                engine="stockfish-17",
            )
        else:  # funded + assets
            accounts[address] = Account(balance=10**9, nonce=0, assets={"zqwx": 5})
    state = State(params=MAINNET, height=1000, accounts=accounts)
    state.state_root()
    return state


for shape in ("bare", "seat", "assets"):
    for n in (1_000, 10_000, 50_000):
        state = build(n, shape)
        samples = []
        for _ in range(3):
            start = time.perf_counter()
            state.copy()
            samples.append(time.perf_counter() - start)
        print(f"{shape:>6} {n:>6} accounts: copy {statistics.median(samples) * 1e3:8.2f} ms")
```

Output:

```
  bare   1000 accounts: copy     1.38 ms
  bare  10000 accounts: copy    12.34 ms
  bare  50000 accounts: copy    93.41 ms
  seat   1000 accounts: copy     0.74 ms
  seat  10000 accounts: copy     8.21 ms
  seat  50000 accounts: copy    92.75 ms
assets   1000 accounts: copy     0.48 ms
assets  10000 accounts: copy     8.81 ms
assets  50000 accounts: copy    95.08 ms
```

The 50,000-account row is stable: a second run on the same machine gave
92.40 / 93.44 / 96.05 ms, within 3 % of the numbers above. The 1,000-account row is
noise — a second run gave 5.15 / 0.65 / 0.48 ms — and nothing in the argument reads it.

Proof-context cost by ledger size (§4.3, and the table D-05 quotes). `state.proofs` is
filled with keys only, because `known_game_hashes` is `frozenset(self.proofs)` — the
rebuild cost is the set construction, not the proof bodies:

```python
import statistics, time

from sccp.chain.state import Account, State
from sccp.config import MAINNET


def build(accounts: int, games: int) -> State:
    pool = {
        f"acct{i:06d}": Account(
            balance=10**9, nonce=0, public_key="ab" * 32, registered_until_epoch=42
        )
        for i in range(accounts)
    }
    state = State(params=MAINNET, height=1000, accounts=pool)
    for i in range(games):
        digest = f"{i:064x}"
        state.proofs[digest] = None  # keys only: known_game_hashes reads keys
        state.proof_ids[digest] = digest
    state.state_root()
    return state


def timed(fn, n=3):
    samples = []
    for _ in range(n):
        start = time.perf_counter()
        fn()
        samples.append(time.perf_counter() - start)
    return statistics.median(samples) * 1e3


for accounts, games in ((1_000, 1_000), (10_000, 20_000), (50_000, 100_000)):
    state = build(accounts, games)
    keys = timed(state.public_keys)
    seen_games = timed(state.known_game_hashes)
    seen_proofs = timed(state.known_proof_ids)
    variants = timed(state.variant_params)
    total = keys + seen_games + seen_proofs + variants
    print(
        f"accounts={accounts:>6} games={games:>7}  "
        f"public_keys={keys:7.2f}ms  game_hashes={seen_games:7.2f}ms  "
        f"proof_ids={seen_proofs:7.2f}ms  variants={variants:5.2f}ms  "
        f"per_proof={total:7.2f}ms"
    )
```

Output:

```
accounts=  1000 games=   1000  public_keys=   0.06ms  game_hashes=   0.01ms  proof_ids=   0.01ms  variants= 0.00ms  per_proof=   0.08ms
accounts= 10000 games=  20000  public_keys=   0.56ms  game_hashes=   0.33ms  proof_ids=   0.31ms  variants= 0.00ms  per_proof=   1.20ms
accounts= 50000 games= 100000  public_keys=   3.95ms  game_hashes=   2.19ms  proof_ids=   1.91ms  variants= 0.00ms  per_proof=   8.05ms
```

`variant_params` is 0.00 ms because `MAINNET` ships no token variants; on a chain with
registered tokens the same call walks them, which is the term in D-04 that the offline
context has no way to reproduce.

