# Next steps and improvement areas

> Status: protocol v1 through release 0.80.9 is implemented -- the chain, the
> relay, the engine miner, the hybrid wallet, the browser wallet and explorer,
> variant assets, the native DEX and the HTLC bridge. This is a forward-looking
> engineering document. It lists the work still needed, in priority order, and
> the areas where the current implementation should be improved. Wire formats
> and consensus rules are normative in [`PROTOCOL.md`](PROTOCOL.md); the
> adversary analysis is in [`THREAT_MODEL.md`](THREAT_MODEL.md); the historical bond
> and slash analysis is in [`BONDS.md`](BONDS.md); what a block costs is measured in
> [`CAPACITY.md`](CAPACITY.md); the upgrade and rollback procedure is in
> [`UPGRADE.md`](UPGRADE.md); the design the
> release train followed is in [`BIG_PICTURE.md`](BIG_PICTURE.md); the reward and
> bond analysis is in [`ECONOMICS.md`](ECONOMICS.md).

---

## 1. Current baseline

The reference implementation covers the full wallet-to-block path:

- Hybrid Ed25519 + ML-DSA-65 keys (the only scheme), version-1 bech32 addresses
  over the full digest, encrypted keyfiles and mnemonic backup -- and the same
  keyfile ported to the browser, which imports the one `sccp wallet new` writes.
- PGN validation, canonical game hashing, opening-book selection and UCI engine
  abstraction, with offline `sccp verify pgn`.
- Commit/reveal beacons with the pinned drand quicknet verifier, deterministic
  pairing, signed match certificates, timed relay sessions and offline
  `sccp verify proof`.
- Account ledger, transfers, fees, bonds, registration, availability, blocks,
  difficulty retargeting, fork choice, reorg handling and SQLite persistence
  with snapshot-checked replay.
- Witness-quorum clock checkpoints, timeout claims, disputes and slash evidence,
  with `sccp witness`.
- Custom token assets: Chess960 proofs mint C960, an ordinary registered token
  with its own supply counter, cap and halving schedule beside native ZQWX.
- The native DEX (`create_pool`, `add_liquidity`, `remove_liquidity`, `swap`
  with `min_amount_out` and `deadline_height`, and the opt-in `swap_commit`
  reveal) and the ETH↔SCCP HTLC bridge (`htlc_lock`, `htlc_claim`,
  `htlc_refund`, `contracts/EthHtlc.sol`, a signed off-consensus order book in
  `bridge/orders.py` and the `sccp bridge` command group).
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
- A funded four-miner testnet (two standard seats, two Chess960) with a public
  faucet, deterministic bootstrap, Docker Compose stack,
  automated deploy workflow and operator runbooks. The stack still resets on
  every deploy.

Both defects the 2026-12-03 audit found -- C-01, a fee no validator charged
against a covered balance, and H-02, a take that locks no ETH and never expired
-- closed in 0.56.0. The remaining work is operational confidence, audit and
measurement, and the mainnet decision. It is not a continuation of the protocol
build.

### 1.1 Delivered since this page was written

Every row below was a next step on this page first (it was written at 0.12.0).
Recording the release that shipped it is what lets section 2 list only what is
still open.

