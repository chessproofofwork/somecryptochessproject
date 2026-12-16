# Meta-analysis of the audit corpus — 2026-12-09

| | |
| --- | --- |
| **Date** | 2026-12-09 |
| **Snapshot** | `d2f23f1` (`main`, after the `POST_QUANTUM_REVIEW_12_9_26.md` response), `sccp 0.75.0` |
| **Scope** | Every document in `docs/audits/` except this one and `README.md` (14 audits, security reviews and goal-alignment passes between 2026-11-28 and 2026-12-09) |
| **Question** | Which recommendations in that corpus are still *relevant* and still *not applied* to this tree? |
| **Method** | Read each document's own disposition appendix (`Appendix B`/`Appendix C`, "Definition of done", "Still open" sections), then re-check every claim that appendix calls open — and every one it calls closed where a doc could drift independently of the code — against the source at the snapshot above. Commands are in §9. |
| **What this is not** | Not an audit: no new findings are raised and no ID below is mine. Every row is a recommendation the corpus already made, restated with its present state. Where the tree diverges from a document in a way no audit named, it is flagged **doc drift (new)** inside the row that asked for the page to be true. |
| **Paths** | Design pages are cited by filename and live in `docs/design/` (`NO_BOND.md`, `THREAT_MODEL.md`, `BOOTSTRAP.md`, `ECONOMICS.md`, `CAPACITY.md`, `PROTOCOL.md`, `IMPLEMENTATION_PLAN.md`); runbooks in `docs/operations/` (`REBOOTSTRAP.md`); audit documents in `docs/audits/`; code paths are relative to `src/sccp/` (`chain/storage.py`, `chain/finality.py`, `cli/node.py`). Line numbers are anchors into the snapshot above. |

## 0. How to read the state column

| State | Meaning |
| --- | --- |
| **Applied** | Implemented and pinned by a test the originating document names. Nothing to do. |
| **Applied differently** | Closed by a mechanism other than the one proposed; listed in §5 so it stops reappearing as an open item. |
| **Partial** | Part shipped; the remainder is named in the row. |
| **Open** | Actionable today, not done. |
| **Accepted** | Deliberately not doing it, with the reason written in a design page. |
| **Blocked** | Cannot be done with the current dependency set; a revisit trigger is recorded. |
| **Decided** | A choice was made, the choice is recorded in a design page, and what remains is scheduled work rather than an open question (`PQ-01`). |
| **Done** (0.76.0) | Shipped in 0.76.0; the evidence column names the code and the test. |

The directory's own rule holds here: *a finding stays open until a later document says
otherwise* (`docs/audits/README.md`, "Adding a document"). This document is that later statement
for everything it lists, so an item marked **Applied** below should not be re-argued without a
new observation.

## 1. Bottom line

* **Nothing open is a consensus-safety bug.** Every finding the corpus rated High in a security
  audit (`H-01`…`H-06` across five documents, `F-01`/`F-02`, `C-01`/`H-02`, `S-01`) is closed in
  the tree, and the two Highs the design review raised (`D-01`, `D-02`) are closed with tests.
  What remains divides into documentation drift, unmeasured capacity, deferred structure, and
  work that is externally gated (external audit, mainnet, soak).
* **The largest live risk *was* that the project's own pages were wrong — it is retired.**
  `GA-12-02` … `GA-12-07` were six documentation findings from 2026-12-08 that were left open by
  design, including three pages stating a finality weight (`max(1, wins)`) the code deliberately
  rejected as an attack (`README.md:792-794`, `THREAT_MODEL.md:16`, `NO_BOND.md:144-146`; code:
  `config.py:600` and `chain/finality.py:125-141`) — a reader implementing from those pages
  rebuilt the `H-05` Sybil quorum. All six are fixed (§2) and ship in `0.76.0`, with the prose
  pointing at one live page, `docs/design/ONBOARDING.md`. The bullet stays first because this is
  the only class of item where being wrong was cheap to fix and expensive to leave, and because
  three separate audits had reported three different copies of the same paragraph before one page
  absorbed them.
* **The largest unmeasured risk is capacity at mainnet parameters.** Four documents ask for the
  same instrument — a soak that records RSS and database size, plus a block at the `k` ceiling —
  with three different metric lists, and no part of it exists: `CAPACITY.md` §4 still lists all
  three as unmeasured, `docs/design/IMPLEMENTATION_PLAN.md:99` still lists the metric set without
  RSS or disk, and `grep -r prometheus src/sccp` is empty.
