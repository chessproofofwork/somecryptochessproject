# Goal alignment audit — 2026-12-08

| | |
| --- | --- |
| **Auditor** | Cline (AI-assisted review), steered and spot-checked by the project owner |
| **Date** | 2026-12-08 |
| **Target** | commit `6524f24` (branch `audit-12-7-26`), `sccp 0.72.0` |
| **Status** | **GA-12-01 is fixed** in the working tree on 2026-12-08 and ships as `sccp 0.73.0` -- a consensus change, so it is a coordinated upgrade: `bootstrap_covers_maturity` stretches a premine-free network's proofless window past its first spendable coinbase (mainnet 79 → 101) and rides in `rules_hash`. §2.7 records the change, §12.5 the transcript; `tests/unit/test_coldstart.py` holds the from-genesis regression. **GA-12-02 … GA-12-07 were fixed on 2026-12-09** and ship as `sccp 0.76.0`; they are ticked in §9: they were documentation-only, so no rule, wire format or genesis document changed. The live page they converge on is `docs/design/ONBOARDING.md` (the reserve, the fee burn, the window and the fill rate), `BOOTSTRAP.md` is now pre-11/30 history with no dead link and no stale pin, and the identity cost, finality weight, draw rate and 5,050 ZQWX figures are stated as implemented. §1-§7 below stand as the 2026-12-08 reading; their verdicts move only where they named one of those six rows, and §§2-§6 keep their original citations. |
| **Scope** | The four goals in `README.md` §1 and every row of the capability matrix `README.md:133-152`, checked against `README.md`, `docs/design/**`, `docs/operations/**`, `src/sccp/**`, `genesis/**`, `deploy/**` and the two 2026-12-08 security audits |
| **Out of scope** | A line-by-line cryptographic or EVM-contract audit; new economic modelling beyond `docs/design/ECONOMICS.md`; a live mainnet (none exists) |
| **Method** | Read the goals and the design documents that qualify them; traced engine admission, relay roster sourcing, proof admission, the bootstrap/heartbeat rules, coinbase maturity, the onboarding reserve and fee split, finality weight, genesis allocations and the recovery playbook; grep sweeps; baseline unit tests; four standalone consensus probes (§2.3, §12) that mine a mainnet-shaped chain from genesis, three against `6524f24` and one against the fixed tree |
| **Baseline** | `.venv/bin/python -m pytest tests/unit/test_chain_block.py tests/unit/test_chain_finality.py tests/unit/test_engine_pinning.py tests/unit/test_export_block_games.py tests/unit/test_pq.py -q` → 90 passed; `sccp --version` → `sccp 0.72.0 (protocol v1)`; `python scripts/make_genesis.py --check` → exit 0 |

This is a *goal alignment* review, not a vulnerability audit. It asks one
question per goal: **does the code and the current deployment actually deliver
the property the README claims?** Severity therefore means alignment severity,
not exploit severity:

- **High** — the headline claim is false or unachievable as written today.
- **Medium** — the goal is only partly met; a material policy, trust or
  measurement gap remains.
- **Low** — the design meets the goal but the wording overstates it, or the
  gap is a known trade-off.
- **Info** — context, or a part that is genuinely aligned.

## What changed since the 2026-11-30 audit

Everything the 11/30 audit reported as *policy* has been rewritten, and most of
it now matches the code:

| 11/30 finding | State on 2026-12-08 |
| --- | --- |
| A-01 closed-source engines excluded | **Closed.** Any UCI binary; pinning is opt-in (`src/sccp/cli/miner.py:200-204`, warning only at `cli/miner.py:376`) |
| A-02 permissioned `relay.json` roster | **Closed.** `--roster-source chain` (`src/sccp/cli/matchmaker.py:26-53,160-175`, `src/sccp/miner/epoch_follower.py:79-121`) |
| A-07 draws never archived | **Closed by wording.** The goal now says the archive is decisive-only (`README.md:100-105`) |
| A-08 "well played" is not a protocol property | **Closed by wording.** Matrix row says *Not planned* and points at `PROTOCOL.md` §9.2 (`README.md:140`) |
| A-11 "completely decentralized" | **Closed by wording.** The goal now names the seed list, explorer, witness quorum and drand as trust edges (`README.md:106-110`) |
| A-14 premine versus "no operator holds the coins" | **Closed.** `genesis/mainnet.json` allocates `[]`; `scripts/make_genesis.py --check` passes |
| A-16 no finality gadget | **Closed.** 2/3 win-weighted checkpoints, `finality_min_weight = 0` (`src/sccp/chain/finality.py:14-21,125-160`) |
| A-17 unaudited, no mainnet | **Open**, and correctly labelled *Partial* (`README.md:152`) |
| A-19 no modelled long-term security budget | **Open** (`docs/design/ECONOMICS.md:42-44`); sharper now, because at launch there is no fee revenue at all (§2) |

The bond-free rewrite also removed the capital requirement from the *miner*
side (`docs/design/NO_BOND.md`), so the 11/30 per-goal verdicts cannot simply be
inherited. Re-verification produced **one new High finding that neither
2026-12-08 security audit reports**: the chain as shipped cannot produce its
first post-bootstrap block on a network with no genesis allocation, so
"every coin is a mined subsidy" has no launch path (§2). The rest are
documentation drift around the new onboarding reserve, plus one overstated cost
claim.

---

## 1. Verdict

| Goal | Verdict | One-line reason |
| --- | --- | --- |
| 1. An ongoing engine arena, open by protocol | **Partially met** | Admission and payment are genuinely open (any UCI engine, chain-sourced relay roster, the proof winner is the only paid claim), but the arena has never run on mainnet, and the per-identity fee cost that the matrix cites as the Sybil defence is now paid by the onboarding reserve for any zero-balance identity (GA-12-04). |
| 2. A public archive of decisive, legally verified games | **Partially met** | Decisive PGNs ride in block bodies and snapshots are the only thing the node prunes; draws are excluded by wording. Permanence is still bounded by unfinalised tips and by who runs a node (11/30 A-09, unchanged), and no mainnet has run. No new finding. |
| 3. Non-custodial settlement with decentralized validation | **Partially met** | Keys, DEX and the ownerless HTLC are aligned and the premine is genuinely gone. The launch blocker is fixed: a premine-free mainnet can now be mined from genesis to its first spendable coin and register its first miner (§2.7). What remains is the reserve-replaces-startup-capital story: it is seeded by fees that do not exist at height 0 (GA-12-02) and is documented in a page the README calls history (GA-12-03). |
| 4. A candidate long-term asset, not a proven one | **Not yet met** | Capped supply, hybrid-only keys, replayable consensus and 2/3 win-weighted finality are real, but the asset is unaudited, has never run on mainnet, and `NO_BOND.md` §4 still specifies the finality weight the code deliberately rejected (GA-12-05). It can now launch (GA-12-01 fixed, §2.7); what is missing is the external audit and the run. |

---

## 2. GA-12-01 (High) — mainnet could not mine block 80, so "every coin is a mined subsidy" had no launch path

**Fixed on 2026-12-08 — see §2.7 for the change and §12.5 for the transcript.**
Everything in §2.1-§2.5 is the finding as it stood against `6524f24` and is kept
as the record; every number in them is pre-fix.

This is the only finding in this audit that blocks a goal rather than
qualifying it, so it comes before the per-goal sections.

### 2.1 The claims