| Work | Shipped | Where |
| --- | --- | --- |
| Read-only UI and block explorer | 0.19.0–0.28.0 | `src/web`; hosted at `https://app.proofofchess.com`; blocks, transactions, accounts, games (full PGN and proof), ratings, DEX and Bridge pages |
| Browser wallet with in-tab signing | 0.22.0–0.29.0 | `src/web/src/views/Wallet.tsx`, `lib/keys.ts`, `lib/tx.ts`; the keyfile picker landed in 0.29.0 |
| Custom token assets and Chess960 settlement | 0.23.0, 0.25.0, 0.27.0 | `config.py: c960_token`, `chain/tx.py`, `chain/block.py`, `miner --variant token-<ticket>` |
| Native DEX | 0.24.0 | `chain/dex.py`, `/v1/pools`, `src/web/src/views/dex`, `sccp dex` |
| ETH↔SCCP HTLC bridge and signed order book | 0.24.0 | `chain/tx.py` (HTLC appliers), `bridge/`, `contracts/EthHtlc.sol`, `src/web/src/views/bridge`, `sccp bridge` |
| Genesis and testnet bootstrap (no mainnet premine) | 0.25.0 | `genesis/`, `docs/setup/TESTNET_DEPLOYMENT.md`; mainnet genesis allocates nothing and the bond-free design is in `docs/design/NO_BOND.md` |
| Hosted app, landing page and split origins | 0.26.0 | `.github/workflows/deploy-explorer.yml`, `docs/setup/EXPLORER_DEPLOYMENT.md` |
| Automated timeout-claim submission | 0.34.0 | `miner/engine_miner.py` signs the claim, submits it to `--node` by default, retries it through the shared nonce sequence and queues the proof that finalises it (`--no-submit-timeout-claims` keeps the manual path); `tests/unit/test_chain_timeout.py` covers dispute and finalisation |
| Priority 1 hardening (DEX clearing, engine pins, storage, peers, resilience) | 0.46.0 | `chain/dex.py: clear_pool`, `chain/tx.py: plan_swaps`, `chess/fetch.py: networks`, `chain/storage.py: prune_snapshots`, `node/p2p.py: peer_bucket`, `node/discovery.py`, `miner/engine_miner.py: RelayPool`, `docs/design/ECONOMICS.md` |
| Decision: no automated market maker | 0.46.0 | Liquidity stays operator-supplied (`BIG_PICTURE.md` §7.6); a future quoter needs an inventory cap and a kill switch before it touches real funds |
| Commit-reveal swaps and multi-publisher seed lists | 0.48.0 | `chain/dex.py: swap_commitment`, `chain/tx.py: _validate_swap_commit`, `chain/state.py: SwapCommitment`, `wallet/service.py: build_swap_commit`, `sccp dex swap --private`, `node/discovery.py: SeedList.publisher`, `docs/operations/PEER_DISCOVERY.md` |
| Pinned drand quicknet verifier | 0.49.0 | `protocol/drand.py` pins the chain hash and the 96-byte G2 public key and is injected by `sccp verify proof`; four real quicknet rounds are pinned in `tests/unit/test_drand.py` |
| Beacon-only pairing; the registration `endpoint` removed (consensus) | 0.58.0 | `protocol/pairing.py: _violates` reads only the cooldown window; `chain/tx.py` and `chain/state.py` drop the endpoint from `register`, `register_witness`, `update_registration`, `Account` and `WitnessRecord`; `node/provenance.py`, `data/asn_table.json` and `--resolve-endpoints` are deleted; `docs/design/WHITEPAPER.md` 10.5 and `PROTOCOL.md` 7 say why |
| drand as a network parameter | 0.50.0 | `config.py: drand_chain` (mainnet and testnet `quicknet`, devnet off) plus the chain's `period_seconds` and `genesis_time`, `chain/block.py: _check_drand` enforces it in both directions and the opening block carries `drand_round`/`drand_signature`, `node/drand.py` verifies before caching, `GET /v1/drand/{round}` proxies a verified round, `sccp node run --drand-url`; `tests/unit/test_drand_consensus.py`, `tests/unit/test_node_drand.py` |
| Audit C-01 and H-02 | 0.56.0 | `chain/tx.py: CLOSES_HTLC`, the fee-coverage check in `validate_transaction` and its repeat in `apply_transaction`; `config.py: balance_invariant_height`, `chain/state.py: repair_negative_balances`, applied by `chain/block.py` at that height; `chain/storage.py: _cached_state`; `bridge/orders.py: retire_swaps`, `MAX_TAKES_PER_TAKER`, take expiry and the book's own lock; `node/service.py: _verify_take_lock`, `_retire_settled_takes`; the remaining audit findings and why they are open are in `docs/audits/DEEPSEEK_AUDIT_12_3_26.md` Appendix B |
| Opponent-cooldown pairing hint | 0.57.0 | `chain/state.py: recent_opponents`, filled by `State.open_epoch` and gated by `config.py: roster_recency_height`; `chain/block.py: _proof_context` carries it into `verify_pairing`, so the relay's pairing and the block's are the same computation; `tests/unit/test_chain_mempool.py`, `tests/unit/test_verification.py`, `tests/unit/test_chain_state.py` pin the coupling |
| The cooldown settles the pairing's way (consensus) | 0.59.0 | `chain/block.py: check_proof` no longer tests `MinerStats.last_opponent_epoch`; the window is the epoch record's `recent_opponents`, which `verify_pairing` re-derives inside `verify_win_proof`, so a rematch the round cannot avoid settles and `sccp verify proof` returns the node's verdict; `PROTOCOL.md` 7/12.2, `WHITEPAPER.md` 10.1/12.4/16.3 and `THREAT_MODEL.md` restated; `tests/unit/test_chain_cooldown.py` settles one across a boundary |
| The opponent cooldown removed; pairing is the beacon's alone (consensus) | 0.63.0 | `protocol/pairing.py` drops `_violates` and the seat swap, `protocol/verification.py` stops threading a roster hint, `config.py` drops `opponent_cooldown` and `roster_recency_height`, `chain/state.py` drops `MinerStats.last_opponent_epoch` and `State.recent_opponents()`, `chain/block.py` stops writing them; `genesis/*.json` and the pinned `genesis_hash` values regenerated, `tests/fixtures/openapi.json` and `src/web/src/types.ts` follow the roster view; `PROTOCOL.md` 7/11/12.2, `WHITEPAPER.md` 10.1/10.4/10.5/12.2/12.4/16.2/16.3, `ECONOMICS.md`, `THREAT_MODEL.md` and `README.md` restated; `tests/unit/test_chain_cooldown.py` deleted |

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