* **The five cheap engineering items are all done.** The module-graph acyclicity test
  (`SYSTEM_DESIGN_AUDIT_12_3_26.md` §2.1, an unpriced remark with no ID) and the witness-side
  self-match guard (`DEEPSEEK_AUDIT_12_8_26.md` §8.6) landed on 2026-12-09
  (`tests/architecture/test_module_graph.py`, `WitnessService._is_seat`), in `0.76.0`. The other
  three — `epochs` retention (same §8.6), `max_fee` for ordinary transactions (same section) and
  `MINIMUM_LIQUIDITY` sitting outside `NetworkParams` (`BUG_REPORT_12_5_26.md` §11, "what the
  fixes do not do") — were three *consensus parameters*, so they shipped as one coordinated
  `rules_hash` change in the same release, which is what regenerated the genesis documents once.
* **`PQ-01` is decided rather than blocked**: genesis ships on `0x01` and the hash-based third
  signature leg becomes a priced migration (`THREAT_MODEL.md` §6, `docs/design/PQ_MIGRATION.md`),
  because no released `cryptography` has `slhdsa` and nothing about the launch should wait on an
  upstream release this project does not control -- #16141/#16142 are in flight, blocked on an
  unreleased OpenSSL/rust-openssl and on review. Scheme byte `0x02` is reserved and refused, so
  the migration starts from a fixed identifier; the freeze re-reads the binding question before it
  pins a hash, and a *released* wheel before then folds the leg into genesis instead.

## 2. Documentation drift — P0, one pull request

These are `GOAL_ALIGNMENT_12_8_26.md`'s open checklist (§13, "Definition of done"). All six were
verifiable in the tree when this analysis was written; all six were then fixed on 2026-12-09, so
the evidence column records the state that made them findings rather than the state today. They
converge on one page, `docs/design/ONBOARDING.md`, and `GOAL_ALIGNMENT_12_8_26.md` §9 carries the
closure record.

| ID | Source | Recommendation | State | Evidence today | Suggested action | Pri |
| --- | --- | --- | --- | --- | --- | --- |
| **GA-12-02** | `GOAL_ALIGNMENT_12_8_26.md` §5.3 | State the reserve's *fill rate* instead of "once any settled block carries a fee" | **Closed** (2026-12-09) | `docs/operations/REBOOTSTRAP.md:51` still reads "Once any settled block carries a fee, the reserve funds everyone after that." The audit's arithmetic (10% of a `min_fee` fee = 100 units per transaction; onboarding = 3,000 units) gives ~27 settled fee-paying transactions per sponsored newcomer | Replace the sentence with the rate and the derivation | P0 |
| **GA-12-03** | §5.4 | Give the onboarding reserve and fee burn a live design page; retitle `BOOTSTRAP.md` as pre-11/30 history; drop its dead link and stale hash | **Closed** (2026-12-09) | `BOOTSTRAP.md:234` is still the only design text for the reserve (`## 8. Recovery controls (premine-free, current)`); `BOOTSTRAP.md:18` still links `genesis/mainnet-premine.json`; `BOOTSTRAP.md:49` still quotes `8e32ae…` while `MAINNET.genesis_hash` is `4dbbfd…`; `README.md:111-120` still names `NO_BOND.md` as "the rationale" although the word *reserve* never appears there | Move §8 into `NO_BOND.md` (or a new `ONBOARDING.md`), retitle the rest, delete the dead link and hash, repoint the README | P0 |
| **GA-12-04** | §3.2 | Describe identity cost as reserve-subsidised and fee-volume-bounded, not as a fee a newcomer pays | **Closed** (2026-12-09) | `README.md:141` (matrix row 1: "the per-identity availability/reveal fees …"), `README.md:266-270` (§3.3 item 1: the fee sentence sits at `:268`, "an identity keeps paying availability/reveal fees"), `README.md:786-787` ("the per-identity availability/reveal fees"). The code pays those fees for a zero-balance account (`chain/tx.py:271`, `_onboarding_sponsored`) | Use the audit's suggested wording in all three places | P0 |
| **GA-12-05** | §6.3 | Restate the shipped finality weight and stop naming `wins_window` | **Closed** (2026-12-09) | `NO_BOND.md:144-146` ("The default is `max(1, wins)`") — `chain/finality.py:128-129` cites §4 as normative; `NO_BOND.md:256-257` lists `wins_window` as a shipped knob (`grep wins_window src/sccp` → 0 hits); `NO_BOND.md:317` offers it again; `THREAT_MODEL.md:16` repeats the stale default. **Doc drift (new), not in the 12-08 checklist:** `README.md:794` also says "a seat's weight is `max(1, wins)`". Code: `finality_min_weight = 0` (`config.py:600`) and a public network refuses a positive floor, `eligible_weights` (`chain/finality.py:125-141`) | Fix §4/§8/§10, the threat-model preamble and `README.md:792-794`; keep `NO_BOND.md:199` and `:348-351`, which are already correct | P0 |
| **GA-12-06** | §3.3 | Make the draw-rate sentence match `difficulty.py` | **Closed** (2026-12-09) | `README.md:308` still says "Difficulty retargeting accounts for the observed draw rate"; `chain/difficulty.py` has no draw term — a draw reaches it only as a longer block interval | Use the audit's wording | P0 |
| **GA-12-07** | §6.4 | Disclose the proofless bootstrap window's value (5,050 ZQWX on mainnet over 101 blocks) | **Closed** (2026-12-09) | The goal bullet now describes the window and its height (`README.md:113-118`) but never states the amount; the matrix row "The genesis grant has no custodian" (`README.md:151`) still says only "there is no premine to hold" | Add the one sentence the audit drafted, beside the goal bullet or the matrix row | P0 |

Cross-audit note: the onboarding reserve is described in four places (`README.md` §1,
`README.md` §3.3 + matrix, `REBOOTSTRAP.md` §1, `BOOTSTRAP.md` §8), and three different audits
have now reported a different one of them (11/30 `A-14`/`A-18`, 12/08
`GA-12-02`/`GA-12-03`/`GA-12-04`, `DEEPSEEK_AUDIT_12_8_26.md` `H-04`). One live page plus four
pointers closes all of them; patching sentences one audit at a time is why this keeps returning.

## 3. Engineering items still open

| ID | Source | Recommendation | State | Evidence today | Suggested action | Pri |
| --- | --- | --- | --- | --- | --- | --- |
| *(no ID)* §2.1 | `SYSTEM_DESIGN_AUDIT_12_3_26.md` §2.1 | Pin the module graph's acyclicity with a test: "a one-line `import sccp.node` inside `chain/` would not be caught today" | **Done** (0.76.0) | `tests/architecture/test_module_graph.py` extracts the import-time graph from the AST, fails on any cycle (and on an edge pointing back up the tiers), skips `if TYPE_CHECKING:` blocks and function-local imports, and tests that it does -- the `sccp.errors` case the audit described | Landed with the 12/08 documentation batch | P1 |
| `L-07` (remainder) | `DEEPSEEK_AUDIT_12_8_26.md` §8.6, "still open, deliberately" | Bound `epochs` growth, as `availability`/`reveals` and settled timeout claims already are | **Done** (0.76.0) | Closed from the other end, which is what the analysis predicted it needed: `NetworkParams.attestation_window_epochs` (256) refuses a checkpoint more than that many epochs older than the block carrying its attestations (`chain/finality.py: verify_attestations`), and `retention.prune_epochs` drops every record past the window in the same sweep as the other two passes (`chain/block.py:1130`). `tests/unit/test_retention.py` pins the horizon, the strict edge and that a sweep moves no `state_root`; `tests/unit/test_chain_finality.py` pins the refusal | Shipped with the coordinated `rules_hash` change | P1 |
| `max_fee` | `DEEPSEEK_AUDIT_12_8_26.md` §2.2, §8.6 | A fee ceiling the sender states, so a relay or builder cannot overpay on its behalf | **Done** (0.76.0) | `max_fee` is an optional payload key on the seven value-moving types (`chain/tx.py: ALLOWED`), enforced with the network's own `NetworkParams.fee_ceiling` in one place, `chain/tx.py: _check_fee`. `tests/unit/test_chain_tx.py` pins the stated ceiling, the network cap and the rejected shapes | Shipped with the coordinated `rules_hash` change | P1 |
| Witness self-match | `DEEPSEEK_AUDIT_12_8_26.md` §8.6 | Stop the witness *service* co-signing a match it is itself a seat of | **Done** (0.76.0) | `WitnessService._is_seat` compares its own address with the certificate's two seats and records a refusal instead of signing a bundle the chain would drop (`H-03`). `tests/unit/test_witness.py` runs a witness whose key is the white seat of the match it is asked to observe | Landed with the 12/08 documentation batch | P1 |
| `MINIMUM_LIQUIDITY` | `BUG_REPORT_12_5_26.md` §11 ("what the fixes do not do") | The pool floor is a module constant, so it is not in `rules_hash`: a 0.63.1 and a 0.64.0 node split on the first `create_pool` | **Done** (0.76.0) | `NetworkParams.minimum_liquidity` (1,000 on the shipped networks) is committed by `rules_hash` and read at every on-chain call site (`chain/tx.py: _validate_create_pool`/`_apply_create_pool`, `wallet/service.py`); `dex.MINIMUM_LIQUIDITY` is now only the pure helpers' default. `tests/unit/test_wallet_dex.py` pins both directions of the parameter | Shipped with the coordinated `rules_hash` change (no activation height needed: 0.76.0 is still before genesis, like `balance_invariant_height`) | P1 |
| `P-03` | `CODE_REVIEW_12_8_26.md` §4.4, Appendix C | Split `verify_win_proof` (58 branches against the bar of 20) | **Done** (0.79.4) | The verifier is now an orchestrator over private stage helpers — network/variant binding, beacon, certificate, opening, roster/pairing, signatures, replay, fields, evidence, proof id, uniqueness — each below the 20-branch bar. The `# noqa: C901  complexity 58` is gone, and `tests/architecture/test_complexity_ratchet.py` recounts the remaining waivers. No failure reason, check order or message changed | None | P2 |
| `T-01` (remainder) | §4.3, Appendix C | Consensus-core coverage at 92%, not 86% | **Done** (2026-12-09) | The floor is 92 in all three places that hold it: `.github/workflows/ci.yml:70`, `Makefile` (`cov-consensus`) and `tests/architecture/test_coverage_gates.py`, which asserts CI runs each gate at or above its recorded floor and that a Makefile target reproduces it. The gap was closed by tests, not by the number moving: twelve refusal suites (`test_chain_genesis_document`, `test_verification`'s proof and context refusals, `check_proof`'s rule set in `test_chain_block`, the timeout/dispute/slash evidence, `test_beacon_refusals`, `test_clocks_refusals`, `test_pairing_refusals`, `test_opening_ref_refusals`, `test_state_tree_refusals`, `test_chain_record_validation`, `test_chain_pool_math`, `test_protocol_model_refusals`) took the subset from 86.9% to 92.20% over 249 new tests. Appendix C's "the 92% target does not" is now out of date; the audit snapshot stays as written | Landed 2026-12-09; `P-03` followed in 0.79.4 | P2 |
| `C-05` option (b) | §4.1, Appendix C | An upper bound on a header timestamp, via `add(now=...)` | **Accepted for now** | Option (a) landed: `docs/design/PROTOCOL.md` §14.7 states the operational rule and the `HeaderChain` docstring repeats it. Appendix C: "(b) … still open, deliberately" | Revisit only if a light-client CVE class appears — it changes acceptance rules | P2 |
| `D-11` | `SYSTEM_DESIGN_AUDIT_12_3_26.md` `D-11`, §5.3 item 13 | Split `NodeService` and `State` along the seams (finality, faucet, ingest, indexing) | **Partial** | `D-11`'s own resolution: `tests/architecture/test_size_budgets.py` pins length and method counts and records the extraction order (views → sync → registries); no seam has been extracted yet | Take the first seam when `node/service.py` next needs a feature; the budget test makes growth deliberate | P2 |

## 4. Measurement, goals and operations still open

Nothing here is a code defect. Each row is a claim the corpus says cannot be supported yet, and
the cheapest way to support it or to stop making it.

| ID | Source | Recommendation | State | Evidence today | Suggested action | Pri |
| --- | --- | --- | --- | --- | --- | --- |
| `A-10` + §4.5 | `GOAL_ALIGNMENT_11_30_26.md:352-366`; `SYSTEM_DESIGN_AUDIT_12_3_26.md` §4.4-§4.5; `CAPACITY.md` §4 | Benchmark snapshot and disk growth and publish a retention/archival policy | **Open** | `CAPACITY.md` §4 still says snapshot growth and the per-block mempool scan are "cheap at testnet size and unmeasured at mainnet size". Nothing in `tests/` or `scripts/` records RSS or database size; `sccp chain stats` reports `database_bytes` (`cli/chain.py:147`, `chain/storage.py:365`) but nothing captures it over time | A soak harness that samples `database_bytes` and process RSS per epoch into a CSV, plus a one-page retention/archival statement for operators | P2 |
| k-ceiling block | `SYSTEM_DESIGN_AUDIT_12_3_26.md` §4.3 | Measure a block at the proof ceiling (`k_max`), not at `k = 3` | **Open** | `CAPACITY.md` §4 lists it as unmeasured. `k_max` appears in tests only as a retarget bound (`tests/unit/test_chain_difficulty.py:148-261`) and a `NetworkParams` sanity check (`test_config.py:376`); nothing builds a block at the ceiling and times it | One benchmark that builds a `k_max` block with maximum-size PGNs and asserts a time budget; record the number in `CAPACITY.md` | P2 |
| Metrics surface | `docs/design/IMPLEMENTATION_PLAN.md:99` (plan row, not an audit ID) | "Node and relay expose Prometheus metrics; a dashboard and alerts cover stalled height, peer loss, relay failure, mempool growth and faucet abuse" | **Open** | `grep -rn prometheus src/sccp` → no hits; the row is still a plan item. Height, peer count, mempool depth and faucet grants are read through logs and ad-hoc HTTP calls | Either implement it or move the row to "not planned" — an unmet plan row is the kind of drift §2 is about | P2 |
| 30-day soak | `GOAL_ALIGNMENT_11_30_26.md` §11 P5, `:1038`; `docs/design/IMPLEMENTATION_PLAN.md` §2.1 (`:100`, "Run failure and soak drills") and §3.3 | Run the 30-day testnet soak and use it to decide self-play return, reward variance, time-to-first-win, bond and subsidy | **Open, gated** | `GOAL_ALIGNMENT_12_8_26.md` §6.5 keeps it as the parameter-setting measurement; nothing in the repo runs or records a long-lived net | Externally gated on a stable deployed network; when it starts, the instrument in the `A-10` row is what makes it reportable | P3 |
| `A-12` | `GOAL_ALIGNMENT_11_30_26.md:427-450` | Witness quorum is a key count, not independent operators: measure/publish operator independence | **Open, partially mitigated by disclosure** | The mechanism still counts seats; `README.md:184` now discloses that witnesses are operator-run and the roster is small, which is the second half of the recommendation. Nothing measures independence | When more than one operator runs witnesses, publish the roster with operator attribution; until then the disclosure stands | P2 |
| `A-13` | `GOAL_ALIGNMENT_11_30_26.md:448-468` | Disclose the external trust edges; support redundant drand sources and RPC endpoints | **Partial** | Disclosure is thorough (`THREAT_MODEL.md:123`, `:115`, `:128` describe the drand-outage liveness edge and the beacon's pinned verifier). Redundancy is not implemented: `DrandFeed` takes one `base_url` defaulting to a single quicknet host (`node/drand.py:36`, `:46`), and the bridge takes one `rpc_url` (`bridge/config.py:38`, `bridge/eth.py:171-182`) | Redundancy is cheap and local: accept a list of drand hosts with the same pinned key (the verifier already rejects a wrong key or round) and a list of RPC URLs for the bridge with the chain-id check it already does per request | P2 |
| `A-17` | `GOAL_ALIGNMENT_11_30_26.md:583-605` | External audit, mainnet, and a calibrated security budget before calling the asset safe | **Open, gated** | `README.md:156` marks the matrix row *Partial* ("no mainnet has launched and no external audit has closed"); `docs/design/IMPLEMENTATION_PLAN.md` §2.4 (`:149-152`) records both halves — "Commission external review … The protocol and code have not been independently audited" and "Make the launch decision … an explicit go/no-go record"; `GOAL_ALIGNMENT_12_8_26.md` §6.5 re-lists it as inherited | Not actionable in code; keep the disclosure and do not close the matrix row early | P3 |
| `A-19` | `GOAL_ALIGNMENT_11_30_26.md:635-645` | Model the post-cap security budget and a minimum viable roster | **Open** | `ECONOMICS.md:50` states there is no tail emission and no fee-funded security budget after the cap; `GOAL_ALIGNMENT_12_8_26.md` §6.5 sharpens it: at launch there are no fees, so the reserve and burn are both zero and the subsidy is the only revenue | A short section in `ECONOMICS.md` with a minimum-roster break-even: seal work, subsidy, and what happens to fork cost when the roster falls below it | P2 |
| `A-18` | `GOAL_ALIGNMENT_11_30_26.md:607-633` | Disclose the genesis grant's beneficiary and control; replace template keys before genesis freeze | **Closed — obsolete** (2026-12-16) | The premise is gone: the premine was removed on 2026-11-30, `genesis/mainnet.json` has `"allocations": []`, and the template keys were never promoted to custody. `onboarding_reserve_address()` is a deterministic protocol-owned account with no private key, funded by 10% of fees; the 5,050 ZQWX bootstrap window pays miners by consensus, not a custodian. `BOOTSTRAP.md` is explicitly pre-11/30 history, and `ONBOARDING.md` §5 plus `MAINNET_BLOCKERS.md` §1–§2 now state that there is no handoff gate | None — documentation drift corrected | — |
| P4 | `GOAL_ALIGNMENT_11_30_26.md` §11 table (`:847`), `A-11` (`:396-426`) | Decentralization hardening: measured independent relays, seeds, witnesses, mirrors | **Open, disclosed** | `README.md:150` marks the matrix row *Partial* ("Venue and operations are decentralized", "the public relay, seed publisher, explorer origin and witness keys are still operator-run"); `data/seeds.json` bundles one publisher ("SCCP testnet project") and one peer. The CLI unions repeatable `--seed-file` documents (`cli/node.py:325-338`, `:502-503`), so a second publisher is a one-file change | Publish a second, independently operated seed document and point the bundled list at both; that is the part of P4 that does not wait on operators | P2 |
| P5 | `GOAL_ALIGNMENT_11_30_26.md:848` | Audit, soak, parameter freeze, launch decision | **Open by definition** | `docs/design/IMPLEMENTATION_PLAN.md` §2.4 keeps the same gates; `GOAL_ALIGNMENT_12_8_26.md` §9 keeps the order | Nothing to do until P0-P2 close; listed so the corpus's own gate is not quietly forgotten | P3 |

## 5. Closed, applied differently, or accepted — do not re-raise

The point of this section is to stop the same recommendation being re-opened by the next
reader. Each row is verified in the tree, and each one is something the corpus *did* ask for.

| ID | Source | State | Where it is closed |
| --- | --- | --- | --- |
| `D-01` | `SYSTEM_DESIGN_AUDIT_12_3_26.md` | **Applied** | `DEFAULT_STATE_WINDOW = 4` and the `state_window` parameter (`chain/chain.py:35`, `:111`); retained states are bounded by the window rather than one per block |
| `D-02` | same | **Applied** | Every logical write is one explicit `BEGIN IMMEDIATE` transaction (`chain/storage.py:14-20`, `:114`); `blocks.tip` and `meta.tip` can no longer tear apart |
| `D-06` | same | **Applied differently** | The snapshot path was made real rather than deleted: `restore` starts from a snapshot instead of genesis and says so (`chain/chain.py:454-470`). The audit allowed either fix |
| `D-07` | same | **Applied** | `CREATE INDEX … blocks_height` (`chain/storage.py:100`) and `Chain.block_at_height` (`chain/chain.py:320`) — no more parent-walk |
| `D-08`, `D-12` | same | **Applied differently** | No `sccp/wire` package was created; the DTOs moved into `protocol/` (`MatchView` at `protocol/match.py:35`) and `src/sccp/light/` imports nothing from `sccp.node`, which was the property that mattered |
| `D-09` | same | **Applied** | `config` imports `sccp.variants` (chess-free) and no longer pulls python-chess (`config.py:14-24`), so the package cycle is gone rather than argued about |
| `D-13` | same | **Applied** | `src/sccp/node/run.py` is the library entry point and `tests/unit/test_node_run.py` drives the runtime directly |
| `D-14` | same | **Applied differently** | Feature bits were not added; `NetworkParams.rules_hash` commits every consensus field *including the activation heights* and the genesis header commits that hash — its docstring names `D-14` (`config.py:729-738`) |
| `D-15` | same | **Applied** | Schema version 2 drops `blocks.tip`; the tip is `meta.tip` and the migration removes the inert column (`chain/storage.py:48`, `:194-209`) |
| `L-04` | `DEEPSEEK_AUDIT_11_29_26.md` | **Applied** | `deploy/explorer/nginx.conf` sets CSP, `X-Content-Type-Options` and the framing/referrer headers |
| `L-03` | `DEEPSEEK_AUDIT_11_29_26.md` | **Applied** | Keyfile KDF cost is bounded on both clients: `MIN_SCRYPT_N`/`MAX_SCRYPT_*`/`MAX_SCRYPT_WORK` and the constructor check (`crypto/wallet.py:82-86`, `:128-130`) |
| `L-03` | `DEEPSEEK_AUDIT_12_3_26.md` | **Applied** | A deposit carries `min_shares` in its allowed payload (`chain/tx.py:530`), the bound is enforced at apply time (`chain/tx.py:982-986`), the wallet defaults it (`wallet/service.py:399-410`, floor applied at `:434`), and `PROTOCOL.md:1025` documents it |
| `A-07` | `GOAL_ALIGNMENT_11_30_26.md` | **Applied** | The goals and the matrix say "decisive only" beside the archive claim (`GOAL_ALIGNMENT_12_8_26.md` §4.2 records the closure) |
| `A-09` | same | **Accepted (disclosed)** | Permanence is bounded in the goal itself ("only as permanent as the chain's finality", `README.md:103-105`) and marked *Partial* in the matrix (`README.md:145`, "testnet resets still drop games and mainnet has never run"); the remaining gap is mainnet, not wording |
| `A-20` | same | **Applied** | A light client ships (`src/sccp/light/`), which is the substantive half of "ship a light client or a signed checkpoint feed" |
| `S-01` | `CODE_REVIEW_12_8_26.md` | **Applied** | Proof replay left the node-wide write lock; two regression tests in `tests/unit/test_node_concurrency.py` |
| `S-02` | same | **Applied** | Unknown witness coverage now fails closed, logs once per epoch and is visible in `/v1/status` |
| `S-03` | same | **Applied** (documentation, as recommended) | Two paragraphs in `node/faucet.py`'s docstring: the key is public and the limits are in memory |
| `S-04` | same | **Accepted (no finding)** | `EthHtlc.sol` came back clean; nothing to do |
| `PQ-02`…`PQ-06` | `POST_QUANTUM_REVIEW_12_9_26.md` | **Applied** | Appendix A lists each landing spot: `THREAT_MODEL.md` §2/§4/§6, `PROTOCOL.md` 10.5, the `crypto/wallet.py` docstring, and three tests in `tests/unit/test_pq.py` |
| `PQ-01` | same | **Decided** (0.76.0) | `THREAT_MODEL.md` §6 now carries the decision itself, not just the accepted risk: genesis ships on `0x01`, the leg is a priced migration (`docs/design/PQ_MIGRATION.md`), and the freeze re-checks the binding before it pins a hash. Scheme byte `0x02` is reserved and refused (`PROTOCOL.md` 10.5, `tests/unit/test_pq.py`). The dependency finding stands: `cryptography` 50.0.2 (venv) and 51.0.1 both expose `mldsa`/`mlkem` and no `slhdsa`, and hand-rolled SPHINCS+ in consensus code stays refused |
| `F-10`, `F-11` | `DEEPSEEK_AUDIT_11_28_26.md` | **Accepted** | Recorded as informational design observations with no action; nothing since has made them actionable |
| `H-01`…`H-06`, `C-01`, `P-02`, `T-02`…`T-04`, `Y-01`…`Y-04` | five documents | **Applied** | Each has its own fix row in the originating appendix (`CODE_REVIEW_12_8_26.md` Appendix C, `DEEPSEEK_AUDIT_12_6_26.md` §2, `DEEPSEEK_AUDIT_12_8_26.md` §2, `POST_QUANTUM_REVIEW_12_9_26.md` Appendix A) |

## 6. Overlaps and one contradiction

The corpus is not redundant, but seven subjects are reported from different angles. Doing them
per-audit is what produces the drift in §2; doing them per-subject is one change each.

| Subject | Who reported it | Consolidation |
| --- | --- | --- |
| The finality weight | `GA-12-05` (12/08), `A-16`'s parameter work (11/30), `DEEPSEEK_AUDIT_12_8_26.md` `H-05`/`C-04` (code side) | One edit set: `NO_BOND.md` §4/§8/§10 + `THREAT_MODEL.md:16` + `README.md:792-794`. The code is finished (`config.py:600`, `chain/finality.py:125-141`); only the prose lags. This is the corpus's only **direct contradiction**: three pages state a weight the code rejects as an attack |
| The onboarding reserve | `A-14`/`A-18` (11/30), `H-04` (12/08 security), `GA-12-02`/`GA-12-03`/`GA-12-04` (12/08 goals) | One live page (reserve mechanics, fill rate, identity cost) with four pointers. The security audit's `H-04` and the goal audit's `GA-12-04` are the same defect: the README's identity-cost argument is no longer the mechanism |
| Post-bond economics and cost accounting | `A-05` (incentive unproven), `A-14` (premine), `A-16` (finality gadget), `A-18`, `A-19` (11/30) vs `GOAL_ALIGNMENT_12_8_26.md` §2.2 arithmetic (`GA-12-01`) and `ECONOMICS.md` | The 11/30 numbers describe a bond that no longer exists; the 12/08 arithmetic (reserve fill rate, the 5,050 window, no fees at launch) supersedes them. `ECONOMICS.md` should cite §2.2 rather than restate the pre-`NO_BOND` figures, and `A-05`/`A-19` both resolve into the soak and the break-even section |
| External trust edges | `A-13` (11/30), `H-04` (12/08, bridge RPC), `PQ-03` (12/09, quantum beacon) | One disclosure set (`THREAT_MODEL.md` §2/§4/§6) plus one code change: a *list* of drand hosts and RPC endpoints instead of one each |
| Measurement of a long run | `CAPACITY.md` §4, `SYSTEM_DESIGN_AUDIT_12_3_26.md` §4.4-§4.5, `docs/design/IMPLEMENTATION_PLAN.md:99`, `GOAL_ALIGNMENT_11_30_26.md:1038` | One harness. Four documents describe the same soak with three different metric lists, and the union (height, peers, mempool, faucet, RSS, disk) is what should be recorded once |
| Deliberate divergences that will look like open items | `SYSTEM_DESIGN_AUDIT_12_3_26.md` item 9 (feature bits) vs `D-14`'s `rules_hash`; `POST_QUANTUM_REVIEW_12_9_26.md` `PQ-04` vs `PROTOCOL.md` 10.5 | Not work: bookkeeping. Both are recorded in §5 so a future reader does not re-open them, and both are *pairs* — `THREAT_MODEL.md` §6 and `PROTOCOL.md` 10.5 must move together, as must `UPGRADE.md` and `rules_hash` |
| "Sybil resistance is economic" prose | `A-06` (three sentences overclaim, 11/30), `A-11` (deployment is not decentralized), `GA-12-04` (12/08) | Four passages made the same argument (`README.md` §1 matrix, §3.3, §8, `NO_BOND.md` §4-6); three were stale. Resolved by `GA-12-04` on 2026-12-09, but **not** the way this row proposed: rather than making §3.3 canonical, all four now state the reserve-subsidised cost in one sentence and point at `docs/design/ONBOARDING.md`. Do not re-canonicalise §3.3 without moving the page |

## 7. Prioritized backlog

Every row is one unit of work; "closes" lists the IDs from §2-§5 it retires. The ordering follows
what `GOAL_ALIGNMENT_11_30_26.md` §11 and `GOAL_ALIGNMENT_12_8_26.md` §9 already imply, with the
documentation batch pulled ahead of everything because it is the only P0 left. The **State**
column records what shipped in `0.76.0`; a row marked **Open** is unchanged from this analysis and
still the work the corpus asks for.

| Pri | Work | Closes | Effort | State |
| --- | --- | --- | --- | --- |
| **P0** | One documentation batch: a live reserve/identity page, `BOOTSTRAP.md` retitled as history with its dead link and hash removed, the fill rate, the identity-cost wording, the finality weight in three places (including `README.md:792-794`), the draw-rate sentence, the 5,050 disclosure | `GA-12-02` … `GA-12-07`, `A-18` (doc half) | 1 day | **Done** (0.76.0) |
| **P1** | Module-graph acyclicity test in `tests/architecture/` | `SYSTEM_DESIGN_AUDIT_12_3_26.md` §2.1 | 2 hours | **Done** (0.76.0) |
| **P1** | Witness service refuses to co-sign a match it is a seat of | `DEEPSEEK_AUDIT_12_8_26.md` §8.6 (witness guard) | 2 hours | **Done** (0.76.0) |
| **P1** | The next `rules_hash` change carries three consensus edits together: `epochs` retention window, `max_fee`, `MINIMUM_LIQUIDITY` into `NetworkParams` | `L-07` remainder, `max_fee`, `BUG_REPORT_12_5_26.md` §11 | 1-2 weeks, coordinated | **Done** (0.76.0) |
| **P1** | Decide whether `PQ-01` blocks genesis. If it does, budget the third signature leg now; if it does not, record the waiver in `THREAT_MODEL.md` §6 | `PQ-01` | a decision, then weeks if taken | **Done** (0.76.0) |
| **P2** | Split `verify_win_proof` (58 branches against the bar of 20), now that the consensus-core gate is green at 92% | `P-03` | 1 week | **Done** (0.79.4) |
| **P2** | One measurement harness: height, peers, mempool, faucet grants, process RSS and DB growth per epoch, plus a `k_max` block benchmark; record both in `CAPACITY.md` §4 with a retention/archival statement | `A-10`, `SYSTEM_DESIGN_AUDIT_12_3_26.md` §4.3-§4.5, `docs/design/IMPLEMENTATION_PLAN.md:99` (or move that row to "not planned") | 1 week | **Open** |
| **P2** | Redundant drand hosts and RPC endpoints (a list, not one URL) | `A-13` | 2 days | **Open** |
| **P2** | A second, independently operated seed document, with the bundled list pointing at both | `A-11`, P4 | hours, needs a second operator | **Open** |
| **P2** | Minimum-roster break-even section in `ECONOMICS.md`, citing `GOAL_ALIGNMENT_12_8_26.md` §2.2 for the launch numbers | `A-19`, `A-05` | 2 days | **Open** |
| **P2** | Extract the first `D-11` seam (views) when `node/service.py` next changes | `D-11` | 1 week, opportunistic | **Open** |
| **P3** | 30-day soak, then parameter freeze, external audit and the go/no-go | P5, `A-05`, `A-17`, the soak row | 6-12 weeks, gated | **Open** |
| **P3** | **Withdrawn** (2026-12-16): custodian handoff — the premine and template keys were removed before custody; the onboarding reserve is protocol-owned with no private key | `A-18` (obsolete) | — | **Withdrawn** |
| **P3** | Revisit `C-05` (b) and `A-12` only if their premises change (a light-client CVE class; more than one witness operator) | `C-05` (b), `A-12` | — | **Open** |

Applied on 2026-12-09, after this analysis was written: the P0 documentation batch
(the new `docs/design/ONBOARDING.md`, `BOOTSTRAP.md` retitled as history, and the
fill rate, identity cost, finality weight, draw rate and 5,050 ZQWX figures), the
two 2-hour P1 rows (the import-acyclicity test and the witness self-match guard),
and then the two P1 rows that were waiting on a decision rather than on time.

The consensus bundle shipped as one `rules_hash` move on purpose, so the genesis
documents were regenerated once (mainnet `0c513d62…`, testnet `1c657b8b…`, devnet
`397ecd0d…`): `NetworkParams.minimum_liquidity` replaces the `dex.MINIMUM_LIQUIDITY`
constant at every on-chain call site, `NetworkParams.fee_ceiling` plus the signed
`max_fee` payload key close the "`fee` is unbounded above" note in
`BUG_REPORT_12_5_26.md` §11, and `NetworkParams.attestation_window_epochs` is the
bound that lets `retention.prune_epochs` drop epoch records at all -- the L-07
remainder, closed from the attestation side rather than by a cleanup.

The `PQ-01` decision was taken the other way from the tempting one: genesis is
**not** blocked for the SLH-DSA leg. `THREAT_MODEL.md` §6 now carries the decision,
the four budgets and the freeze-time re-check that can fail, scheme byte `0x02` is
reserved and refused (`PROTOCOL.md` 10.5), and `docs/design/PQ_MIGRATION.md` is the
standing order of work. What the release deliberately did not do is add the second
scheme, a dual-verify path, an address version or a keyfile version.

The remaining rows are unchanged, and `GOAL_ALIGNMENT_12_8_26.md` §9 now carries
the closure record. Both batches ship as `sccp 0.76.0`.

Three things the corpus says **not** to do, restated so they are not mistaken for omissions: do
not hand-roll SPHINCS+ in consensus code (`POST_QUANTUM_REVIEW_12_9_26.md` §4), do not add a
feature-bit mechanism beside `rules_hash` (`D-14`'s resolution), and do not tighten a light-client
acceptance rule as part of a review response (`C-05` option (a) stands alone).

## 8. Coverage — what each document leaves behind

Counted from the ID ranges in `docs/audits/README.md`. "Open" means listed in §2-§4 above;
everything else in the range is applied, accepted or blocked per §5.

| Document | IDs it opened | Still open or partial today |
| --- | --- | --- |
| `DEEPSEEK_AUDIT_11_28_26.md` | `F-01` … `F-13` | none (`F-10`, `F-11` accepted as informational) |
| `DEEPSEEK_AUDIT_11_29_26.md` | `H-01`, `M-02`, `L-03`, `L-04`, `I-05`, `I-06` | none |
| `GOAL_ALIGNMENT_11_30_26.md` | `A-01` … `A-21` | `A-05` (folded into the soak and the break-even section), `A-10`, `A-12`, `A-13`, `A-17`, `A-19`, P4, P5 (`A-09` accepted by disclosure; `A-18` closed as obsolete 2026-12-16) |
| `CODE_REVIEW_12_3_26.md` | `H-01`, `M-02`, `M-03`, `L-04`, `I-05` … `I-08` | none (`I-05` is `C-05` in the 12/08 review; only option (b) is open) |
| `DEEPSEEK_AUDIT_12_3_26.md` | `C-01`, `H-02`, `L-03` … `L-05`, `I-06`, `I-07` | none |
| `SYSTEM_DESIGN_AUDIT_12_3_26.md` | `D-01` … `D-15` | `D-11` partial only (its §2.1 acyclicity test landed 2026-12-09); its capacity rows are counted under `A-10` |
| `BUG_REPORT_12_3_26.md` | `H-01`, `M-02`, `L-03` | none |
| `BUG_REPORT_12_5_26.md` | `H-01`, `H-02`, `M-03`, `L-04`, `I-05` | none (`MINIMUM_LIQUIDITY` became `NetworkParams.minimum_liquidity` in 0.76.0) |
| `DEEPSEEK_AUDIT_12_6_26.md` | `C-01`, `H-02`, `L-03` … `L-06`, `I-06`, `I-07` | none (its `L-07` note points at the 12-08 remainder) |
| `BUG_REPORT_12_8_26.md` | `H-06`, `M-08` | none |
| `DEEPSEEK_AUDIT_12_8_26.md` | `C-01`, `H-02` … `H-05`, `L-03` … `L-07`, `I-06`, `I-07` | none (the §8.6 witness self-match guard landed 2026-12-09; `L-07`'s remainder and `max_fee` landed in 0.76.0) |
| `GOAL_ALIGNMENT_12_8_26.md` | `GA-12-01`, `A-01`, `A-02`, `A-07`, `A-08`, `A-11`, `A-14`, `A-16`, `A-17`, `A-19` (+ `GA-12-02` … `GA-12-07`) | `GA-12-01` fixed in 0.73.0 and `GA-12-02` … `GA-12-07` closed 2026-12-09; the inherited `A-11`, `A-17`, `A-19` remain |
| `CODE_REVIEW_12_8_26.md` | `C-01` … `C-06`, `S-01` … `S-04`, `T-01` … `T-04`, `P-01` … `P-03`, `Y-01` … `Y-04` | `C-05` (b) only (`P-03` done in 0.79.4) |
| `POST_QUANTUM_REVIEW_12_9_26.md` | `PQ-01` … `PQ-06` | none (`PQ-01` is decided in 0.76.0: `0x01` at genesis, `PQ_MIGRATION.md` is the standing plan) |

Tally, counted from the tables: §2-§4 hold 9 open, 2 partial, 1 accepted for now (`C-05`
option (b)) and 7 done; `A-18` is closed as obsolete rather than done. §5 holds 15 applied,
3 applied differently, 3 accepted and 1 decided (`PQ-01`). Five rows moved out of the open
set in 0.76.0 -- the import-graph test and the witness self-match guard with the
documentation batch, the `epochs`/`max_fee`/`MINIMUM_LIQUIDITY` bundle and the `PQ-01`
decision with the consensus one. `T-01`'s remainder moved from partial to done on
2026-12-09, when the consensus-core floor went to 92%; `P-03` moved to done in 0.79.4.
`A-18` was withdrawn on 2026-12-16 because the premine its custody gate referred to was
removed on 2026-11-30. The six `GA-12-*` rows closed on 2026-12-09 are no longer counted;
the §7 rows applied on the same day were never part of these tables.

## 9. Method, and what this analysis does not know

Reproduction, from the repository root:

```bash
grep -n '^## \|^### \|^#### ' docs/audits/*.md          # every heading and ID
sed -n '/Appendix C/,$p' docs/audits/CODE_REVIEW_12_8_26.md | head -60   # densest status table
grep -rn 'finality_min_weight' src/sccp/config.py        # the weight, the default, the refusal
grep -rn 'max(1, wins)' README.md docs/ src/             # where the superseded rule still lives
grep -rn 'prune_epoch_commitments\|prune_settled_timeout_claims' src/sccp
grep -rn 'max_fee\|MINIMUM_LIQUIDITY' src/sccp
ls tests/architecture/
.venv/bin/python -c "from cryptography.hazmat.primitives.asymmetric import mldsa, mlkem"  # ok
.venv/bin/python -c "from cryptography.hazmat.primitives.asymmetric import slhdsa"        # ImportError
```

Limits, stated plainly:

* **No probe was re-run.** The executable reproductions in `probes/` (`S-01`'s lock hold, the
  cold-start runs) were taken as reported; this analysis re-read code and documents, not timings.
* **"Applied" is a reading, not an execution.** Every citation points at the line that does the
  thing; nothing here re-runs the named test. Where an appendix's own verdict was "partly", it is
  reproduced as *Partial* rather than upgraded.
* **Line numbers move.** They are correct as of this tree and drift with the next edit; the symbol
  names beside them are the durable part.
* **Doc drift beyond the checklist is not exhaustive.** `GA-12-05`'s `README.md:792-794` was found
  by grepping for the superseded rule across `docs/`, which is cheap; the same sweep was not run
  for every claim on every page, so more drift of that kind may exist. The P0 row in §7 (one
  canonical page per mechanism, pointers elsewhere) is what shrinks that surface.
