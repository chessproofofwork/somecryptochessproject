# Next steps and improvement areas

> Status: protocol v1 through release 0.49.0 is implemented -- the chain, the
> relay, the engine miner, the hybrid wallet, the browser wallet and explorer,
> variant assets, the native DEX and the HTLC bridge. This is a forward-looking
> engineering document. It lists the work still needed, in priority order, and
> the areas where the current implementation should be improved. Wire formats
> and consensus rules are normative in [`PROTOCOL.md`](PROTOCOL.md); the
> adversary analysis is in [`THREAT_MODEL.md`](THREAT_MODEL.md); the design the
> release train followed is in [`BIG_PICTURE.md`](BIG_PICTURE.md); the bond and
> reward analysis is in [`ECONOMICS.md`](ECONOMICS.md).


---

## 1. Current baseline

The reference implementation covers the full wallet-to-block path:

- Hybrid Ed25519 + ML-DSA-65 keys (the only scheme), version-1 bech32 addresses
  over the full digest, encrypted keyfiles and mnemonic backup -- and the same
  keyfile ported to the browser, which imports the one `sccp wallet new` writes.
- PGN validation, canonical game hashing, opening-book selection and UCI engine
  abstraction, with offline `sccp verify pgn`.
- Commit/reveal beacons, deterministic pairing, signed match certificates,
  timed relay sessions and offline `sccp verify proof`.
- Account ledger, transfers, fees, bonds, registration, availability, blocks,
  difficulty retargeting, fork choice, reorg handling and SQLite persistence
  with snapshot-checked replay.
- Custom token assets: Chess960 proofs mint C960, an ordinary registered token
  with its own supply counter, cap and halving schedule beside native ZQWX.
- The native DEX (`create_pool`, `add_liquidity`, `remove_liquidity`, `swap`
  with `min_amount_out`) and the ETH↔SCCP HTLC bridge (`htlc_lock`,
  `htlc_claim`, `htlc_refund`, `contracts/EthHtlc.sol`, a signed
  off-consensus order book in `bridge/orders.py` and the `sccp bridge` command
  group).
- FastAPI node, signed gossip, peer scoring, pull-sync and a node-side proof
  settler.
- Unattended engine miner with `--variant`, block builder, in-process devnet and
  the complete `sccp` command surface (`wallet`, `verify`, `matchmaker`, `node`,
  `miner`, `witness`, `chain`, `devnet`, `faucet`, `dex`, `bridge`).
- The web app in `src/web`: an explorer (blocks, transactions, accounts, games
  with their full PGN and proof, ratings) and a browser wallet that creates,
  restores, opens, funds, sends and exports the CLI's keyfile, plus DEX and
  Bridge pages, served beside a landing page from the hosted origins. The
  legacy Play route is hidden and unsupported.
- A funded six-miner testnet (four fixed seats plus two traffic-owned role seats)
  with a public faucet, deterministic bootstrap, Docker Compose stack, automated
  deploy workflow and operator runbooks. The stack still resets on every deploy.

The remaining work is about operational confidence, closing the gap between the
DEX design and the shipped transaction set, removing trusted edges and preparing
a mainnet decision. It is not a continuation of the protocol build.

### 1.1 Delivered since this page was written

These were listed here as next steps when the testnet was at 0.12.0. They have
shipped, and are recorded so the lists below stay honest.