`sccp miner run` submits timeout claims itself (0.34.0) and the drand verifier
is pinned (0.49.0) and now enforced by the network (0.50.0); both are recorded in
section 1.1. One in-memory limit is left:

| Work | Why it matters | Done when |
| --- | --- | --- |
| **Persist faucet limits** | Faucet cooldowns and client quotas are in memory and reset with the node. | Limits survive restarts and are shared by all node workers; abuse tests cover concurrent requests and restart behaviour. |

### 2.3 Priority 1 — harden the system

The 0.46.0 hardening rows this section carried -- DEX clearing, engine pins, the
storage lifecycle, peer hardening and relay resilience -- are recorded in
section 1.1. The findings of the 2026-12-03 audit
([`DEEPSEEK_AUDIT_12_3_26.md`](../audits/DEEPSEEK_AUDIT_12_3_26.md)) mostly
closed in 0.56.0: both of its top findings are fixed, each with a test that pins
the new behaviour, and Appendix B of that report maps every finding to its change
and its test. Three are still open, and none of them is a reason to delay a public
testnet -- two are scheduled consensus upgrades and one is a wallet-side refusal:

| Work | Why it matters | Done when |
| --- | --- | --- |
| **Close L-03: bound a liquidity deposit** | `add_liquidity` names two amounts and no minimum, so a deposit mined after the pool's ratio moved is a donation to the other LPs. The swap path has `min_amount_out`; this one has nothing. | `min_shares` is in `ALLOWED[TxType.ADD_LIQUIDITY]` and checked by `_validate_add_liquidity` (refused as slippage, with the reason added to the stable vocabulary in `PROTOCOL.md` section 10), the wallet fills it with a tolerance, and a test deposits against a moved pool and sees the deposit refused. |
| **Close L-04: retire a settled HTLC record** | A closed lock stays in the state trie forever, so the trie grows with every swap and a lock may name any future height. | A closed record is prunable after a retained window, gated on a height like C-01's repair, with the proof story for a pruned lock written down in `PROTOCOL.md`. |
| **Close I-07: refuse a lock that names its own sender as beneficiary** | Such a lock strands its own amount: nobody but the depositor can claim it. | The CLI and the browser wallet both refuse to build it, and `sccp bridge` says why. |

What is left after those three needs work outside this tree: an external audit
and the measurement a long testnet run provides.

