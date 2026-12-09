# Audits and reviews

Every document in `docs/audits/` that reviewed the tree, oldest first. The
filenames use `MM_D_YY`, which reads equally as two different dates (`12_8_26` is
8 December 2026, not 12 August), so the ISO date in the **Date** column is the
authoritative one. Finding IDs are unique per document but not across documents:
`H-01` means something different in `CODE_REVIEW_12_3_26.md` and in
`DEEPSEEK_AUDIT_11_29_26.md`, so always cite the file with the ID.

| Date | Document | Kind | Findings it opened | Status, and where it was last re-checked |
| --- | --- | --- | --- | --- |
| 2026-11-28 | `DEEPSEEK_AUDIT_11_28_26.md` | Pre-mainnet security audit | `F-01` … `F-13` | Superseded by the two delta audits below; the fixes are in the releases of that week (`CHANGELOG.md`). |
| 2026-11-29 | `DEEPSEEK_AUDIT_11_29_26.md` | Security audit, delta 2 | `H-01`, `M-02`, `L-03`, `L-04`, `I-05`, `I-06` | Re-checked in `DEEPSEEK_AUDIT_12_6_26.md` and again in `CODE_REVIEW_12_8_26.md` §3. Note that `H-01`/`I-05` here are *not* the same findings as the `H-01`/`I-05` of the 12-03 review. |
| 2026-11-30 | `GOAL_ALIGNMENT_11_30_26.md` | Goal alignment | `A-01` … `A-21` | The bootstrap and premine questions. `docs/design/BOOTSTRAP.md` is the design answer; `GOAL_ALIGNMENT_12_8_26.md` re-asks them with the chain's actual numbers. |
| 2026-12-03 | `CODE_REVIEW_12_3_26.md` | Whole-tree code review | `H-01`, `M-02`, `M-03`, `L-04`, `I-05`, `I-06`, `I-07`, `I-08` | `CODE_REVIEW_12_8_26.md` §3 re-verifies each ID against the code: `H-01` fixed, `I-05` still open by design (and labelled `C-05` there). |
| 2026-12-03 | `DEEPSEEK_AUDIT_12_3_26.md` | Security audit | `C-01`, `H-02`, `L-03`, `L-04`, `L-05`, `I-06`, `I-07` | `balance_invariant_active` and `repair_negative_balances` cite its `C-01` (`chain/block.py`); the re-audits of 12-06 and 12-08 re-use the same IDs. |
| 2026-12-03 | `SYSTEM_DESIGN_AUDIT_12_3_26.md` | System design review (layering, concurrency, storage, capacity) | `D-01` … `D-15` | Still the tracking document for structure. `D-10` is pinned by `tests/unit/test_node_concurrency.py`, `D-11` by `tests/architecture/test_size_budgets.py`, `D-14` by the genesis-pin tests, and §2.1's acyclic-import contract by `tests/architecture/test_module_graph.py`. |
| 2026-12-03 | `BUG_REPORT_12_3_26.md` | Bug report (opponent cooldown) | `H-01`, `M-02`, `L-03` | Fixed with reproduction tests in the release that follows it (`CHANGELOG.md`). |
| 2026-12-05 | `BUG_REPORT_12_5_26.md` | Bug report (swap pricing, first depositor, eviction order) | `H-01`, `H-02`, `M-03`, `L-04`, `I-05` | `H-01` (a first deposit could set the pool's price) and `H-02` (a body the pool selects and the block refuses halted mining) are fixed in 0.64.0; `H-02`'s loop is `BlockBuilder._priced_body`. |
| 2026-12-06 | `DEEPSEEK_AUDIT_12_6_26.md` | Security re-audit | `C-01`, `H-02`, `L-03`, `L-04`, `L-05`, `L-06`, `I-06`, `I-07` | The input to the 12-08 security re-audit, which is where its open items are tracked. |
| 2026-12-08 | `BUG_REPORT_12_8_26.md` | Bug report (buyable clock-witness quorum, slash vesting) | `H-06`, `M-08` | Both fixed in 0.72.0 (the `active_witnesses` age rule; the slashed token coinbase). |
| 2026-12-08 | `DEEPSEEK_AUDIT_12_8_26.md` | Security re-audit of the bond-free rewrite | `C-01`, `H-02`, `H-03`, `H-04`, `H-05`, `L-03` … `L-07`, `I-06`, `I-07` | `H-03` (clock evidence verified against the witness set) and `H-06` in 0.72.0; `H-05`'s *parameter* in 0.72.0 and its *default* in 0.74.0 (`C-04` of the review below). §8.6's witness self-match guard is `WitnessService._is_seat`. `CODE_REVIEW_12_8_26.md` §3 is the current status. |
| 2026-12-08 | `GOAL_ALIGNMENT_12_8_26.md` | Goal alignment | `GA-12-01`, `A-01`, `A-02`, `A-07`, `A-08`, `A-11`, `A-14`, `A-16`, `A-17`, `A-19` | `GA-12-01` (the bootstrap window stopped 21 blocks short of the first spendable coin) is fixed in 0.73.0; `GA-12-02` … `GA-12-07` (documentation) are closed in `docs/design/ONBOARDING.md` and its pointers, shipping as 0.76.0. The rest are the standing issuance questions. |
| 2026-12-08 | `CODE_REVIEW_12_8_26.md` | Whole-tree code review (node, miner, light client, bridge) | `C-01` … `C-06`, `S-01` … `S-04`, `T-01` … `T-04`, `P-01` … `P-03`, `Y-01` … `Y-04` | Actioned in 0.74.0. Appendix C of that document records what landed, what became a ratchet rather than a target, and what was deliberately left. |
| 2026-12-09 | `POST_QUANTUM_REVIEW_12_9_26.md` | Post-quantum review (the Anthropic module-lattice result) | `PQ-01` … `PQ-06` | Actioned in 0.75.0; Appendix A of that document records each disposition. `PQ-02` … `PQ-06` are closed (the revisit trigger, the beacon and collision rows, the `min()` note, the anchoring tests). `PQ-01` — a hash-based third signature leg — is the one finding that changes bytes on the wire. **Decided in 0.76.0:** genesis is not blocked for it. `THREAT_MODEL.md` §6 records the waiver with its four budgets (wire, CPU, dependency, migration) and the freeze-time re-check that can fail; scheme byte `0x02` is reserved and refused (`PROTOCOL.md` 10.5); `docs/design/PQ_MIGRATION.md` is the standing order of work. The leg remains cheapest before genesis, so the freeze re-reads the binding question before it pins a hash. |
| 2026-12-09 | `META_ANALYSIS_12_9_26.md` | Meta-analysis of this directory | none (it restates `F-01` … `PQ-06`) | The status table for the whole directory: which recommendations are still relevant and still unapplied at `d2f23f1`, with the state (`Open` / `Partial` / `Accepted` / `Blocked`) and the citing line for each. Start here before re-opening anything; §7 is the prioritized backlog (its **State** column records what shipped in 0.76.0) and §8 lists, per document, what is left. |

## Probes

`probes/` holds the executable reproductions the reports cite. They are not part
of the test suite (they print and exit 0, and some take seconds by design), so
they are run by hand from the repository root:

| Probe | Cited by | What it prints |
| --- | --- | --- |
| `probes/lock_hold_poc.py` | `CODE_REVIEW_12_8_26.md` Appendix A (`S-01`) | Whether a proof admission holds the node-wide write lock while its chess replay runs. On 0.73.0 block ingest waits ~1.5 s; on 0.74.0 it does not wait at all. |
| `probes/coldstart_check.py`, `coldstart_seeded.py`, `coldstart_register.py`, `coldstart_after_fix.py` | `GOAL_ALIGNMENT_12_8_26.md`, `CHANGELOG.md` 0.73.0 | The bootstrap window before and after the `coinbase_maturity` fix: the heights it covered, and where the first spendable coin lands. |

## Adding a document

Two rules, both learned the hard way:

1. **The date goes in the table in ISO form** even though the filename keeps
   `MM_D_YY`, and the ID namespace is per file. `grep` is not a status tracker.
2. **A finding stays "open" until a later document says otherwise.** When you
   close one, name the file, the section and the release that closed it, so the
   next "is `H-05` fixed?" is a table read rather than an archaeology exercise.