> "Mainnet genesis allocates nothing: there is no premine and no custodian to
> hold one, so every coin is a mined subsidy. A new miner can still join a fresh
> chain with no premine, because a slice of each block's fees funds an onboarding
> reserve that pays a zero-balance account's first
> `register`/`availability`/`reveal` fees (fee money is recycled, never
> minted)." (`README.md:110-115`)

> "Genesis allocates **nothing**: there is no premine and no custodian, so every
> ZQWX and C960 is a mined subsidy." (`README.md:356-358`)

> "Because registration is bond-free and never expires, a miner needs no startup
> capital beyond transaction fees, and a slice of each block's fees funds an
> **onboarding reserve** (`onboarding_rebate_bps`, 10% on testnet and mainnet) that
> pays a zero-balance account's first `register`/`availability`/`reveal` fees -
> recycling fees, never minting."
> (`README.md:359-364`)

> "The only issuance is the block subsidy paid to miners, so a chain whose miners
> have all gone offline has to be brought back by people who already hold coins."
> (`docs/operations/REBOOTSTRAP.md:3-7`)

The property claimed is: **a network with no genesis allocation can be started
by mining, and a stranger can then join it.** On mainnet it cannot.

### 2.2 The arithmetic

All of it is consensus code, not policy:

1. **A block may carry no proofs up to height 79.** `bootstrap_end_height`
   returns `epoch_end_height(first_matchable_epoch(params) + 1, params)`
   (`src/sccp/chain/block.py:303-323`), and `required_proofs` returns `0` at or
   below it (`block.py:326-330`). Mainnet has `epoch_length = 20`
   (`src/sccp/config.py:866`) and `availability_lead = 2` (`config.py:868`), so
   the window is heights 1-79, pinned by `tests/unit/test_chain_block.py:166`
   (`bootstrap_end_height(MAINNET) == 79`).
2. **Those blocks mint the subsidy.** `minted_subsidy` returns `block_subsidy`
   for a proofless block inside the window and `0` for a heartbeat above it
   (`block.py:384-396`), so heights 1-79 can pay 50 ZQWX each to whoever mines
   them: 3,950 ZQWX in total.
3. **Coinbase value is unspendable for 100 blocks.** `coinbase_maturity = 100`
   on mainnet (`config.py:881`), and `release_matured` only moves a credit once
   `credit_height + maturity <= height` (`src/sccp/chain/state.py:1452-1466`).
   The first coin, credited at height 1, becomes spendable at height 101.
4. **Block 80 owes 3 proofs.** `required_proofs` returns `wins_required`
   (`config.py:870`) above the window, and a proof is only valid from a miner on
   that epoch's matchable roster (`block.py:806-816`), which requires paid
   `register`/`availability`/`reveal` transactions (`src/sccp/chain/tx.py:239-249`).
5. **The proofless escape needs a fee-paying transaction.** Above the window a
   proofless block is admissible only with *exactly one* transaction
   (`block.py:930-942`) and it mints nothing (`block.py:384-396`). A
   transaction's fee must be covered by the sender's spendable balance at the
   start of the block (coinbase arithmetic at `block.py:1242-1270`), and the only
   other possible payer is the onboarding reserve (`tx.py:271-296`).
6. **The reserve is empty at height 0.** It is credited 10% of each block's fees
   (`onboarding_rebate_bps = 1_000`, `config.py:884`; credit at
   `block.py:1249-1279`). Every block up to height 79 is either proofless (no
   fee-paying transaction is possible, because nobody holds a spendable coin) or
   a bootstrap-only block whose transactions all fail the same balance test. So
   the reserve balance is 0 and `_onboarding_sponsored` returns `False`
   (`tx.py:296`).

Therefore **heights 80-100 need 21 fee-paying transactions from an account that
does not exist**: the bootstrap miner holds 3,950 ZQWX of *immature* coinbase and
0 spendable, nobody else holds anything, and the reserve that is meant to pay a
newcomer's way in is funded only by fees.

### 2.3 Reproduction

A mainnet-shaped chain (mainnet parameters, drand off and `seal_bits = 0` so the
probe is about the proof/maturity arithmetic rather than hashing; neither change
touches those numbers) loaded from the real `genesis/mainnet.json` and mined with
the real `BlockBuilder`:

```text
miner sccp1qykc52mnslyx8hnzr0nmgqk8rftasawqwgzeflhfkvwfvl08t67dkyl0aql
genesis accounts: 0
reserve balance: 0
bootstrap_end_height: 79  coinbase_maturity: 100
tip=79 required_proofs=3
spendable=0 immature=395000000000 queue=79
next block built?: False
heartbeat tx refused: MempoolError: transaction rejected (balance):
  sccp1qykc… cannot cover the transfer of 1001 with a spendable balance of 0
```

The builder returns `None` at height 80 because the pool holds no proof and no
transaction it can select, and the only transaction the miner could afford to
create is rejected at admission because 3,950 ZQWX are immature and 0 are
spendable. The full probe is in §12.1; §12.3 shows the same wall from the
transaction side, with a `min_fee` `register` refused at genesis and again at
height 79, and `_onboarding_sponsored` returning `False` both times.

### 2.4 Why the test suite and testnet never see it

- **Testnet has the same shape** (`bootstrap_end_height = 19`,
  `coinbase_maturity = 40`, `epoch_length = 5`) but `genesis/testnet.json`
  allocates 1,000,000 ZQWX to the public faucet key, and `genesis/devnet.json`
  allocates 1,000,000 as well. A funded keeper can therefore bridge the window:
  `deploy/drip_testnet_traffic.py` does exactly that in the e2e stack and
  `docs/operations/REBOOTSTRAP.md:53-64` prescribes the same loop by hand.
  Mainnet has neither allocation.
- **No test mines a premine-free chain past its bootstrap window.** The unit
  test pins the boundary rather than the block after it
  (`tests/unit/test_chain_block.py:164-171`); the chains that are mined past the
  boundary in tests use devnet/testnet parameters
  (`tests/unit/test_play_miner.py:703`, `tests/unit/test_chain_finality.py:600`)
  and therefore have a faucet; the e2e assertions only require
  `height >= bootstrap_end_height` on testnet/devnet
  (`tests/e2e/test_container_smoke.py:296-298,412-414,946,1048`).

### 2.5 Why the recovery playbook does not cover it

`docs/operations/REBOOTSTRAP.md` is written for a chain that *ran*: step 1 is
"from any account that already holds ZQWX, send ~3 fees of dust"
(`REBOOTSTRAP.md:43-51`). At height 0 no such account exists. The doc's own
diagnosis - "the onboarding reserve starts empty on a brand-new chain and only
fills from fees, and fees need a matured balance" - *is* the deadlock; it is
presented as the reason a returning miner must pay, not as a launch blocker. The
21 blocks between the bootstrap window and the first matured coin are never
mentioned.

### 2.6 Fixes, cheapest first

1. **Extend the proofless window to at least maturity** (**shipped**, §2.7). One
   expression, no new parameter required to compute it:
   `bootstrap_end_height = max(epoch_end_height(...), params.coinbase_maturity + 1)`.
   It changes which blocks are valid, so it is a genesis/rules-hash change before
   mainnet freezes, exactly like the other post-11/30 changes. Cost: 22 more
   subsidy blocks (1,100 ZQWX) minted without proofs — the window moves from 79 to
   101, so the proofless grant over the first 101 blocks is 5,050 ZQWX rather than
   3,950 (corrected from an earlier draft of this section, which counted 21 blocks)
   — and a chain that can always be carried from genesis to its first spendable
   coin by its own miners.