| Work | Why it matters | Done when |
| --- | --- | --- |
| **Audit the Ethereum bridge contract** | `contracts/EthHtlc.sol` holds counterparty funds and has had no external review or published static-analysis run. | An external audit covers `EthHtlc.sol` (timelocks, preimage handling, ether rejection, absence of an owner/upgrade path), a Slither-class scan is published, and findings are closed before mainnet use. **Cannot be closed in-tree; still open.** |
| **Calibrate bonds and rewards** (analysis done, measurement open) | Bond sizes are policy choices, not measured security parameters. | `docs/design/ECONOMICS.md` relates bond size, quota, subsidy and `k` to attack cost, including the self-play return arithmetic and the parameter changes that would matter. The remaining half is measurement: the 30-day testnet run must confirm or refute that return before mainnet values are frozen. |

### 2.4 Priority 2 — mainnet readiness

| Work | Why it matters | Done when |
| --- | --- | --- |
| **Decide the post-quantum signature shape** | Both signature legs are lattice-based (Ed25519 + ML-DSA-65), so one family carries the whole post-quantum guarantee, and a hash-based third leg is cheapest before genesis (`THREAT_MODEL.md` §6; audit [`PQ-01`](../audits/POST_QUANTUM_REVIEW_12_9_26.md)) | **Decided 2026-12-09, for 0.76.0:** genesis ships on `0x01` and the leg is a priced migration (`PQ_MIGRATION.md`), with the re-check below. This row has to be settled *before* the freeze, not after: the answer changes the genesis document, so freezing first would pin a hash the decision can invalidate. |
| **Freeze mainnet parameters** | `wins_required`, maturity and claim window are provisional. | A reviewed parameter set, regenerated genesis document and published genesis hash are tagged and reproduced from a clean checkout. The signature-shape decision above is re-read at this point -- if a pinned, reviewed SLH-DSA binding has landed, the leg goes in and the freeze waits for it; if not, the freeze proceeds on the recorded waiver. |
| **Commission external review** | The protocol and code have not been independently audited. | Consensus, cryptography, wallet handling and the proof/clock lifecycle have an external review; findings are closed or documented. |
| **Decide the economics** | Reward variance, pooling, draw incentives and bond sizing are unresolved. | A published economic model states the intended miner behaviour, attack costs and why the chosen parameters are acceptable. |
| **Rehearse operations** | Mainnet operations need runbooks that have been exercised under failure. | Incident, upgrade, key-rotation, backup/restore and genesis-ceremony runbooks are rehearsed and timed. |
| **Make the launch decision** | Testnet success does not automatically justify mainnet. | An explicit go/no-go record covers audit results, soak data, legal/licensing review and the option to remain testnet-only. |

[`MAINNET_BLOCKERS.md`](MAINNET_BLOCKERS.md) is this section's executable form: it turns each row
above into a gate with a "done when" a stranger can check, and adds the four items this table did not
name — bridge testing, token-creation testing, the country restriction and the sanctions screening
that the "legal/licensing review" half of the launch decision actually consists of.

---

## 3. Areas for potential improvement

### 3.1 Protocol and consensus

- **Finality.** Implemented (rationale in [`NO_BOND.md`](NO_BOND.md) §4): an
  epoch-boundary checkpoint is attested by roster seats, 2/3 of win weight
  finalises it, a node refuses to reorg below it, and a proven double-signature
  forfeits the seat's unvested rewards and bans it (`chain/finality.py`,
  `BlockHeader.finality`,
  `State.finalized_height`, `/v1/finality`, `/v1/status`). The build order was
  the one required here: attestations and the collection route existed before
  the header field. `reorg_depth` remains a separate confirmation-depth policy;
  finality no longer depends on it.
- **Upgrade signalling.** Header version plus activation height is still minimal,
  but the procedure is written down in [`UPGRADE.md`](UPGRADE.md): what a version
  bump means, the devnet → testnet → mainnet rehearsal, moving the pinned hashes
  in the same commit, the field-removal pattern, and why rollback is only safe
  before the activation height.