| Work | Shipped | Where |
| --- | --- | --- |
| Read-only UI and block explorer | 0.19.0–0.28.0 | `src/web`; hosted at `https://app.proofofchess.com`; blocks, transactions, accounts, games (full PGN and proof), ratings, DEX and Bridge pages |
| Browser wallet with in-tab signing | 0.22.0–0.29.0 | `src/web/src/views/Wallet.tsx`, `lib/keys.ts`, `lib/tx.ts`; the keyfile picker landed in 0.29.0 |
| Custom token assets and Chess960 settlement | 0.23.0, 0.25.0, 0.27.0 | `config.py: c960_token`, `chain/tx.py`, `chain/block.py`, `miner --variant token-<ticket>` |
| Native DEX | 0.24.0 | `chain/dex.py`, `/v1/pools`, `src/web/src/views/dex`, `sccp dex` |
| ETH↔SCCP HTLC bridge and signed order book | 0.24.0 | `chain/tx.py` (HTLC appliers), `bridge/`, `contracts/EthHtlc.sol`, `src/web/src/views/bridge`, `sccp bridge` |
| Genesis premine and testnet bootstrap | 0.25.0 | `genesis/`, `docs/setup/TESTNET_DEPLOYMENT.md` |
| Hosted app, landing page and split origins | 0.26.0 | `.github/workflows/deploy-explorer.yml`, `docs/setup/EXPLORER_DEPLOYMENT.md` |
| Priority 1 hardening (DEX clearing, engine pins, storage, peers, provenance, resilience) | 0.46.0 | `chain/dex.py: clear_pool`, `chain/tx.py: plan_swaps`, `chess/fetch.py: networks`, `chain/storage.py: prune_snapshots`, `node/p2p.py: peer_bucket`, `node/discovery.py`, `node/provenance.py`, `miner/engine_miner.py: RelayPool`, `docs/design/ECONOMICS.md` |
| Commit-reveal swaps and multi-publisher seed lists | 0.48.0 | `chain/dex.py: swap_commitment`, `chain/tx.py: _validate_swap_commit`, `chain/state.py: SwapCommitment`, `wallet/service.py: build_swap_commit`, `sccp dex swap --private`, `node/discovery.py: SeedList.publisher`, `docs/operations/PEER_DISCOVERY.md` |

---

## 2. Next steps

### 2.1 Priority 0 — prove the testnet in operation

| Work | Why it matters | Done when |
| --- | --- | --- |
| **Run a continuous public testnet** | The current Compose stack is a deterministic demo that resets on every deploy. A real testnet needs rolling chain state and repeatable miner participation. | A hosted chain runs for at least 72 hours with two or more independent miners, survives restarts and publishes blocks throughout. |
| **Add metrics and alerting** | Height, peer count, mempool depth, relay sessions and faucet grants are currently observed through logs and ad-hoc HTTP calls. | Node and relay expose Prometheus metrics; a dashboard and alerts cover stalled height, peer loss, relay failure, mempool growth and faucet abuse. |
| **Run failure and soak drills** | Unit and integration tests cannot expose clock drift, disk growth, restart races or long-lived peer behaviour. | A documented drill exercises node restart, relay restart, partition/heal, reorg, disk pressure and clock skew; results and fixes are published. |

The explorer part of this priority is done (section 1.1): a hosted read-only UI
serves the public testnet and every game page shows the proof that settled it.
What it still lacks is an indexer -- account history is a bounded scan over
`GET /v1/blocks` -- and any automated UI test, so it is not yet something an
operator can trust without looking.

### 2.2 Priority 0 — remove trusted operational edges

| Work | Why it matters | Done when |
| --- | --- | --- |
| **Automate timeout-claim submission** (done) | The ledger, clock evidence and local claim verification exist, and `sccp miner run` now signs the claim, submits it to `--node` by default, retries it through the shared nonce sequence, and queues the proof that finalises it. | A flagged timed game produces and submits a claim without operator intervention; the engine-miner test covers submission and proof construction, and `tests/unit/test_chain_timeout.py` covers dispute and finalisation. |
| **Pin a drand quicknet verifier** (done, 0.49.0) | `drand_used = 1` could only be verified when a caller injected a verifier. Without the pinned BLS12-381 check, production beacons could not rely on drand. | `protocol/drand.py` pins quicknet's chain hash and 96-byte G2 public key and checks `e(sig, G2) * e(-H(SHA256(u64(round))), pk) == 1` with `py_ecc` imported lazily; malformed input returns `False` and a missing backend raises `DrandUnavailableError`. `sccp verify proof` injects `QUICKNET_VERIFIER`, so drand beacons verify offline and bad ones fail with "does not verify against the pinned chain key"; `tests/unit/test_drand.py` holds four real quicknet rounds and `tests/unit/cli/test_verify.py` covers accept, bad signature and wrong round end to end. The chain still derives pure commit/reveal beacons: wiring `epoch_beacon`, the miner and `connect_block` to fetch and require a signature is separate. |
| **Persist faucet limits** | Faucet cooldowns and client quotas are in memory and reset with the node. | Limits survive restarts and are shared by all node workers; abuse tests cover concurrent requests and restart behaviour. |