2. **Allow a transaction-free heartbeat below maturity.** A heartbeat mints
   nothing and earns only seal work (`block.py:333-361`), so the
   exactly-one-transaction rule could be relaxed for `height <= coinbase_maturity`.
   This keeps the 79-block window intact but leaves the chain open to padding for
   21 blocks; it needs a height-bounded rule and a `PROTOCOL.md` §12 sentence.
3. **Lower mainnet `coinbase_maturity` to below the window** (e.g. 60). It works
   arithmetically and weakens reorg safety for coinbase spends; not recommended
   for a first launch.
4. **Ship an ignition grant.** A genesis allocation is the obvious alternative and
   the one the project just removed; it restores a custodian and contradicts goals
   3 and 4. Do not.

Whichever is chosen, add the regression test that would have caught this: **mine
a fresh premine-free chain from genesis to `coinbase_maturity + epoch_length`
using only the block builder, for every shipped network's parameters**, and
assert the height is reached. That test turns "a premine-free chain is
self-starting" into something CI enforces.

### 2.7 Status: fixed (2026-12-08)

Option 1 of §2.6 is in the tree. Four files carry it:

- **`src/sccp/config.py`** adds `bootstrap_covers_maturity: bool = True` to
  `NetworkParams`: "the proofless window reaches the first spendable coinbase".
  It is a *field* rather than a bare `max()` in the derivation because it changes
  which blocks are valid, and `rules_hash` has to notice (audit D-14). A node on
  the old rule set now computes a different `rules_hash`, refuses the shipped
  genesis, and refuses a peer that reports a different one, instead of forking
  silently at height 80. Testnet and devnet set it to `False`: both allocate the
  public faucet at genesis, so a fee is payable from height 0, and both hand their
  deploy stack over at the first matchable epoch
  (`deploy/bootstrap_testnet_stack.py: BOOTSTRAP_HEIGHT`).
- **`src/sccp/chain/block.py`** makes `bootstrap_end_height` the maximum of the
  epoch bound and `coinbase_maturity + 1`, with the reasoning in the docstring.
  Window ends: mainnet 101 (was 79), testnet 19 (unchanged), devnet 3 (unchanged).
- **`genesis/{mainnet,testnet,devnet}.json`** and the three pins in `config.py`
  are regenerated (`scripts/make_genesis.py`, then `--check` exits 0). Mainnet
  still allocates `[]` — no premine, no grant, no custodian. The only mainnet
  difference is 22 more blocks that mint the subsidy without a proof.
- **`tests/unit/test_coldstart.py`** is the from-genesis self-start test. It mines
  a chain whose genesis funds nobody to the end of the window with the real
  `BlockBuilder` and validator, and asserts: the coin credited at height 1 is
  spendable at the tip; the first miner's `register` is admitted and mined at the
  first post-window block as a one-transaction heartbeat that mints no subsidy;
  three further fee-paying heartbeats carry the chain away from the window; and
  `bootstrap_covers_maturity = False` on the same parameters still reproduces the
  old stall. A fifth test states the guard over the shipped parameters: **no
  network whose genesis allocates nothing may set the floor aside.**

Probe 4 (§12.5) is the same pair of scenarios in one transcript. The old rule set
stops at 79 with `spendable=0 immature=395000000000` and refuses the `register`;
the shipped one reaches 101 with `spendable=5000000000`, mines
`register at 102 (type=register) engine=stockfish`, and keeps moving with
heartbeats that also start filling the onboarding reserve (`reserve=400` after
three `min_fee` transfers). Launch is unblocked without a premine: the first miner
is paid by mining, and from block 102 on the chain is a normal chain that owes
proofs and can fund newcomers from fees.

One operational consequence falls out of the same code and is worth stating
because it surprised this audit while writing the test: `_check_body` rejects a
body transaction that *imitates the coinbase*, i.e. a `transfer` from the block's
own miner at nonce 0 (`block.py:1064-1066`). The first miner's first body
transaction therefore has to be something else - a `register` is the natural
choice, and the test does exactly that - after which its transfers carry nonce 1
and are accepted. It is not a defect (the coinbase already pays that account at
that height), but a launch miner whose first transaction is a transfer will see
the block rejected instead of its transfer refused.

## 3. Goal 1 — an ongoing engine arena, open by protocol

> "**An ongoing engine arena, open by protocol.** Any UCI engine can play;
> Stockfish is the default reference engine, not an admission requirement. Miners
> play under the same pairing, opening and proof rules, but not on the same
> hardware … A win contributes to a block claim that pays the subsidy; a draw
> earns nothing." (`README.md:92-99`)

**Verdict: partially met.**

### 3.1 What is aligned

| Claim | Evidence |
| --- | --- |
| Any UCI engine, no allow-list | `open_engine`; pinning is opt-in (`--require-pinned-engine`, `src/sccp/cli/miner.py:200-204`), and an unpinned engine only earns a warning (`cli/miner.py:376`); the only refusals are "not UCI" and "too weak to finish in the move limit" |
| The protocol, not an operator, picks the pairing | Beacon-drawn pairs; the relay roster is read from the chain under `--roster-source chain` (`src/sccp/cli/matchmaker.py:26-53,160-175`, `src/sccp/miner/epoch_follower.py:79-121`) |
| Payment is win-only | A block's subsidy goes to the proof winner, and the winner must be that block's miner (`src/sccp/chain/block.py:796-799`); a proofless heartbeat mints nothing (`block.py:384-396`) |
| Real value, settled by consensus | Value moves in ordinary transactions; the node is the arbiter; no operator can rewrite a settlement |

"Paid for winning, never just for uptime" is what `minted_subsidy` implements for
every block outside the bootstrap window: the subsidy then requires a proof, and
uptime earns only seal work, which buys no coins (`block.py:383-397`). Inside the
window the rule is inverted - the proofless blocks up to `bootstrap_end_height`
each earn the full subsidy (GA-12-07, §6.4).

### 3.2 GA-12-04 (Medium) — the identity cost the matrix leans on is now paid by the reserve

The matrix row that closes the Sybil question rests on per-identity fees:

> "**Sybil or collusion resistance is cryptographic** — **Not planned** … the
> per-identity availability/reveal fees and the win-weighted finality make it
> costly but not cryptographic" (`README.md:137`)

and §3.3 says the same:

> "Registration is bond-free and never expires, so an identity keeps paying
> availability/reveal fees and must settle real wins to gain finality weight"
> (`README.md:263-266`)

The code no longer charges a zero-balance identity anything:
`_onboarding_sponsored` pays an onboarding transaction's fee from the reserve
whenever `account.balance < tx.fee` (`src/sccp/chain/tx.py:271-296`), for
`register`, `availability` and `reveal` alike (`tx.py:239-241`), and it is active
from genesis, because `onboarding_rebate_height` is unset on every shipped
network (`config.py:662-672,884`). A Sybil operator that wants free identities keeps them
at zero balance - forward any subsidy out, and the next epoch's
`availability`/`reveal` (2 × `min_fee` = 2,000 units per identity per epoch) are
sponsored again. The probe in §12.2 shows the sponsorship firing.

What bounds the attack is the reserve's **inflow**, not the attacker's capital:
10% of all fees (`onboarding_rebate_bps = 1_000`, `config.py:884`) split into
`min_fee` slices - which is why `H-04` of `DEEPSEEK_AUDIT_12_8_26.md` (§8.2) caps
sponsored identities at `reserve // min_fee` and why `BOOTSTRAP.md:254-264` calls
the sponsored fee a hard `min_fee` cap.