- **Light clients.** Done in 0.54.0: `sccp.light` keeps headers and proofs and no
  ledger -- it verifies every header after the pinned genesis against the retarget
  schedule (`light/headers.py`), and checks a state or body merkle proof against a
  root it derived itself (`light/client.py`, `GET /v1/headers`,
  `/v1/state/proof/{key}`, `/v1/body/proof/{txid}`). 0.55.0 gave the two proof
  reads their own rate limit and made the retarget window one function both sides
  call. What a light client still cannot do is decide chess legality: that needs
  the PGN replay only a full node performs, so a wallet that needs it runs a node
  or reads a game endpoint.
- **Block and fee policy.** [`CAPACITY.md`](CAPACITY.md) records what has been
  measured: `state_root` costs one leaf per *changed* key (~10 ms for a
  200-account block at 50,000 accounts) instead of 514.7 ms to rebuild every
  leaf, a real bootstrap block connects in well under a millisecond, and the
  block-size cap has 23× headroom. That measurement is why `MAINNET.k_max` is
  *not* capped in this pass: the binding limit is `max_pgn_bytes`, and capping `k`
  would remove the retarget's only lever. Since then `max_pgn_bytes` is the bound
  that binds: 16,384 bytes on every network, with a proof's PGN required to be its
  canonical transcript and `NetworkParams` refusing a cap its `k_max` quota cannot
  fit (`CAPACITY.md` 3). `max_games_per_block` is gone --
  declared, validated, served, and read by nothing -- so the payload now rejects
  it (`PROTOCOL.md` 10.2). The incremental `state_root` is done (0.53.0); the
  remaining linear term is `State.copy()`, which still clones every account per
  connected block (129.8 ms at 50,000), and that is what the capacity table now
  points at.
- **Drand-attested beacons.** Done: `drand_chain` is a network parameter, so a
  drand network's opening block carries the round its own median time past
  derives and the signature is checked against the pinned quicknet key before it
  is mixed into `B_e` (`PROTOCOL.md` 6). The rule is closed in both directions,
  the miner fetches with retry and never falls back, and a node proxies a
  verified round for miners with no egress. Testnet runs it to rehearse the path
  before mainnet; at `seal_bits = 0` it rehearses the mechanism, not the
  anti-grinding property.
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
  real one: that is self-play, priced by engine cost and by the onboarding
  reserve's inflow rather than by a fee each identity pays
  (`README.md` §3.3, `docs/design/ONBOARDING.md` §7).
- **Engine provenance.** The certificate records the binary and the network
  digests the miner loaded, and `--require-pinned-engine` refuses to start on a
  mismatch with `data/engines.json`; but a miner reports its own check, so
  nothing proves the process that produced the moves is the one it declared.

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
  small seed list through a vetted, IP-pinned dialer. A list may name its
  publisher, but that is metadata an operator reads and the node does not
  authenticate, and the bundled `data/seeds.json` is curated by one party. What
  is still missing is a dial set assembled from independent publishers,
  peer-exchange and any outbound gossip pusher: a node still propagates only
  what clients send it and what its peers pull.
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
- **Shared transaction vectors.** `scripts/make_web_vectors.py` regenerates the
  register and transfer bodies, the keyfile vector and the match fixtures, but
  the pool, swap and HTLC builders are asserted only by vitest expectations
  written by hand, so a txid-moving change in `chain/tx.py` for those bodies
  would not fail `make check` (`BIG_PICTURE.md` §4.5).
- **Variant tooling.** `scripts/play_miner.py` and
  `scripts/export_block_games.py` take no `--variant`, so a game played or
  exported locally is standard chess only (`BIG_PICTURE.md` §5.5).
- **Load and soak testing.** The default suite is fast and deterministic but
  does not measure throughput, latency or long-run memory use.
- **Browser UI assurance.** `src/web` is covered by vitest (26 files, 245 tests
  at 0.55.0) with a stub DOM, which catches builder and rendering regressions
  but never opens a real file dialog or talks to a live node. There is no
  Playwright or devnet end-to-end run, so "create a wallet, fund it, send,
  export the keyfile, open it with the CLI" is exercised by hand (see
  `BIG_PICTURE.md` §4.5).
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
- Wire-format or consensus changes update `docs/design/PROTOCOL.md` in the same
  change.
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