### 2.3 Priority 1 — harden the system

| Work | Why it matters | Done when |
| --- | --- | --- |
| **Close the DEX execution gaps** (done, 0.46.0) | The design (`BIG_PICTURE.md` §6.2) called for a `deadline_height`, a single clearing price per pool per block and an optional commit-reveal swap; the shipped `swap` applied in transaction order inside the block and carried only `min_amount_out`, so ordering moved a later swap's price and a delayed swap never expired. | `deadline_height` (bounded to 1,000 blocks) and per-pool clearing landed in 0.46.0 (`chain/dex.py: clear_pool`, `chain/tx.py: plan_swaps`, computed once per block before any transaction); an order below its `min_amount_out` is cancelled. `PROTOCOL.md` §10.7 is normative; `BIG_PICTURE.md` §6.2 and `THREAT_MODEL.md` §4 are updated; `tests/unit/test_dex.py` and `tests/property/test_swap_auction.py` pin ordering, pro-rata and reserve invariants. The privacy half landed in 0.48.0 as an opt-in `swap_commit`/`swap` pair (§10.8, `tests/unit/test_swap_commit.py`); it changes what a mempool reveals, not how a block clears. |
| **Audit the Ethereum bridge contract** | `contracts/EthHtlc.sol` holds counterparty funds and has had no external review or published static-analysis run. | An external audit covers `EthHtlc.sol` (timelocks, preimage handling, ether rejection, absence of an owner/upgrade path), a Slither-class scan is published, and findings are closed before mainnet use. **Cannot be closed in-tree; still open.** |
| **Decide on automated market making** (decided, 0.46.0) | `sccp mm` and `sccp miner --auto-sell` were in the original plan and are not built. | Decided: no quoter ships. `BIG_PICTURE.md` §7.6 and this plan say liquidity is operator-supplied, and the DEX/bridge docs describe the manual flows. A future quoter needs an inventory cap and a kill switch before it touches real funds. |
| **Calibrate bonds and rewards** (analysis done, measurement open) | Bond sizes are policy choices, not measured security parameters. | `docs/design/ECONOMICS.md` relates bond size, quota, subsidy and `k` to attack cost, including the self-play return arithmetic and the parameter changes that would matter. The remaining half is measurement: the 30-day testnet run must confirm or refute that return before mainnet values are frozen. |
| **Populate roster diversity fields** (done, off chain) | `funder`, `subnet` and `asn` existed but nothing filled them, so pairing diversity was a heuristic over empty data. | `node/provenance.py` derives `funder` from the first non-faucet transfer and `subnet`/`asn` from the registered endpoint (opt-in resolution, bundled ASN table); `NodeService.epoch` serves them without changing `roster_root`. `tests/unit/test_provenance.py` covers the derivation, and `tests/unit/test_pairing.py` shows same-funder accounts being separated. |
| **Pin engine artefacts completely** (done, 0.46.0) | The binary SHA-256 was committed, but NNUE networks were not pinned. | `data/engines.json` declares `network_mode` and pins every external network file; the fetcher verifies and extracts them; the certificate fingerprint folds network digests in; `sccp miner run --require-pinned-engine` refuses an unpinned profile or a mismatched network. Embedded-net builds are covered by the archive digest; `PROTOCOL.md` §5 documents the policy. |
| **Add storage lifecycle controls** (done, 0.46.0) | The node keeps the full chain and every stored PGN. | `sccp chain storage` reports database/body/snapshot sizes, `sccp chain prune --snapshots --keep N` bounds snapshots (the only cache), `sccp chain export-pgn` writes one file per proof, and `docs/operations/DATA_LOSS.md` carries the retention rule and a restore rehearsal. Block bodies and PGNs are archival and never pruned, by decision. |
| **Harden peer networking** (done, 0.46.0) | HTTP gossip had no discovery and no encryption, and the pre-mainnet audit found the node could be stopped by an oversized body, an unverified `peer` envelope or a full table. | Resource exhaustion stayed closed; added peer-table diversity caps (per host and per /24 or /64), hardened private/mapped/zoned checks, a bounded orphan pool, paged pull-sync over `GET /v1/blocks/bodies` with a 16-request budget, `--peer-file`, a low-peer warning, TLS on the listener with a refusal of plaintext non-loopback binds, and opt-in `--discover` with a vetted, IP-pinned dialer. `PROTOCOL.md` §14.3-14.5, `THREAT_MODEL.md` §4 and `TLS_AND_DNS.md` are updated. |
| **Improve miner and relay resilience** (done, 0.46.0) | A miner reconnected, retried and handled multiple relays only as far as tests covered. | `RelayPool` fails over to configured fallbacks only on transport/5xx failures (`--relay-fallback`), the miner re-bases a match after a relay restart instead of refusing it, and duplicate joins/moves are refused. `tests/unit/test_relay_resilience.py` covers restarts, stale sessions, clock steps, duplicates and multiple endpoints. |
| **Expand adversarial and property tests** (done for this pass) | The suite was strong on protocol edges but light on multi-node timing and resource exhaustion. | `tests/property/test_swap_auction.py` pins the auction's invariants under random batches; `tests/adversarial/test_reorg_mempool.py` covers orphan rebroadcast and TTL expiry; `tests/adversarial/test_resource_bounds.py` pushes the peer table, orphan pool, gossip cache and mempool past their bounds. |