So the true statement is *"identity creation is free at the margin and bounded by
other users' fee volume"*, not *"an identity keeps paying fees"*. The goal itself
("Not planned" for cryptographic Sybil resistance) is unaffected, and §3.3 is
candid that the gap is closed "by cost and pairing diversity"; but the cost being
cited is now a 10% rebate on other people's fees. Suggested wording:

> "Identity creation costs fees, and the protocol sponsors those fees for a
> zero-balance account out of an onboarding reserve funded by 10% of block fees.
> The number of identities the reserve can sponsor is bounded by the fee volume of
> the rest of the network, not by an attacker's capital. Real wins and pairing
> diversity are the remaining defence."

### 3.3 GA-12-06 (Low) — "difficulty retargeting accounts for the observed draw rate" is not implemented

> "Draws earn no credit and do not produce a proof. … Difficulty retargeting
> accounts for the observed draw rate." (`README.md:302-305`)

`src/sccp/chain/difficulty.py` has no draw term: its inputs are the seal/chess
work in the retarget window and its output is a per-tier target. A draw reaches
it only as *a longer block interval* (a drawn game still takes a round), which the
`wins_required` retarget then reads indirectly. Suggested wording: "a draw costs a
round and shows up only as a slower block interval".

### 3.4 No other divergence

- The matrix's "same rules, not same hardware" row is honest: the engine is the
  only free variable, and the documented override (`nodes_per_move`) is a
  parameter, not a private rule.
- The "arena has never run on mainnet" gap is inherited (A-17) and already marked
  *Partial* in the matrix; it is not re-raised here beyond §2, which is the reason
  it *cannot* run yet.

---

## 4. Goal 2 — a public archive of decisive, legally verified games

> "**A public archive of decisive, legally verified games.** A win becomes a
> `WinProof`, and the games stored in block bodies are public, replayable and never
> pruned by the node. Draws are not proofs, are not committed to the chain and do
> not affect ratings. "Well played" is not a consensus property, and the archive
> is only as permanent as the chain's finality: a 2/3 win-weighted checkpoint is
> not reorged, but an unfinalised tip can be." (`README.md:100-105`)

**Verdict: partially met. No new finding.**

### 4.1 What is aligned

| Claim | Evidence |
| --- | --- |
| Decisive games only | A proof requires a decisive result: `"draws are valid PGNs, but a proof needs a win"` (`src/sccp/chess/pgn.py:584-585`); the transcript validates the PGN with `require_win=True` and raises on a draw (`src/sccp/protocol/transcript.py:648,656-657`), and the matrix marks draw attestation *Not planned* (`README.md:139`) |
| Co-signed PGN in the block | Each proof carries the transcript plus both seats' signatures; `termination`/`move_evidence` are validated (`block.py:848-849`) |
| The chain *is* the archive | Bodies are stored verbatim and read back by `export_pgn` (`src/sccp/chain/storage.py:374`); `scripts/export_block_games.py` writes them out, covered by `tests/unit/test_export_block_games.py` |
| Nothing prunes history | `save_snapshot(..., keep=...)` prunes **snapshots**, never blocks (`storage.py:297-306`); the block and proof tables are append-only |
| An operator cannot rewrite it | Every node re-validates the same bodies; a rewritten history fails the proof and hash checks (`src/sccp/protocol/verification.py`) |

### 4.2 What is still not delivered (inherited, unchanged)

- **Permanence is bounded by finality and by who runs a node** - 11/30 A-09. The
  goal now says so itself ("only as permanent as the chain's finality",
  `README.md:104-105`), and the matrix marks it *Partial* (`README.md:141`);
  testnet resets still drop games and mainnet has never run.
- No mainnet archive exists (A-17), so "public" is, today, a testnet property.

The 11/30 A-07 (draws claimed as archived) is closed: the goal and the matrix now
say "decisive only" in the same breath as the claim.

---

## 5. Goal 3 — non-custodial settlement with decentralized validation

> "**Non-custodial settlement with decentralized validation.** User keys, the DEX
> and the HTLC bridge have no operator custodian, and any full node can validate
> the public record. The deployment is not completely decentralized: the seed list,
> explorer origin, clock-witness quorum and drand each add an operator or external
> trust edge." (`README.md:106-110`)

**Verdict: partially met. The launch blocker (GA-12-01) closed on 2026-12-08
(§2.7); GA-12-02 and GA-12-03 remain.**

### 5.1 What is aligned

| Claim | Evidence |
| --- | --- |
| Keys client-side | The wallet holds hybrid keys locally and the node never signs for a user (`src/sccp/crypto/wallet.py`, `src/sccp/wallet/service.py`, `README.md:143`) |
| Escrow is a consensus DEX | Orders and trades are consensus objects re-validated by every node (`src/sccp/chain/dex.py`, `README.md:144`) |
| Ownerless HTLC | `contracts/EthHtlc.sol` has no owner, admin or upgrade path; the consensus-side leg is a hashlock/timeout transaction (`README.md:144`) |
| No premine, no custodian | `genesis/mainnet.json` allocates `[]`; `scripts/make_genesis.py --check` exits 0; matrix row marked *Shipped* (`README.md:147`) |
| The reserve cannot be drained | The reserve address is a well-formed hybrid blob nobody holds a key for (`tx.py:251-269`), so only the protocol rules spend it (`tx.py:271-296`, `block.py:1245-1253`), and a funded account is never sponsored |

### 5.2 GA-12-01 (High) — the premise had no launch path (**fixed**, §2.7)

"Every coin is a mined subsidy" (`README.md:110-111`, matrix row
`README.md:147`) is true of *genesis* and was false of *a chain that can be
started*: the first post-bootstrap block could not be mined (§2). Goal 3 is the
goal the High finding hit hardest - the non-custodial design is sound and
unimplementable on mainnet until the bootstrap window reaches maturity. It does
now: heights 1-101 mint the subsidy prooflessly, the coin from height 1 is
spendable at 101, and the first `register` lands in block 102 (§2.7, §12.5).

### 5.3 GA-12-02 (Medium) — the reserve fills more slowly than the playbook says

`README.md:112-115` and `REBOOTSTRAP.md:43-51` present the reserve as the thing
that pays a newcomer's first three transactions. The arithmetic:

- `min_fee` = 1,000 units; onboarding = `register` + `availability` + `reveal` =
  3,000 units (`REBOOTSTRAP.md:50`).
- `onboarding_rebate_bps` = 1,000 of each transaction's **fee**, so a `min_fee`
  transaction adds 100 units to the reserve (`block.py:1249-1253`).
- Therefore **~30 fee-paying transactions must settle before the reserve can
  sponsor one newcomer**, not "once any settled block carries a fee"
  (`REBOOTSTRAP.md:51`).
- Sponsored transactions return 10% of their own fee to the reserve, so the net
  cost per sponsored newcomer is ~2,700 units ≈ 27 fee-paying transactions.

Probe 2 (§12.2) measures it: ten `min_fee` transfers left the reserve at exactly
1,000 units - enough to sponsor **one** transaction, not one newcomer.

The cap logic (`H-04`, `DEEPSEEK_AUDIT_12_8_26.md` §8.2) is right and the probe
confirms it; only the sentence describing *how fast the reserve fills* is wrong,
and that is the sentence a first operator will plan against. Suggested wording:
"the reserve fills at 10% of fees, so each sponsored newcomer costs about 27
settled fee-paying transactions."

### 5.4 GA-12-03 (Medium) — the mechanism's design note is filed as history

> "… fees (fee money is recycled, never minted). The rationale is
> [`NO_BOND.md`](docs/design/NO_BOND.md); the superseded premine policy is kept for
> history in [`BOOTSTRAP.md`](docs/design/BOOTSTRAP.md)." (`README.md:114-117`)

Three problems in one passage:

1. `README.md:115` names `NO_BOND.md` as "the rationale", but the reserve itself
   is not in it: `NO_BOND.md` uses "onboarding" only for the availability lead
   (`NO_BOND.md:292,311`) and never mentions the reserve, the rebate or the fee
   burn (grep for `reserve|rebate|burn` finds only bond slashing).
2. `docs/design/BOOTSTRAP.md:3-6` says "The policy below is kept for history
   only", yet lines 234-279 of that file (`## 8. Recovery controls`) are the
   **only** design text for the onboarding reserve and the fee burn, and they are
   what the code cites (`tx.py:247-248`, `tx.py:280-281`, `REBOOTSTRAP.md:35`).
3. `REBOOTSTRAP.md:35` sends the reader back to `BOOTSTRAP.md` "for the design
   rationale", so the operational doc points at the document the goal declares
   superseded.

The historical half also has a dead reference: `BOOTSTRAP.md:18` links
`genesis/mainnet-premine.json`, which no longer exists (`ls genesis/` →
`devnet.json`, `testnet.json`, `mainnet.json`), and `BOOTSTRAP.md:49` still quotes
a mainnet genesis hash `8e32ae…` while `MAINNET.genesis_hash` is `24f654…`
(`src/sccp/config.py:903`, verified by `scripts/make_genesis.py --check`).

Fix: move `BOOTSTRAP.md` §8 into `NO_BOND.md` (it *is* the bond-free onboarding
policy) or into a new `docs/design/ONBOARDING.md`; retitle `BOOTSTRAP.md` as
pre-11/30 history; drop the dead genesis reference and the stale hash; then point
`README.md:115-117` at the live document.

### 5.5 No other divergence

The *Partial* row "Venue and operations are decentralized" (`README.md:146`) is an
accurate statement of the goal, and the goal text itself now names the seed list,
explorer origin and witness keys as trust edges rather than claiming "completely
decentralized" (11/30 A-11 closed).

---

## 6. Goal 4 — a candidate long-term asset, not a proven one

> "**A candidate long-term asset, not a proven one.** Supply is capped at
> 21,000,000 ZQWX and issued on a predictable halving schedule; keys are hybrid
> Ed25519 + ML-DSA-65 with no classical fallback; consensus rules replay from the
> chain, and a 2/3 win-weighted checkpoint is final. It is unaudited and has never
> run on mainnet, so long-term safety remains a research hypothesis."
> (`README.md:118-122`)

**Verdict: not yet met - and the last sentence is doing a lot of work.**

### 6.1 What is aligned

| Claim | Evidence |
| --- | --- |
| Capped supply, predictable schedule | `subsidy = 50`, `halving_interval = 210_000`, `max_supply = 21_000_000` (`config.py:878-880`), enforced in consensus and tested |
| Post-quantum hybrids, no fallback | Version-1 addresses require Ed25519 **and** ML-DSA-65; there is no v0 path (`src/sccp/crypto/keys.py`, `tests/unit/test_pq.py`, `README.md:149`) |
| Consensus verifiable from the chain | Blocks, proofs, transactions, DEX state and timeouts replay from the public record (`src/sccp/protocol/verification.py`, `README.md:150`) |
| Checkpoint finality | 2/3 win-weighted attestations (`src/sccp/chain/finality.py:14-21,125-160`); a finalised height cannot be reorged (`src/sccp/chain/chain.py:391-400`); equivocation burns unvested rewards and resets weight (`README.md:151`) |
| "Unaudited, never on mainnet" | Explicitly *Partial* (`README.md:152`); no mainnet exists |

### 6.2 GA-12-01 (High) — "candidate long-term asset" needs a launch (**fixed**, §2.7)

The goal is deliberately modest, but a capped-supply asset that cannot produce its
80th block is not a candidate for anything yet (§2). This is the one finding that
had to close before goal 4 could be assessed on its merits, and it is closed; the
verdict below still rests on A-17 (no external audit, no mainnet) and GA-12-05.

### 6.3 GA-12-05 (Low) — `NO_BOND.md` §4 still specifies the finality weight the code rejected

`finality.py:129` cites `NO_BOND.md` §4 as normative. That section still says the
weight is `max(1, wins)` - "The default is `max(1, wins)`" (`NO_BOND.md:146`) - so
every registered identity starts with weight 1. The shipped floor is **0**
(`finality_min_weight = 0`, `config.py:892`; `finality.py:134-141`), which is the
fix for `H-05` of `DEEPSEEK_AUDIT_12_8_26.md` (§8.3): with a floor of 1, zero-win
Sybil identities could supply 2/3 of the attestation weight without playing a
game. A reader implementing from §4 rebuilds exactly that attack, and
`THREAT_MODEL.md:16` repeats the stale default.

§8 also lists `wins_window` among the shipped parameters (`NO_BOND.md:245`), and
§10 offers a "capped/windowed variant" of the weight function (`NO_BOND.md:305`);
no such field exists (`grep wins_window src/sccp` → 0 hits). The retarget reads the
epoch record's settled proofs instead.

Fix: update §4/§8/§10 (and `THREAT_MODEL.md:16`) to the shipped rule
(`max(finality_min_weight, wins)` with the floor at 0, and why), or mark §4 as the
historical design and point at `config.py`/`finality.py` for live values.

### 6.4 GA-12-07 (Low) — the bootstrap window is itself an unclaimed 5,050 ZQWX first-miner grant

Not a premine - genesis allocates nothing - but heights 1-101 pay 50 ZQWX each
with no proof required (`block.py:303-341`), so whoever runs first collects
5,050 ZQWX (0.024% of the cap) at zero competitive cost while later miners must
win games. That is inherent to a bootstrapped premine-free chain (Bitcoin's first
blocks have the same shape) and it is not wrong; it is simply unstated in the
goals, the matrix or `NO_BOND.md`. The fix for GA-12-01 grew it from 3,950 ZQWX
over 79 blocks to 5,050 over 101, because the window has to outlast
`coinbase_maturity`; that makes the disclosure one line more necessary, not less.
Suggested disclosure beside `README.md:110-111`:

> "The first `bootstrap_end_height` blocks need no proof and pay the subsidy, so an
> early miner collects `bootstrap_end_height × subsidy` (5,050 ZQWX on mainnet,
> 101 blocks, which is the window it takes for the first coinbase to mature)
> before the proof requirement binds."

### 6.5 Inherited, not re-raised

- **A-17**: no external audit, no mainnet - already *Partial* (`README.md:152`).
- **A-19**: no tail emission and negligible fees leave no modelled long-term
  security budget (`docs/design/ECONOMICS.md:42-44`). §2 sharpens it: at launch
  there are no fees at all, so the reserve and burn are both zero and the subsidy
  is the only revenue.

---

## 7. Documentation contradictions at a glance

Every item below is a place where two files disagree about a goal. None is a code
defect; each is a way a careful reader is misled.