### 2.4 Priority 2 — mainnet readiness

| Work | Why it matters | Done when |
| --- | --- | --- |
| **Freeze mainnet parameters** | `wins_required`, bonds, maturity and claim window are provisional. | A reviewed parameter set, genesis document and published genesis hash are tagged and reproduced from a clean checkout. |
| **Commission external review** | The protocol and code have not been independently audited. | Consensus, cryptography, wallet handling and the proof/clock lifecycle have an external review; findings are closed or documented. |
| **Decide the economics** | Reward variance, pooling, draw incentives and bond sizing are unresolved. | A published economic model states the intended miner behaviour, attack costs and why the chosen parameters are acceptable. |
| **Rehearse operations** | Mainnet operations need runbooks that have been exercised under failure. | Incident, upgrade, key-rotation, backup/restore and genesis-ceremony runbooks are rehearsed and timed. |
| **Make the launch decision** | Testnet success does not automatically justify mainnet. | An explicit go/no-go record covers audit results, soak data, legal/licensing review and the option to remain testnet-only. |

---

## 3. Areas for potential improvement

### 3.1 Protocol and consensus

- **Finality.** Cumulative work is the only fork-choice rule. Bonded finality,
  checkpoints or a finality gadget would reduce deep-reorg risk.
- **Upgrade signalling.** Header version plus activation height is minimal; a
  documented upgrade and rollback process is still needed.
- **Light clients.** `state_root` and `roster_root` are committed but there is no
  SPV or light-client verifier.
- **Block and fee policy.** Block capacity, fee market and proof-count limits
  have not been stress-tested.
- **Removed quality layer.** There is no `challenge`, `panel_vote` or quality
  summary any more, so there is no appeal rule or ballot penalty to design: the
  layer was built, exercised on a testnet and removed (`PROTOCOL.md` 9.2,
  `WHITEPAPER.md` 16.7). Any quality opinion belongs off chain, against a
  published recipe, with no consensus weight.


### 3.2 Quality and game integrity

- **Quality is not arbitrated.** Nothing on chain compares a move to an engine
  line, so a "too weak to count" rule cannot be enforced (`PROTOCOL.md` 9.2). An
  off-chain indexer is the only place a quality signal can live, and it must pin
  its engine build, options and NNUE weights to be comparable at all.
- **Result evidence.** A checkmate or time forfeit can settle on one seat's
  signature plus the matching board or clock evidence, while a resignation or a
  draw needs both seats, because those attest intent rather than a position
  (`protocol/transcript.py`). Nothing separates a fabricated resignation from a
  real one: that is self-play, priced by the bond and by pairing diversity.
- **Engine provenance.** Binary hashes help, but a repacked cheating engine and
  unpinned networks remain outside the current guarantee.

### 3.3 Economics

- **Reward variance.** Draws earn nothing and `k` wins are required; small
  miners may wait a long time between payouts. Pooling and smoothing are open.