| # | Where | Says | Reality |
| --- | --- | --- | --- |
| GA-12-01 | `README.md:110-117`, `README.md:356-358` | a premine-free chain can be started and joined | it stopped at height 79 on mainnet (§2); **closed** by the maturity floor, window now 101 (§2.7) |
| GA-12-02 | `REBOOTSTRAP.md:51` | "Once any settled block carries a fee, the reserve funds everyone after that" | 10% of fees ⇒ ~27-30 fee-paying transactions per sponsored newcomer |
| GA-12-03 | `README.md:115-117` + `BOOTSTRAP.md:3-6` | the reserve is documented in a superseded page | `BOOTSTRAP.md` §8 is the only design text for it, and `NO_BOND.md` never mentions it |
| GA-12-03 | `BOOTSTRAP.md:18,49` | links `genesis/mainnet-premine.json`, quotes hash `8e32ae…` | file deleted; `MAINNET.genesis_hash` is `4dbbfd…` (`config.py:903`) |
| GA-12-04 | `README.md:137`, `README.md:263-266` | per-identity fees make Sybil costly | the reserve pays those fees for any zero-balance identity (`tx.py:271-296`) |
| GA-12-05 | `NO_BOND.md` §4/§8/§10 | finality weight `max(1, wins)`; `wins_window` exists | floor is 0 (`config.py:892`); no `wins_window` field exists |
| GA-12-06 | `README.md:304-305` | difficulty retargeting accounts for the draw rate | no draw term in `difficulty.py` |
| GA-12-07 | `README.md:110-111` | every coin is a mined subsidy | true, but the first 5,050 ZQWX need no proof (§6.4) |

---

## 8. Suggested goal wording

Minimal edits to `README.md` §1 that would make the page true today, in the
current voice:

```diff
 - **An ongoing engine arena, open by protocol.** Any UCI engine can play;
   Stockfish is the default reference engine, not an admission requirement.
   Miners play under the same pairing, opening and proof rules, but not on the
   same hardware: consensus cannot observe engine identity, search limits or
   machine speed. A win contributes to a block claim that pays the subsidy; a
   draw earns nothing. The relay can now build its roster from chain
   registrations and availability (`--roster-source chain`), so admission does
-  not require an operator to edit `relay.json`.
+  not require an operator to edit `relay.json`. The arena has run on testnet
+  and devnet only, and identity cost is subsidised: the onboarding reserve pays
+  a zero-balance account's first fees, so the number of free identities is
+  bounded by other players' fee volume, not by a miner's capital.
@@
 - **Non-custodial settlement with decentralized validation.** User keys, the
   DEX and the HTLC bridge have no operator custodian, and any full node can
   validate the public record. The deployment is not completely decentralized:
   the seed list, explorer origin, clock-witness quorum and drand each add an
   operator or external trust edge. Mainnet genesis allocates nothing: there is
-  no premine and no custodian to hold one, so every coin is a mined subsidy. A
-  new miner can still join a fresh chain with no premine, because a slice of each
-  block's fees funds an onboarding reserve that pays a zero-balance account's
-  first `register`/`availability`/`reveal` fees (fee money is recycled, never
-  minted). The rationale is [`NO_BOND.md`](docs/design/NO_BOND.md); the superseded
-  premine policy is kept for history in
-  [`BOOTSTRAP.md`](docs/design/BOOTSTRAP.md).
+  no premine and no custodian to hold one, so every coin is a mined subsidy.
+  The first `bootstrap_end_height` blocks (5,050 ZQWX on mainnet) pay that
+  subsidy without a proof. A new miner joins a *running* chain because a slice
+  of each block's fees funds an onboarding reserve that pays a zero-balance
+  account's first `register`/`availability`/`reveal` fees (fee money is
+  recycled, never minted, at a rate of about 27 settled fee-paying transactions
+  per sponsored newcomer). A premine-free chain is *started* by mining too: the
+  bootstrap window runs to height 101, where the coin credited at height 1
+  matures, so the first miner can pay its own `register` fee and later miners are
+  sponsored by the reserve (audit GA-12-01). The reserve and fee-burn rationale
+  is
+  [`BOOTSTRAP.md`](docs/design/BOOTSTRAP.md) §8; [`NO_BOND.md`](docs/design/NO_BOND.md)
+  covers bond-free admission, and the superseded premine policy is
+  [`BOOTSTRAP.md`](docs/design/BOOTSTRAP.md) §1-§7.
```

And two matrix rows (`README.md:137`, `README.md:147`):

```diff
-| 1 | Sybil or collusion resistance is cryptographic | **Not planned** | Self-play remains possible; the beacon-chosen pairing, the per-identity availability/reveal fees and the win-weighted finality make it costly but not cryptographic …
+| 1 | Sybil or collusion resistance is cryptographic | **Not planned** | Self-play remains possible; the beacon-chosen pairing, settled wins and win-weighted finality make it costly, and identity cost is bounded by other users' fee volume because an onboarding reserve funded by 10% of fees pays a zero-balance account's first fees, so it is not cryptographic …
-| 3 | The genesis grant has no custodian | **Shipped** | Mainnet has no genesis allocation: there is no premine to hold …
+| 3 | The genesis grant has no custodian | **Shipped** | Mainnet genesis allocates nothing, and the bootstrap window runs to height 101, so a premine-free chain can be mined from genesis (GA-12-01 fixed) …
```

---

## 9. Recommended order of work

| Pri | Item | Why now |
| --- | --- | --- |
| **P0** | **Done 2026-12-08** (§2.7): GA-12-01 fixed with `bootstrap_covers_maturity` plus the from-genesis self-start test | Nothing in goal 3 or 4 could be evaluated until a mainnet-shaped chain could be mined at all |
| **P0** | **Done**: landed as a genesis/rules-hash change -- the new field rides in `rules_hash` and all three genesis documents are re-pinned | It is a consensus change; after freeze it is a fork |
| **P1** | Fix GA-12-03: move `BOOTSTRAP.md` §8 into `NO_BOND.md` (or `ONBOARDING.md`), retitle the rest as history, delete the dead link and stale hash | The live mechanism has no live design page, and the code comments point at the dead one |
| **P1** | Fix GA-12-02 wording in `REBOOTSTRAP.md:51` | First operators will size their keeper from that sentence |
| **P1** | Fix GA-12-05: `NO_BOND.md` §4/§8/§10 weight floor and `wins_window` | §4 is cited as normative by `finality.py` and specifies the rejected rule |
| **P2** | GA-12-04 (identity cost) and GA-12-06 (draw rate) wording | Two sentences in the README |
| **P2** | GA-12-07 disclosure of the bootstrap subsidy | One sentence, and it pre-empts the "hidden premine" criticism |
| **P3** | Rehearse a launch on a mainnet-parameter devnet (same maturity, same window, no faucet) in CI | Turns §2 into a permanently tested property |

---

## 10. Relationship to the 2026-12-08 security audits

- `docs/audits/BUG_REPORT_12_8_26.md` (`H-06`, `M-08`) and
  `docs/audits/DEEPSEEK_AUDIT_12_8_26.md` (`H-03`, `H-04`, `H-05`, `L-07`) cover
  *exploitable* defects, and all six have landed fixes (`DEEPSEEK_AUDIT_12_8_26.md`
  §8, `BUG_REPORT_12_8_26.md` §2-§3).
- This audit adds **one** finding those two do not raise: GA-12-01. It is a
  liveness/consensus interaction no exploit test would surface, because the suite
  and both deployed networks always have a funded account.
- GA-12-04 touches the same code as `H-04` without reopening it: `H-04` fixed the
  sponsored *amount* (`min_fee`, not the sender's number) and the cap
  (`reserve // min_fee`); the residual point here is that the README still presents
  the sponsored fee as a cost the newcomer pays.
- GA-12-05 records the documentation drift left by the `H-05` fix: the code is
  right, the design page still specifies the vulnerable rule.

---

## 11. Limits of this audit

- No mainnet exists, so every "aligned" verdict is a statement about *rules and
  tests*, not about an operating network. A testnet run cannot falsify a claim
  about mainnet economics.
- The probes in §12 mine a mainnet-shaped chain with drand disabled and
  `seal_bits = 0`. Those switches change *how fast* a block is sealed, not the
  bootstrap window, the maturity rule or the fee rule, which are the ones under
  test. A seal-enabled replay would produce the same height-79 stop with a much
  longer runtime.
- Economics beyond the mechanics (does the subsidy actually pay for compute?) is
  taken from `docs/design/ECONOMICS.md` and the 11/30 audit (A-19) rather than
  re-modelled here.
- No external audit has reviewed this document either.

---

## 12. Method and reproduction

Probes 1-3 were run against `6524f24` and are kept verbatim as the record of the
finding; the scripts are committed under [`probes/`](probes/) so a reviewer can
re-run them against that commit (`git stash` the GA-12-01 fix, or set
`bootstrap_covers_maturity=False` on the parameters, which is what probe 4's first
scenario does). Probe 4 (§12.5) runs the same two scenarios against the fixed
tree.

### 12.1 Probe 1 — can a premine-free mainnet-shaped chain produce block 80?

```bash
cd /Users/nate/Code/somecryptochessproject
.venv/bin/python docs/audits/probes/coldstart_check.py
```

```python
# chain-mechanics only: drand off (offline), no seal work; economics untouched
params = MAINNET.model_copy(update={"genesis_hash": None, "drand_chain": None, "seal_bits": 0})
document = json.loads((ROOT / "genesis/mainnet.json").read_text())
document.pop("hash", None)                      # the pin is for the shipped params
block, state = parse_genesis_document(params, document)
chain = Chain(params=params, genesis_block=block, genesis_state=state)

keypair = hybrid_keypair_from_seed(bytes([7]) * 32)   # the only miner, no coins
stamp = block.header.timestamp + 1
while chain.height < bootstrap_end_height(params):    # 1 .. 79
    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    builder = BlockBuilder(params=params, chain=chain, mempool=pool, keypair=keypair)
    candidate = builder.build(timestamp=stamp)
    assert candidate is not None                      # proofless blocks are allowed here
    chain.add_block(candidate)
    stamp += params.target_block_seconds

print(required_proofs(params, chain.height + 1, params.wins_required))  # 3
print(builder.build(timestamp=stamp) is not None)                       # False
# and the heartbeat transaction the next block needs:
tx = sign_transaction(keypair, Transaction(..., type=TxType.TRANSFER,
        fee=params.min_fee, payload={"to": other, "amount": 1,
                                     "public_key": keypair.public_key_bytes.hex()}))
Mempool(params=params, tip_state=chain.state, book=chain.book).add_transaction(tx)
```

Output:

```text
miner sccp1qykc52mnslyx8hnzr0nmgqk8rftasawqwgzeflhfkvwfvl08t67dkyl0aql
genesis accounts: 0
reserve balance: 0
bootstrap_end_height: 79 coinbase_maturity: 100
tip=79 required_proofs=3
spendable=0 immature=395000000000 queue=79
next block built?: False
heartbeat tx refused: MempoolError: transaction rejected (balance):
  sccp1qykc… cannot cover the transfer of 1001 with a spendable balance of 0
```

`immature=395000000000` is 3,950 ZQWX in base units (79 blocks × 50 ZQWX), all of
it locked by `coinbase_maturity = 100`; `spendable=0`; the builder has no proof
(no roster exists) and no admissible transaction. This is GA-12-01.

### 12.2 Probe 2 — does the reserve actually sponsor a newcomer, and how fast does it fill?

```bash
cd /Users/nate/Code/somecryptochessproject
.venv/bin/python docs/audits/probes/coldstart_seeded.py
```

Same mainnet parameters, plus two genesis allocations purely as a *stand-in for a
funded keeper* (one account sends 10 dust transfers of `min_fee`):

```python
mine()                                       # height 1, proofless
for _ in range(10):
    dust = WalletService(params, chain.state).build_transfer(payer_key, miner, 1, fee=params.min_fee)
    mine([dust])
print(chain.state.account(onboarding_reserve_address(params)).balance)   # 1000
print(_onboarding_sponsored(chain.state, params, register_tx, chain.height))  # True
```

Output:

```text
bootstrap_end_height: 79
reserve balance: 1000 min_fee: 1000
newcomer spendable: 0
reserve sponsors the newcomer: True
```

Two results, both useful:

1. **The mechanism works.** With the reserve non-empty, a zero-balance newcomer's
   `register` is sponsored, so the bond-free onboarding path is real (goal 3 in
   miniature).
2. **The rate is 10%.** Ten fee-paying transactions of 1,000 units produced a
   reserve of exactly 1,000 units - one sponsored transaction, not one sponsored
   newcomer. Onboarding is three transactions, so ~30 fee-paying transactions (or
   ~27 net of the rebate on sponsored fees) are needed per newcomer, which is what
   GA-12-02 corrects in `REBOOTSTRAP.md:51`.

### 12.3 Probe 3 — does the bootstrap window let the first miner register?

The natural reading of the goal - "initial miners register, mine, pay fees, the
fees fill the reserve, and the reserve onboards the next miner" - needs the
bootstrap window to exempt the first miner's *onboarding transactions*. It
exempts only block *proofs*: blocks inside the window may carry transactions, but
`register`/`availability`/`reveal` stay ordinary fee-paying transactions
(`tx.py:239-249`), payable from a spendable balance or by the reserve
(`tx.py:271-296`), and the reserve is empty because it only ever receives 10% of
fees already paid.

```bash
cd /Users/nate/Code/somecryptochessproject
.venv/bin/python docs/audits/probes/coldstart_register.py
```

The probe offers the mempool a `min_fee` `register` from the only miner - first at
genesis, then again once the window has been fully mined:

```text
register at genesis: height=0 sponsored=False -> refused: MempoolError: transaction
  rejected (balance): sccp1qykc… cannot cover the fee of 1000 with a spendable balance of 0
   balance=0 immature=0 fee=1000
reserve at genesis: 0
register at end of window: height=79 sponsored=False -> refused: MempoolError: transaction
  rejected (balance): sccp1qykc… cannot cover the fee of 1000 with a spendable balance of 0
   balance=0 immature=395000000000 fee=1000
reserve at end of window: 0
first coinbase credited at height 1 -> spendable at height 101 (50.00000000 ZQWX)
bootstrap window ends at height 79
gap in blocks: 21
```

The pipeline is severed at its first arrow: the bootstrap miner cannot register,
because the window never leaves it with a single spendable unit, and it cannot be
sponsored, because the reserve has never received a fee. The window's only product
is 3,950 ZQWX of *immature* coinbase, and it closes 21 blocks before any of that
unlocks. This is probe 1 seen from the transaction side, and it is why the fix in
§2.6 moves the window rather than the reserve.

### 12.4 Other commands

Pre-fix baseline (`6524f24`):

```text
.venv/bin/python -m pytest tests/unit/test_chain_block.py tests/unit/test_chain_finality.py \
    tests/unit/test_engine_pinning.py tests/unit/test_export_block_games.py tests/unit/test_pq.py -q
90 passed

.venv/bin/python scripts/make_genesis.py --check      # exit 0
.venv/bin/sccp --version                              # sccp 0.72.0 (protocol v1)
.venv/bin/python -c "from sccp.config import MAINNET, TESTNET, DEVNET; ..."
{'mainnet': (79, 100, 20), 'testnet': (19, 40, 5), 'devnet': (3, 20, 1)}   # (bootstrap_end, maturity, epoch_length)
```

After the GA-12-01 fix:

```text
.venv/bin/python docs/audits/probes/coldstart_check.py
miner sccp1qykc52mnslyx8hnzr0nmgqk8rftasawqwgzeflhfkvwfvl08t67dkyl0aql
genesis accounts: 0
reserve balance: 0
bootstrap_end_height: 101 coinbase_maturity: 100
tip=101 required_proofs=3
spendable=5000000000 immature=500000000000 queue=100
next block built?: False
heartbeat tx admitted

.venv/bin/python -m pytest -q                         # exit 0, no failures (unit + property + integration + architecture)
.venv/bin/python -m pytest tests/unit/test_coldstart.py -q
9 passed

.venv/bin/python scripts/make_genesis.py --check      # exit 0, mainnet still allocates []
.venv/bin/sccp --version                              # sccp 0.73.0 (protocol v1)
.venv/bin/python -m ruff check src tests scripts deploy           # All checks passed!
.venv/bin/python -m ruff format --check src tests scripts deploy  # 264 files already formatted
.venv/bin/python -m mypy                              # Success: no issues found in 111 source files
.venv/bin/python -c "from sccp.chain.block import bootstrap_end_height as b; ..."
{'mainnet': (101, 100, 20), 'testnet': (19, 40, 5), 'devnet': (3, 20, 1)}  # (bootstrap_end, maturity, epoch_length)
```

Testnet and devnet are unchanged (19 and 3) because both fund a faucet at
genesis; only mainnet, the network that allocates nothing, moves. Probes 1-3 are
the record of a tree where mainnet printed 79.

### 12.5 Probe 4 — the fix, side by side with the bug

```bash
cd /Users/nate/Code/somecryptochessproject
.venv/bin/python docs/audits/probes/coldstart_after_fix.py
```

The only difference between the two runs is `bootstrap_covers_maturity`: the same
parameters, the same zero-allocation genesis, the same builder, the same
`WalletService.register`.

```text
--- window without the maturity floor (what 6524f24 did)
bootstrap_covers_maturity=False window=79 maturity=100 first spendable=101
tip=79 required_proofs=3 spendable=0 (0.00000000 ZQWX) immature=395000000000 (3950.00000000 ZQWX)
proofless block at 80 with an empty pool: refused
register at 80: refused by WalletServiceError: sccp1qykc52mnslyx8hnzr0nmgqk8rftasawqwgzeflhfkvwfvl08t67dkyl0aql cannot cover a 0.00001000 fee

--- window with the maturity floor (shipped mainnet)
bootstrap_covers_maturity=True window=101 maturity=100 first spendable=101
tip=101 required_proofs=3 spendable=5000000000 (50.00000000 ZQWX) immature=500000000000 (5000.00000000 ZQWX)
proofless block at 102 with an empty pool: refused
register mined at 102 (type=register) engine=stockfish proofs=0 coinbase=800
tip=105 after 3 heartbeat blocks; reserve=400 (0.00000400 ZQWX) newcomer=3
```

Read the two `proofless block … with an empty pool: refused` lines as the same
consensus rule working correctly in both: past the window a block needs
`wins_required` proofs or exactly one transaction. What changed is that the miner
now *has* a transaction it can afford. At height 101 the whole 50 ZQWX coin from
height 1 is spendable, the `register` rides in a one-transaction heartbeat at 102
that mints no subsidy (`coinbase=800` is the fee less the 10% reserve and 10% burn
slices), three more paid transfers carry the chain to 105, the reserve starts
filling (`400` = four `min_fee` transactions × 100 units), and the newcomer
account holds the `3` units it was sent.

This is a chain that started with nothing, funded its first miner by mining, and
is now a normal chain: it owes proofs, and it can pay a newcomer's first fees from
fees it has already collected.

---

## 13. Definition of done for this audit

The review is complete; these are the conditions under which its findings can be
closed. Each one is objectively checkable by a reviewer who did not write it.

- [x] **GA-12-01 (High)** fixed (§2.7) and covered by a from-genesis self-start
      test: `tests/unit/test_coldstart.py` mines a premine-free chain to the end of
      its window with the real `BlockBuilder` and validator, asserts the height-1
      coinbase is spendable there, mines the first `register` past the window, and
      keeps the chain moving with heartbeats. It runs on mainnet's parameters and on
      testnet's shape, and it fails if a network whose genesis allocates nothing sets
      the maturity floor aside. §12.5 is the same comparison as a transcript.
- [x] The GA-12-01 fix lands as a `rules_hash`/genesis change before mainnet
      genesis freezes: `bootstrap_covers_maturity` is a `NetworkParams` field, so it
      is inside `rules_hash`; all three genesis documents are regenerated and
      re-pinned, and `scripts/make_genesis.py --check` exits 0.
- [x] **GA-12-02**: `REBOOTSTRAP.md` states the fill rate (10% of fees, so
      ~27-30 settled fee-paying transactions per sponsored newcomer) instead of
      "once any settled block carries a fee". Fixed 2026-12-09, and worked
      through in `docs/design/ONBOARDING.md` §5.1.
- [x] **GA-12-03**: the onboarding reserve and fee burn have a live design page
      (`docs/design/ONBOARDING.md`), `BOOTSTRAP.md` is retitled as pre-11/30
      history, its `genesis/mainnet-premine.json` link is gone and its
      `8e32ae…` pin is marked retired. Fixed 2026-12-09.
- [x] **GA-12-04**: `README.md:137` and `README.md` §3.3 describe identity cost as
      reserve-subsidised and fee-volume-bounded, not as a fee the newcomer pays,
      and `README.md` §8 points at §3.3. Fixed 2026-12-09.
- [x] **GA-12-05**: `NO_BOND.md` §4/§8/§10 and `THREAT_MODEL.md:16` state the
      shipped weight (`max(finality_min_weight, wins)`, floor 0) and no longer
      name `wins_window`. Fixed 2026-12-09.
- [x] **GA-12-06**: the draw-rate sentence in `README.md` §3.5 matches what
      `src/sccp/chain/difficulty.py` actually does. Fixed 2026-12-09.
- [x] **GA-12-07**: the goals and the matrix disclose the proofless
      first-5,050-ZQWX window on mainnet (101 blocks, up from 79, because the
      window now reaches `coinbase_maturity`). Fixed 2026-12-09.
- [x] The probes are committed under `docs/audits/probes/` -
      `coldstart_check.py`, `coldstart_seeded.py` and `coldstart_register.py` for the
      pre-fix record, `coldstart_after_fix.py` for the fix - so the finding and its
      closure stay reproducible.
- [ ] This document is linked wherever the audits are listed (there is no
      `docs/audits/README.md` index today, so `README.md` §12 or a new index).
- [x] `scripts/make_genesis.py --check` exits 0 after the fix,
      `genesis/mainnet.json` still allocates `[]`, and the whole default suite (unit,
      property, integration, architecture) passes; `ruff check`,
      `ruff format --check` and `mypy` are clean.

Still open and **not** closed by this audit: A-17 (no external audit, no mainnet)
and A-19 (no modelled long-term security budget), both correctly labelled
*Partial* in the matrix.

---

*End of audit.*