- **Bond sizing.** Registration, witness and timeout bonds need a measured
  relationship to expected rewards and attack cost.
- **Draw incentives.** A small consolation could reduce reckless play, but may
  also subsidise low-quality games.
- **Faucet abuse.** Testnet limits are in memory and unauthenticated; a public
  faucet needs persistent quotas or a stronger gate.
- **Supply and halving.** Mainnet subsidy, halving and the supply cap are
  documented in [`ECONOMICS.md`](ECONOMICS.md), but the schedule has not been
  calibrated against a long testnet run.

### 3.4 Networking and operations

- **Peer discovery.** Static peers are the default and the documented process
  (`--peer`, `--peer-file`); opt-in seed discovery (`--discover`) resolves a
  small seed list through a vetted, IP-pinned dialer. What is still missing is a
  seed list operated by more than one party, peer-exchange into the dial set,
  and any outbound gossip pusher: a node still propagates only what clients send
  it and what its peers pull.
- **Transport security.** The API has no transport authentication. The node now
  serves TLS directly (`--tls-cert`/`--tls-key`) and refuses a plaintext bind on
  a non-loopback interface unless `--i-terminate-tls-elsewhere` says a proxy is
  in front. A deployment that exposes the node without either is still a
  misconfiguration; `docs/operations/TLS_AND_DNS.md` covers the proxy side.
- **Rate limiting.** Every write route, including `/v1/gossip`, has a per-client
  token bucket, a per-route body cap and bounded replay concurrency; reads and a
  caller that rotates addresses still need a deployment-level budget.
- **Data growth.** Full PGNs and block bodies accumulate indefinitely **by
  design**: they are archival and the node serves them. State snapshots are the
  only cache and `sccp chain prune --snapshots --keep N` bounds them;
  `sccp chain storage` is the growth metric and `sccp chain export-pgn` keeps a
  second copy outside the database. A node that wants to stop serving history
  needs a distinct "pruned node" role, which does not exist.
- **Observability.** Metrics, tracing and structured alerting are the largest
  operational gaps. The explorer polls the REST API; it is a read-only view, not
  a monitoring system, and it keeps no history of its own.
- **Multi-relay operation.** Proofs are portable, but running and switching
  relays is not yet a first-class workflow.


### 3.5 Developer experience and assurance

- **Specification drift.** `PROTOCOL.md`, the OpenAPI fixture and the code must
  change together. `tests/unit/test_whitepaper_coverage.py` pins the transaction
  and API tables, and `test_docs_addresses.py` and `test_docs_block_pacing.py`
  pin selected prose, but no test walks the guides end to end.
- **Load and soak testing.** The default suite is fast and deterministic but
  does not measure throughput, latency or long-run memory use.
- **Browser UI assurance.** `src/web` is covered by vitest (26 files, 244 tests
  at 0.46.0) with a stub DOM, which catches builder and rendering regressions but
  never opens a real file dialog or talks to a live node. There is no Playwright
  or devnet end-to-end run, so "create a wallet, fund it, send, export the
  keyfile, open it with the CLI" is exercised by hand (see `BIG_PICTURE.md` §4.5).
- **Fuzzing.** Expand fuzzing beyond PGNs to transactions, blocks, gossip
  envelopes, pool swaps and HTLC payloads.
- **Release automation.** Version checks exist; reproducible builds, signed
  images and provenance attestations do not.
- **Documentation.** Keep operator guides current as the testnet moves from a
  reset-on-deploy demo to a persistent network.

---

## 4. Working agreements

Every change should still meet the following bar:

- Tests at the right layer; `make check` green.
- Wire-format or consensus changes update `docs/design/PROTOCOL.md` in the same change.
- Consensus changes include a golden-chain update and a migration note.
- New dependencies are justified in the change description.
- README and operator instructions remain accurate; broken instructions are a
  bug.
- A release has a version bump, a changelog entry and a reproducible validation
  command.

Before any mainnet launch:

- External review closed.
- Economic model and mainnet parameters published.
- A continuous testnet run of at least 30 days completed.
- Genesis hash published and reproduced independently.
- Incident, upgrade and key-rotation runbooks rehearsed.
- Legal and licensing review completed, or an explicit decision made to remain
  testnet-only.

