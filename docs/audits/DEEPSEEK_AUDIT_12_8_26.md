# Security audit — 2026-12-08 (re-audit: the bond-free rewrite — witness fold, finality weight, onboarding reserve)

| | |
| --- | --- |
| **Reviewer** | Cline (AI-assisted review), steered and spot-checked by the project owner |
| **Date** | 2026-12-08 |
| **Target** | commit `7a9b67a` (branch `audit-12-7-26`); diff base `f184d4b`, the target of the 2026-12-06 audit |
| **Scope** | The bond-free rewrite and the rules it added: the transaction/state layer (`src/sccp/chain/{tx,state,block,finality,timeout,mempool,difficulty,chain}.py`), the clock-witness fold (`State.active_witnesses`, `src/sccp/protocol/clocks.py`), finality weighting (`chain/finality.py`), the onboarding reserve and the fee split (`chain/tx.py`, `chain/block.py`, `config.py`), and the consumers of those rules (`miner/block_builder.py`, `node/{app,abuse,finality,service}.py`, `node/api/{ledger,node,defi}.py`, `wallet/service.py`, `light/headers.py`) — measured against the design pages that specify them (`docs/design/{NO_BOND,BOOTSTRAP}.md`) |
| **Out of scope** | `src/web/**`, `deploy/**`, `contracts/EthHtlc.sol`, chess-engine move quality, and the *level* of the subsidy/reward/slice parameters (their accounting and consensus effects are checked, their economics are not) |
| **Method** | `git diff f184d4b..HEAD -- src` (47 files, +988/−1105) to enumerate what the rewrite changed; line-by-line review of every `validate_*`/`apply_*` pair the diff touched; the witness fold and the finality weight function traced to every consumer (`chain/timeout.py`, `protocol/verification.py`, `node/finality.py`); the fee split in `apply_block_body` traced against the coinbase rule; four executable reproductions in `tests/unit/test_poc_audit_12_8.py`; remediation re-test of the 2026-12-03 and 2026-12-06 findings; `ruff check`, `ruff format --check`, `mypy src`, full `pytest` |
| **Baseline** | `ruff check src tests` → `All checks passed!`; `ruff format --check src tests` → `238 files already formatted`; `mypy src` → `Success: no issues found in 109 source files`; `pytest -q` → **1888 tests, 0 failures, 0 errors** (`--junitxml` tally, 57.4 s of test time; `pyproject.toml:103` deselects the `engine`/`adversarial`/`slow`/`network`/`container` markers by default) |
| **Status** | All four findings below were fixed in the follow-up commit §6 asked for, before genesis. §1–§7 are the audit as written (against `7a9b67a`); **§8 records what landed**, including one place where this analysis was wrong. |

This is the fourth pass in the series (2026-11-28, 11-29, 12-03, 12-06). The chain
under review is the **bond-free** one: `b2a26d9` removed every bond and every
leased seat, replaced the finality weight with settled wins, paid the settling
witnesses out of the block subsidy, and **folded clock-witness duty into the miner
set**; `a7a9a79` and `146c063` then added self-service onboarding (a protocol-owned
reserve that pays a newcomer's first fee) and the fee-burn split. Those are three
new consensus mechanisms, and this pass reviews them against the security
properties their design pages claim.

Two of the three claimed properties do not hold on the shipped code, and the third
mechanism has a hole its design did not consider:

* `docs/design/NO_BOND.md` §4 says weight is `wins(address)` and that "a fleet of
  free identities buys no vote until they can play winning chess" — the code gives
  every eligible seat `max(finality_min_weight, wins)` with a floor of `1`, which
  is the free-identity 2/3 quorum the same paragraph says it replaces (**H-05**);
* `docs/design/BOOTSTRAP.md` says "the reserve cannot be drained by someone who
  could simply pay" — a zero-balance newcomer may name *any* fee, and the reserve
  pays it into the miner's coinbase (**H-04**);
* the fold makes the witnesses of a match include **the two seats playing it**, so
  a claimant can sign the flag receipt that reports its opponent's clock at zero
  (**H-03**). The bond-era rule did not have this hole, because a witness was a
  separate, capital-locked role.

All three are consensus rules, not node policy: a fix changes the set of blocks every
node accepts, which is why they matter most *now* — mainnet has not launched, and
`docs/design/UPGRADE.md` is where such a change is recorded. After genesis the same
edits are a hard fork, and only H-05's fix also moves the `rules_hash` digest itself
(`rules_hash` hashes `NetworkParams`, `config.py:953-961`; the other two change the
acceptance predicate without changing a parameter, which is *worse*, not better — see
§6). **All three, and the L-07 cleanup, have since been fixed in the single
pre-genesis commit §6 specifies; §8 is the record.**

The ledger arithmetic itself is unchanged and still sound: the C-01 class (a fee
debited without proof) is closed, the DEX clearing auction and the proof verifier
re-verify what they are given, and the 12-06 tail findings remain fixed. Section 4
records what was re-read and found sound.

---

## 1. Summary

| ID | Severity | Area | Finding |
| --- | --- | --- | --- |
| H-03 | **High** | Clock witnesses / timeout settlement | A flag receipt is verified against `State.active_witnesses(epoch)`, which is *every registered witness unioned with the epoch roster* (`state.py:1187-1209`), and neither set excludes the claim's own two seats (`timeout.py:173-202`). At proof time the same bundle is checked against an even wider set — `state.public_keys()`, i.e. every registered account and every witness row (`block.py:718`, `state.py:1146-1160`, `protocol/verification.py:416-428`). `register_witness` is a standing, fee-only, unbonded registration (`tx.py:850-867`, `_apply_register_witness` `:1260-1267`), so a seat can join the witness set for `min_fee` (1 000 units on every network) and then sign the receipt that accuses its opponent; with the fold it does not even need to register, because both players are on the roster of their own epoch. `timeout.validate_claim` catches only a seat flagging *itself* (`:155-158`) — not a seat signing as a *witness*. If the accused does not answer with a later signed move inside `timeout_dispute_window` (4 blocks ≈ 2 min on testnet, 6 blocks ≈ 1 h on mainnet), the forged claim finalises into a `time_forfeit` win. Reproduced: `tests/unit/test_poc_audit_12_8.py::test_the_claimant_can_witness_its_own_timeout_claim` drives the forged claim through `validate_transaction` **and** `timeout.validate_claim`; `::test_a_roster_player_is_already_a_witness_for_its_own_match` shows the registration is optional. |
| H-04 | **High** | Onboarding reserve / fee accounting | `_onboarding_sponsored` (`tx.py:271-288`) lets the reserve pay a `register`/`availability`/`reveal` fee whenever the sender's balance is below *that transaction's* fee — and nothing bounds the fee (`Transaction.fee: int = Field(ge=0)`, `protocol/models.py:130`; no `max_fee` exists anywhere in `src/`). A zero-balance newcomer names `fee = reserve.balance`; `validate_transaction` skips the balance rule (`tx.py:1697-1702`), `apply_transaction` debits the reserve (`:1745-1756`), and `apply_block_body` pays the fee to the miner in the coinbase less the 10% `onboarding_rebate_bps` slice routed back to the reserve (`block.py:1214-1246`). One block moves **90% of the reserve** to a miner at zero cost to the attacker — the reserve even pays the attacker's own fee — and it is repeatable with fresh keys until the reserve is dust. Reproduced: `::test_a_zero_balance_newcomer_drains_the_onboarding_reserve` (reserve 500 → 50 coins in one block; the miner's coinbase grows to 500 coins — 450 of the fee plus the 50-coin block subsidy, because devnet burns nothing — and 50 coins come back to the reserve as the rebate). |
| H-05 | **High** | Finality | `eligible_weights` returns `max(finality_min_weight, wins)` per eligible seat (`finality.py:124-147`) with `finality_min_weight` defaulting to `1` and constrained `ge=1` (`config.py:558`; overridden by neither `MAINNET` nor `TESTNET`), and the 2/3 threshold is counted over the sum of those weights (`:149-153`). This is exactly the "zero-bond seat-count fallback" the docstring at `finality.py:133-135` claims it is not: 3 honest miners with 10 wins hold weight 30, 60 zero-win seats hold weight 60, so the attacker alone clears 2/3 (60/90) while the honest seats alone cannot (30/90). A free seat costs one `availability` + `reveal` per epoch (`tx.py:883-909`, `:1288-1300`), ~2 000 units — and under H-04 even that can be paid by the reserve. Reproduced: `::test_free_seats_outweigh_paid_honest_wins`. |
| L-07 | Low | State growth | The rewrite added permanent per-epoch and per-claim records to the state trie and removed the fee that priced them. `State.epochs`, `.availability`, `.reveals`, `.witnesses` and `.timeout_claims` are all serialised into `state_root` (`state.py:1624-1646`) and nothing ever deletes an entry: a search for `prune`/`sweep`/`del`/`pop` over `state.py` finds only the swap-commit expiry (`:1402`), `reclaim_closed_htlcs` (`:1406-1430`) and per-asset balance cleanup (`:1526`). The 12-06 pass fixed this class for HTLC records and gave it a retention constant (`HTLC_CLOSE_RETENTION_BLOCKS`); epochs, availability, reveals and timeout claims got no equivalent. With H-04 the cost of adding leaves is zero rather than `min_fee`. |

Severity uses the scale the previous audits use (Critical > High > Low > Info).
No Critical finding is outstanding on this tree. The three High findings are
consensus rules introduced by the bond-free rewrite; none of them lets an attacker
create money or a negative balance — the ledger arithmetic (C-01) is still closed —
but each converts a *free identity* into a consensus right it should not have.

---

## 2. Remediation status of the previous audits' findings

Each prior ID was re-tested against `7a9b67a` by reading the cited code, not by
trusting the changelog. Findings whose subject the bond removal deleted (lease
renewal, bond top-ups, `withdraw_bond`, the stall slash) are marked as such rather
than "fixed".

| Prior ID | Status at `7a9b67a` | Evidence |
| --- | --- | --- |
| C-01 (12-03, Critical) fee debited without proof | **Fixed** | `tx.py:1665-1702` proves `tx.fee >= params.min_fee` and requires the balance for it in one place, and `apply_transaction:1739-1763` refuses to write a negative balance even if a caller skipped validation. Every type-specific validator that spends also proves funds (`_require_balance`/`_require_trade_funds`, `:455-461`, `:578`, `:589`, `:847`, `:957-958`, `:984-985`, `:1035`, `:1106`, `:1151`). The one *new* exception is onboarding sponsorship — see **H-04**. |
| H-02 (12-03, High) a free take freezes an order forever | **Fixed** | Unchanged since 12-06: the ETH timelock lapses and `retire_swaps` drops a consumed take (`bridge/orders.py`). |
| L-03 (12-03, Low) `add_liquidity` has no `min_shares` | **Fixed** | `min_shares` is still read and enforced against `dex.added_shares` (`tx.py:974-985`). |
| L-04 (12-03/12-06, Low) immortal HTLC records + unbounded timelock | **Fixed — for HTLCs only; the class recurs** | `MAX_HTLC_ESCROW_SECONDS` bounds the horizon (`tx.py:94`, `:1140-1148`) and `reclaim_closed_htlcs` deletes a buried closed record from `apply_block_body` (`block.py:1069`). Epochs, availability, reveals and timeout claims have no equivalent — **L-07**. |
| L-05 (12-03, Low) order routes race the book | **Fixed** | `OrderBook._lock` still guards every mutating route. |
| L-06 (12-06, Low) `RequestGuard` is not thread-safe | **Fixed** | `RequestGuard._lock` (`abuse.py:124`) still serialises `take`/`_prune` (`:127-152`). |
| I-06 (12-03, Info) route docstrings overpromise | **Fixed** | `node/api/defi.py` still states which balance checks a route cannot make. |
| I-07 (12-03, Info) HTLC self-lock | **Fixed** | `tx.py:1147-1149` rejects `beneficiary == sender`. |
| 2026-11-29 H-01 (anyone can burn a proof/tx id) | **Fixed** | `object_id_of` binds the signature into the id; `GossipCache.forget` still drops ids on refusal. |
| 2026-12-03 H-01 (mainnet never retargets) | **Fixed** | `recent_timestamp_window` is still the single truncating source for `block.py`, `miner/block_builder.py` and `light/headers.py`. |
| bond-era findings (lease renewal, stall slash, `withdraw_bond`, bond top-ups) | **Obsolete** | The machinery is gone (`44bc252`): `TxType` has no `UNREGISTER`/`WITHDRAW_BOND` and `tx.py` has no applier for either. Retirement is implicit — a miner that stops committing availability drops out of the next roster (`NO_BOND.md` §3) — and balances still leave through `TRANSFER`. |

No prior finding regressed.

---

## 3. Findings

### 3.1 H-03 (High) — the witnesses of a match are its own players, so a claimant can flag its own opponent

**What the code does.** A `timeout_claim` carries a `ClockEvidence` bundle: the
final `FlagReceipt` — the artefact that reports both clocks at the moment of the
flag — a window of previous receipts, and a hybrid `StreamCheckpoint` over them.
`timeout.validate_claim` verifies the receipt and the checkpoint against
`_active_witnesses(state, certificate.epoch)` (`timeout.py:173-202`), which is
just `State.active_witnesses`:

```python
keys = {address: witness.public_key for address, witness in self.witnesses.items() if witness.public_key}
record = self.epochs.get(epoch)
if record is not None:
    for address, member in record.roster.items():
        if member.public_key:
            keys.setdefault(address, member.public_key)
return keys
```

(`state.py:1199-1209`.) The set is *every standing witness registration* unioned
with *the whole epoch roster*, and nothing subtracts the two seats of the match
being claimed. The quorum is then counted over distinct signers
(`verify_receipt_signatures`, `clocks.py:795-822`; `verify_checkpoint_signatures`,
`:595-624`), so if the claimant is in the map and `clock_witness_quorum` is `1`
(testnet/devnet, `config.py:823`) one signature is enough. On mainnet, where the
quorum is `3` (`config.py:874`), three free registrations are enough, because a
`register_witness` seat is unbonded and standing:

> A witness seat has no bond and no expiry: it counts toward `clock_witness_quorum`
> for as long as the record exists … Nothing locks or releases capital, so the only
> checks are the ban and the fee. — `tx.py:853-859`

**Two ways in.** Both are reproduced in `tests/unit/test_poc_audit_12_8.py`:

1. `::test_the_claimant_can_witness_its_own_timeout_claim` — the seat submits
   `REGISTER_WITNESS` for itself (one `min_fee`), and is then part of
   `active_witnesses` for **every** epoch. It signs the `FlagReceipt` reporting
   its opponent at `black_ms = 0`, builds the checkpoint with itself as the only
   signer, and the resulting `TIMEOUT_CLAIM` clears `validate_transaction` and
   `timeout.validate_claim`; the record is stored with `accused == opponent`.
2. `::test_a_roster_player_is_already_a_witness_for_its_own_match` — no
   registration at all. `active_witnesses(epoch)` already contains both players
   because both are on their epoch's roster, so the fold alone is the whole
   vulnerability.

**Why the existing guards do not catch it.** The one identity check is on the
*seat being flagged*, not on the *signer*:

```python
if flagged == claim.last_move.seat:
    _fail("a seat cannot flag itself")
if claim.last_move.seat != tx.sender:
    _fail(f"the claim's last move must be signed by the claimant {tx.sender}")
```

(`timeout.py:155-158`.) A claimant that flags its opponent passes both. The
signature checks that follow only ask "is this key in the witness map", never "is
this key independent of the claimant". The same map is not even used at proof
time: `apply_block_body` builds the `ProofContext` with
`public_keys=work.public_keys()` (`block.py:718`), i.e. **every registered account
key plus every witness row** (`state.py:1146-1160`), so `verify_clock_evidence`
re-checks the receipt against a set that is a strict superset of the witness map
(`protocol/verification.py:416-428`). The claim-time check in
`timeout.validate_claim` is therefore the only place independence is even
*attempted*.

**Why this is a regression, not a legacy flaw.** On the bonded chain a clock
witness was a distinct, capital-locked role that a player had to actively hold, and
the flag was an independent measurement by a third party. The fold
(`b2a26d9`, "fold witnesses") makes every miner — hence every *player* — a witness
for its own epoch, which is what turns the receipt from evidence into a
self-certification. `NO_BOND.md` §3 argues the fold is safe because "the relay
already counts *responsive* witnesses before pairing"; responsiveness is not
independence, and it is not checked on chain.

**Exploit sequence.**

1. The attacker is paired normally (the pairing is honest; the certificate carries
   both seats' signatures, so the target must be a real opponent).
2. The attacker signs a `FlagReceipt` for the next ply with the opponent's clock at
   `0` and its own positive, and signs the hybrid checkpoint over the bundle —
   either as a registered witness (one `min_fee`) or simply as a roster member.
3. It opens `timeout_claim` with its own last signed move and that bundle. Every
   consensus check passes, including "the flagged seat still has `0` ms".
4. The claim holds for `timeout_dispute_window` (6 blocks ≈ 1 h on mainnet, 4 ≈
   2 min on testnet). If the opponent is offline, or simply does not notice — no
   notification is required and the claim is only visible to whoever reads blocks —
   the attacker attaches the matching `time_forfeit` `WinProof` with an authored
   PGN and takes the game.
5. The attacker also collects the `witness_time_forfeit_share_bps` slice
   (10% of the block subsidy, `config.py:566` default, `:822`/`:873` per network)
   that the settling witnesses are paid, because it is one of the settling
   witnesses.

The only defence is `timeout_dispute`, and it is weak: it requires a later signed
move by the accused (`timeout.py:252-269`) whose *legality is never checked* and
which need not be part of the certified game. So any seat that is online at the
time can always cancel the claim — the damage lands on exactly the population the
mechanism exists to settle (the absent seat), except that here the flag never
happened.

**Recommended fix (applied in §8).** Independence has to be enforced where the
receipt is verified, per match:

* add a state helper `witnesses_for(epoch, exclude=(white, black))` returning
  `active_witnesses(epoch)` minus the claim's two seats, and use it in
  `timeout.validate_claim` (both the receipt and the checkpoint call, `:173-202`)
  and in `protocol/verification.py` (`:416-446`, taking the seats from `cert`);
* apply the same filter in the matchmaker's coverage count
  (`miner/matchmaker.py:962-981`) so a relay cannot pair a match that has fewer
  than `clock_witness_quorum` *third-party* witnesses;
* keep the "a seat cannot flag itself" check — it is still needed for the
  degenerate case where both seats sign a receipt against one of them.

Because the quorum is counted after the filter, a mainnet match needs three
non-playing witnesses: the bond-free analogue of the old separate role, and it
costs nothing but a wider witness set. This is a consensus change — the
`rules_hash` digest does not move (it hashes `NetworkParams`, `config.py:953-961`,
and no parameter is added), but the set of accepted blocks does, so it must land
with the H-05 bump rather than on its own.

---

### 3.2 H-04 (High) — the onboarding reserve pays any fee a zero-balance newcomer names

**What the code does.** `docs/design/BOOTSTRAP.md` promises:

> The reserve pays the fee of a zero-balance account's first `register` /
> `availability` / `reveal`. Because the fee is only recycled, never minted, total
> issuance is unchanged; and because a funded account always pays its own fee, the
> reserve cannot be drained by someone who could simply pay.

The implementation of that promise is `_onboarding_sponsored` (`tx.py:271-288`):

```python
if tx.type not in ONBOARDING_TX_TYPES:
    return False
if tx.fee <= 0 or not params.onboarding_rebate_active(height):
    return False
if state.account(tx.sender).balance >= tx.fee:
    return False
return state.account(onboarding_reserve_address(params)).balance >= tx.fee
```

The third test is the whole drain: the reserve is only asked to pay when the sender
cannot pay **that transaction's fee**, and the fee is the attacker's choice.
`Transaction.fee` is `int = Field(ge=0)` (`protocol/models.py:130`) and the only other
rule is a floor (`tx.fee < params.min_fee` fails, `tx.py:1665-1666`); there is no
upper bound anywhere in `src/`. So a brand-new account with balance `0` names
`fee = reserve.balance`, and:

* `validate_transaction` skips the balance rule for it (`tx.py:1697-1702`);
* `apply_transaction` moves the debit to the reserve (`:1745-1756`);
* `apply_block_body` credits the block's fee total to the coinbase, less the
  `onboarding_rebate_bps` and `fee_burn_bps` slices (`block.py:1214-1246`), so the
  fee the attacker named lands in the miner's coinbase.

**The arithmetic.** With the shipped `onboarding_rebate_bps = 1_000` (10%,
`config.py:818`/`:869`) one block moves 90% of the reserve:

```
reserve before      :  50,000,000,000   (500 coins, seeded in the genesis state; on a
                                        live chain the reserve accrues from the 10% rebate)
reserve after       :   5,000,000,000   (50 coins -- the rebate slice came back)
miner coinbase      :  50,000,000,000   (500 coins: 450 of the fee + the 50-coin block
                                        subsidy, credited to the immature queue)
newcomer balance    :               0
newcomer nonce      :               1
```

Devnet burns nothing (`fee_burn_bps = 0`, `config.py:903`), so the miner keeps the
whole fee on top of the subsidy; on testnet and mainnet `fee_burn_bps = 1_000`
(`config.py:819`/`:870`) destroys a further 50 coins of the fee instead, and the
miner's coinbase is 450 coins. Either way the reserve loses 90% of whatever the
attacker names.

(`::test_a_zero_balance_newcomer_drains_the_onboarding_reserve`.) The attacker pays
nothing: the reserve pays its fee, the miner is paid by the block, and the only
thing the attacker spends is a key and one block slot. Repeating with a fresh key
takes 90% of what is left each time, so the reserve is dust after a handful of
blocks. If the attacker *is* the miner — the normal case on a chain where anyone can
mine — the whole loop is free and needs no coordination.

**Second-order effects.** Every sponsored `REGISTER` also creates a permanent
account leaf (L-07), so the same bug removes the only price on unbounded account
creation. As a chain-level accounting matter the coinbase amount is
`subsidy − witness_slice + fees − reserve_share − burn_share` (`block.py:1214-1226`)
and is computed correctly, so no monetary invariant is broken — the theft is
*policy*, not arithmetic, which is why the C-01 checks do not catch it.

**Recommended fix (applied in §8).** A sponsorship is a payment of the *floor*, not of
whatever the newcomer asks for. In `_onboarding_sponsored` add

```python
if tx.fee > params.min_fee:
    return False
```

and mirror it in the applier's branch so the two can never disagree (the C-01
lesson). A sponsor-funded transaction then costs exactly `min_fee` out of the
reserve, which is the price the design intends for onboarding, and the reserve's
exposure becomes `reserve // min_fee` *distinct* free identities — bounded by the
reserve's own funding rate instead of by the attacker's nerve.

---

### 3.3 H-05 (High) — the finality floor gives every free seat a vote, which is the quorum the design says it removed

**What the code does.** `eligible_weights` gives each matchable roster seat
`max(finality_min_weight, wins)`, and `threshold_reached` compares the attested
weight against the sum of those weights (`finality.py:124-153`). The floor is `1`
by default and **cannot be set to `0`**: `finality_min_weight: int = Field(default=1,
ge=1)` (`config.py:558`), and neither `MAINNET` nor `TESTNET` overrides it.

**What the design claims.** `docs/design/NO_BOND.md` §4:

> **Weight function (open decision 2): `max(1, wins)`.** `eligible_weights` reads
> `miner_stats.wins` (`finality_min_weight`, default 1), removing the
> `min_bond == 0 -> 1` seat-count fallback.

and, in the same section, the property the bond was supposed to buy:

> A free-identity network with seat-count finality lets an attacker buy a 2/3
> quorum for the price of a few CPU-hours, which is the one real security property
> the miner bond provided. A fleet of free identities buys no vote until they can
> play winning chess.

The second sentence is a consequence of the *pure* `wins` weight, not of
`max(1, wins)`. With a floor of `1` every free identity buys one vote, and the
"fleet buys no vote" property fails by exactly the arithmetic the sentence
describes. The docstring at `finality.py:133-135` asserts the floor "is **not** the
old zero-bond seat-count fallback, which let a fleet of free identities buy a 2/3
quorum"; at `finality_min_weight = 1` and zero wins it *is* that fallback, with the
seat cost moved from an unusable bond to an `availability` + `reveal` pair.

**The arithmetic.** `::test_free_seats_outweigh_paid_honest_wins` builds the
shipped configuration and one epoch roster of 63 seats:

| Group | Seats | Wins each | Weight |
| --- | --- | --- | --- |
| honest miners | 3 | 10 | 30 |
| attacker | 60 | 0 | 60 |
| total | 63 | — | 90 |

`threshold_reached(60, 90)` → true: the attacker alone reaches 2/3 and can finalise
a checkpoint nobody else signed. `threshold_reached(30, 90)` → false: the honest
seats alone cannot, so the attacker can also *prevent* finality indefinitely by
withholding attestations. The test asserts both directions, plus that the smallest
weight equals `finality_min_weight` (the floor, not `0`).

**Cost.** A seat has to be on the roster and `matchable`: `AVAILABILITY` for the
epoch (`tx.py:883-909`) and one valid `REVEAL` (`:1288-1300`), each `min_fee` — 2 000
units per seat against a 50-coin block subsidy (5 000 000 000 units,
`config.py:814`/`:863`). 60 seats cost 120 000 units, 0.0024% of one block's subsidy;
at `UNITS_PER_COIN = 100_000_000` (`config.py:28`) that is 0.0012 coins for a 2/3
quorum. Under H-04 even that is optional, because the reserve pays the fee of a
zero-balance account. `wins` is not *unreachable* for free either — two attacker
seats playing each other settle real wins at compute cost — but the floor makes
the attack **compute-free**, which is the qualitative change: weight stops being
a proxy for work at all.

**Scope of the impact.** Finality is the checkpoint attestation set a light client
and a node use to decide that a buried header is settled (`light/headers.py`,
`node/finality.py`). A 2/3 attacker can finalise a *conflicting* checkpoint at a
height it also mined, so the guarantee a light client needs — that two conflicting
checkpoints cannot both reach 2/3 — reduces to "the attacker cannot afford 60
seats", which is the Sybil assumption `NO_BOND.md` §4 explicitly refuses to make.
The attacker does not need to hold the roster: `availability_lead` is 2 epochs
(`config.py:474`), i.e. ~6.7 h ahead of the epoch it wants to dominate, and it can
drop the seats afterwards; the weights are read from the *checkpoint's* roster
(`_checkpoint_roster`, `finality.py:115-121`), not from a live set.

**Recommended fix (applied in §8).** Make the floor expressible as zero and use it:

* relax the field to `Field(default=1, ge=0)` so the parameter can be set
  (`config.py:558`), and set `finality_min_weight = 0` for `MAINNET`/`TESTNET`;
* keep the loop but skip (or keep) zero-weight seats consistently — with a floor of
  `0`, a zero-win seat contributes nothing to either side of the fraction, and
  `threshold_reached`'s `total_weight <= 0` guard already handles the empty case, so
  a checkpoint on a roster of only-zero-win seats simply cannot finalise;
* if the tiny-roster bootstrap case matters (one miner, no wins yet), gate it
  explicitly and temporarily — e.g. "the floor is `1` only while the roster has
  fewer than a new `finality_min_roster` matchable seats" — rather than
  unconditionally.

Setting the floor to `0` also restores the property that finality weight is a
function of settled wins alone, which is what the remediation table for the bonded
chain claimed. This is a `rules_hash` change (`NO_BOND.md:232-233` states the
weight knobs are part of the digest; `RULES_HASH_EXCLUDED` at `config.py:932-956`
does not list `finality_min_weight`).

---

### 3.4 L-07 (Low) — epochs, availability, reveals and timeout claims are write-only state

**What the code does.** The rewrite added consensus records that are created per
epoch or per claim and never removed. `State.epochs`, `State.availability`,
`State.reveals`, `State.witnesses` and `State.timeout_claims` are all serialised
into the state trie (`state.py:1624-1646`), so every leaf is permanent and every
full node must carry it forever. Nothing prunes them: searching `state.py` for
`del`/`pop`/`prune`/`sweep` finds only the swap-commit expiry (`:1402`), the
closed-HTLC reclaim added by the 12-06 pass (`:1406-1430`) and per-asset balance
cleanup (`:1526`).

**Why it matters, and why only Low.** The growth is linear in blocks (`epochs` gets
one record per `epoch_length` blocks regardless of content) plus linear in
transactions (`availability`, `reveals`, `timeout_claims`), and it is paid for by
the transaction fee — so the chain cannot be *inflated faster* than someone pays for
it, which is the difference between this and a denial of service. The two things
that make it worth recording are:

* the fee that prices it was just removed for newcomers (H-04), so the marginal
  cost of a leaf is now `0` for an attacker with fresh keys;
* the 12-06 pass fixed exactly this class for HTLC records and established the
  retention pattern (`HTLC_CLOSE_RETENTION_BLOCKS` + a sweep in `apply_block_body`,
  `block.py:1069`), so the absence here is an inconsistency rather than a
  deliberate choice.

**Recommended shape (applied in §8, except the epoch records).** A retention constant per record class, pruned
in `apply_block_body` the way `reclaim_closed_htlcs` already is: `timeout_claims`
and `reveals` are only readable until `timeout_window`/`dispute_window` past their
epoch; `availability` is only read for the epoch it targets; `epochs` is read by
`availability` validation for `availability_lead + availability_grace` epochs ahead
and by finality for the checkpoint's own epoch, so a bound of
`2 * (availability_lead + availability_grace) + 1` epochs is safe. `witnesses` are
standing registrations and cannot be pruned without changing what registration
means — better to leave them and note the cost. Pruning changes `state_root` at a
given height but not `rules_hash` (it is a deterministic rule every node applies to
the same inputs, and `state_root` is a per-block digest, not a rules digest), so it
does not force a new genesis the way §3.1–§3.3 do; it is still a consensus-timing
change, so it belongs in the same pre-mainnet window.

---

## 4. Areas re-read and found sound

These are not findings — they are the places a reviewer is most likely to find a
defect, called out as verified so the next pass knows they were checked. Every
item below was re-read at `7a9b67a`, not carried over from the 12-06 pass.

- **Fee coverage (the C-01 class).** The rule lives in exactly one place:
  `validate_transaction` proves `tx.fee >= params.min_fee` (`tx.py:1665-1666`) and
  then requires the balance for it (`:1690-1702`), and the applier repeats the
  check before writing anything (`:1739-1763`) precisely so a caller that skipped
  validation cannot record a debt. HTLC closes are the one exemption and they carry
  their own proof (`_require_htlc_close_fee`); the onboarding reserve is the other,
  and that exemption is H-04. `_require_balance` (`:441`) and
  `_require_trade_funds` (`:450`) are the only debit primitives, so the surface is
  small enough to enumerate, and every `validate_*` that spends calls one of them.

- **DEX clearing auction (`chain/dex.py:310-345`).** `clear_pool` fixes one price
  per pool per block from the pre-auction reserves and the block's whole swap set.
  The two overdraw limits (`limit_a = reserve_b + total_in_b`, `limit_b =
  reserve_a + total_in_a`, `:329-330`) and the single common scale (`:331-335`)
  guarantee by construction that both reserves are non-negative after a block.
  `output_for` (`:286-307`) pays each order a floored pro-rata share and cancels
  below `min_amount_out`, so one order cannot take another's fill, and
  `swap_output` (`:159-173`) rounds in the pool's favour throughout. The
  single-transaction validator deliberately does not check price
  (`tx.py:1030-1035`) — there is no block price to compare against — and instead
  proves the input plus fee is covered, which is what `_require_trade_funds`
  does; the deadline is bounded by `MAX_SWAP_DEADLINE_BLOCKS = 1_000`
  (`tx.py:84`, `:1019-1029`).

- **Commit–reveal orders (`tx.py:1007-1070`, `:1076-1106`).** A salted swap must
  name a commitment the chain already holds, the commitment must have been mined in
  an earlier block, and the reveal must arrive before the record expires; the
  commitment covers sender, pool, side, size, floor and deadline, so the terms
  cannot change between the halves. A second commit of the same digest fails, so a
  commitment buys exactly one reveal.

- **Proof verification (`protocol/verification.py`).** The check order is
  cheapest-first and every value is recomputed rather than trusted: `proof_id`,
  `game_hash`, `move_commitment` and `low_ply` come from the replay, the roster and
  pairing are recomputed from the beacon (`:299-325`), and the missing-signature
  exception is gated on evidence that the same function verifies later
  (`:328-348`). `low_ply` is checked against the variant's `min_plies`
  (`block.py:820-825`) after replay.

- **Proof admission and accounting (`chain/block.py:830-900`).** A `time_forfeit`
  proof that names a claim is bound to it: same certificate, claimant == winner, and
  the claim must not be disputed (`:830-839`). A proof with **no** claim id cannot
  use the single-signature exception (`verification.py:333` requires
  `timeout_claim_id is not None`), so it needs both seats' result signatures —
  which closes the obvious "settle a forfeit without opening a claim" variant of
  H-03. `_apply_proof` only registers the record and credits `wins` to the winner
  (`:854-882`); nothing in the proof path mints.

- **Coinbase and issuance (`chain/block.py:1207-1246`).** The block's payment is one
  equation, `subsidy − witness_slice + fees − reserve_share − burn_share`
  (`:1226`), and the coinbase must equal it exactly or the block fails
  (`:1229-1235`). Each slice moves money that already exists: the witness slice is
  subtracted from the subsidy and paid to the settling witnesses
  (`witness_forfeit_payouts`, `:396-436`, which divides `subsidy * bps / 10_000` and
  can only pay out *less* than the slice, never more), the reserve slice is funded
  from the block's own fee total, and the burn slice is credited to nobody and
  counted in `burned`. So the bond-free rewrite adds two ways to *route* value and
  zero ways to create it. `minted_subsidy` still halves and still respects
  `max_supply`, and the coinbase is credited as immature.

- **Time and difficulty (`chain/difficulty.py:115-129`).** `recent_timestamp_window`
  is the single truncating source: `connect_block` truncates `State.timestamps` with
  it (`block.py:1199-1201`) and every reader — block validation, the miner's block
  builder, the light client — calls the same function, so a retarget can never see a
  different window than the median-time-past check. This is the 12-03 H-01 fix and
  it has not drifted.

- **Node request surface (`node/app.py`, `node/abuse.py`).** The body limit runs
  before parsing and never buffers a chunked body, `client_identity` still reads the
  rightmost `X-Forwarded-For` only behind a trusted proxy, and `RequestGuard` is
  locked (L-06). The new ledger routes this pass added (`node/api/ledger.py`,
  `node/api/node.py`) are read-only projections of consensus state: they cannot
  mutate a balance, and an operator that serves them does not validate anything the
  chain has not already validated.

- **By design, not defects.** Three things read like holes and are not: the DEX
  clearing price is not checked per transaction because a block clears every order
  for a pool at one price (documented in `tx.py:1030-1035`); a staller is not
  slashed, only denied the win and the reward (`NO_BOND.md` §6, and
  `_apply_proof:880-882` gives the loser `+0` wins and no mint); and a miner that
  stops committing `availability` simply drops out of the next roster, because
  retirement is implicit in the bond-free design.

---

## 5. Tooling baseline

```
$ ruff check src tests
All checks passed!

$ ruff format --check src tests
238 files already formatted

$ mypy src
Success: no issues found in 109 source files

$ python -m pytest -q
1888 tests, 0 failures, 0 errors  (--junitxml tally; 57.4 s of test time;
                                   pyproject.toml:103 deselects engine/adversarial/
                                   slow/network/container by default)

$ python -m pytest tests/unit/test_poc_audit_12_8.py -q
....                              (the four reproductions in §7)
```

No lint, format or type debt. The full suite is green with the PoCs in it: the
findings are *reproducible behaviour*, not broken tests, which is why they are
written as assertions that currently pass and will have to be inverted by the fix.

---

## 6. Remediation plan and timing

Nothing was changed in `src/` by this pass: the three High findings are consensus
rules, and a rule change belongs in a reviewed commit of its own, not in an audit
commit. **All four steps have since been applied in exactly that follow-up commit;
see §8 for what landed, what moved in `rules_hash`, and the one place where this
analysis was wrong.** The order below is the order of risk, and all of it is cheap
*now* in a way it will never be again — the chain is unlaunched, so
`docs/design/UPGRADE.md` needs one note and the rules move once, whereas after
launch the same change is a hard fork with a coordination window.

1. **H-04 (onboarding drain) — smallest change, largest immediate loss.** Cap the
   sponsored fee at the floor in `_onboarding_sponsored` (`tx.py:271-288`) and in
   the applier's reserve branch (`:1745-1756`), so a sponsored transaction costs
   exactly `params.min_fee`. Two lines plus a test that a newcomer naming
   `fee = reserve * 2` is rejected. Independent of H-03/H-05.
2. **H-03 (self-witnessing) — the one that steals games.** Add
   `State.witnesses_for(epoch, exclude=(white, black))`, use it for both the receipt
   and the checkpoint in `timeout.validate_claim` (`:173-202`), and make the proof
   path (`block.py:718` → `verification.py:416-428`) verify clock evidence against
   the same filtered set instead of `state.public_keys()` (`state.py:1146-1160`).
   Filter the matchmaker's witness-coverage count (`matchmaker.py:962-981`) so a
   relay refuses to pair a match without enough independent witnesses. The four PoC
   tests invert: the forged claim must now fail with a quorum error.
3. **H-05 (finality floor) — the largest structural risk.** Allow
   `finality_min_weight = 0` (`config.py:558`) and set it to `0` on `MAINNET` and
   `TESTNET`, so weight is settled wins and nothing else; a roster with no wins
   simply cannot finalise (`threshold_reached` already returns `False` for a
   zero total). If the one-miner bootstrap case must keep working, gate the floor on
   roster size instead of applying it unconditionally.
4. **L-07 (state growth) — cleanup, same commit or later.** Prune `timeout_claims`,
   `reveals`, `availability` and `epochs` past the window that reads them, in
   `apply_block_body` alongside `reclaim_closed_htlcs` (`block.py:1069`), with a
   named retention constant per class, mirroring `HTLC_CLOSE_RETENTION_BLOCKS`.

Steps 1 and 4 change what is valid without touching the `rules_hash` digest: the
digest is `NetworkParams` only (`config.py:959` excludes `RULES_HASH_EXCLUDED` and
nothing else), so tightening sponsorship (1) and pruning buried records (4) leave it
byte-identical while the set of acceptable blocks and the `state_root` at a height
both move. That is the dangerous combination — an upgraded node and an unupgraded
one disagree with **no version marker to detect it** — so all four steps belong in
one pre-genesis change rather than in a staged rollout, and only step 3 (a
`finality_min_weight` value) would move the digest itself.

The four PoCs are deliberately kept in the tree as the regression suite for these
fixes; §7 names them.

---

## 7. Reproduction appendix

All of them live in `tests/unit/test_poc_audit_12_8.py` and are run by the default
`pytest` invocation. The names and assertions below are the ones the audit shipped;
§8.5 lists what each became once the fix landed.

| PoC | Finding | What it drove through consensus code |
| --- | --- | --- |
| `test_the_claimant_can_witness_its_own_timeout_claim` | H-03 | Registers the claimant as a witness, builds a `FlagReceipt` naming its opponent at `0` ms plus the hybrid checkpoint signed by the claimant alone, and pushes the `TIMEOUT_CLAIM` through `validate_transaction` and `timeout.validate_claim`. |
| `test_a_roster_player_is_already_a_witness_for_its_own_match` | H-03 | Shows `State.active_witnesses(epoch)` already contains both seats of the match, so the registration in the test above is optional — the fold is the whole vulnerability. |
| `test_free_seats_outweigh_paid_honest_wins` | H-05 | Builds one epoch roster of 3 honest 10-win seats and 60 zero-win attacker seats, then asserts the attacker alone clears the 2/3 threshold (60/90) while the honest seats alone do not (30/90). |
| `test_a_zero_balance_newcomer_drains_the_onboarding_reserve` | H-04 | Seeds the reserve in the genesis state, has a zero-balance account send a sponsored `REGISTER` naming `fee = reserve.balance`, mines one block, and asserts the reserve is reduced to its 10% rebate (`reserve_before // 10`) while the miner's immature balance grew by ≥ 80% of the reserve. |

Each test asserted the *current* (vulnerable) outcome, so it passed before the fix
and failed — loudly and at the exact rule — as soon as the fix landed. That is the
direction §6 asked for: the fix commit inverted the assertions rather than deleting
the tests.

---

## 8. Remediation landed

One follow-up commit applied all four §6 steps together, before genesis, because
steps 1 and 4 change which blocks are valid without moving `rules_hash` — the
combination §6 calls dangerous. Nothing about the findings themselves changed: they
were consensus rules, and the rules moved once.

### 8.1 H-03 — a match's seats cannot witness their own evidence

`clocks.independent_witness_keys(public_keys, certificate)` is the single filter,
applied *inside* `verify_clock_evidence` and `verify_move_evidence`, so the flag
receipt, the clock checkpoint, every per-ply receipt and the refused-checkmate
checkpoint all verify against the witness set minus `{certificate.white,
certificate.black}`. Seat *move* signatures are still checked against the
unfiltered map: the seat is the author there, not a witness.

* `timeout._match_witnesses` (the `timeout_claim` path) uses the same helper, so
  the chain and the proof verifier cannot drift on which seats count.
* The relay gate moved with it: `Matchmaker._witness_coverage_ok_locked` now
  requires `clock_witness_quorum + MATCH_SEATS`, because the two seats a pairing
  consumes are inside the epoch's reported witness count and are unusable for that
  match.
* `State.active_witnesses` is unchanged and still the whole epoch set: the fold is
  what lets a small network settle a flag at all, and the filter is about a
  *match*, not about an epoch.

Regression suite: `test_the_claimant_can_no_longer_witness_its_own_timeout_claim`
(the forgery now dies at "flag receipt fails witness verification"),
`test_a_roster_player_is_not_a_witness_for_its_own_match`, and
`test_the_relay_refuses_to_pair_without_clock_witnesses` (the `quorum + 2` rule).

### 8.2 H-04 — a sponsored fee is the floor, not the sender's number

`_onboarding_sponsored` returns `False` when `tx.fee > params.min_fee`, so a
sponsored onboarding transaction costs exactly `min_fee` out of the reserve. The
validator and the applier call that one predicate — the mirror §6 asked for is the
shared predicate itself, not a second copy of the rule — and an oversized sponsored
fee now simply fails the ordinary balance check. The reserve's exposure is
`reserve // min_fee` distinct free identities, and gifting them still buys no
finality weight at §8.3.

Regression suite: `test_a_zero_balance_newcomer_cannot_drain_the_onboarding_reserve`
(rejected by both the validator and the applier, reserve untouched) and
`test_a_newcomer_can_still_be_sponsored_at_min_fee` (onboarding still works, the
reserve moves by exactly `min_fee` less the rebate).

### 8.3 H-05 — finality weight is settled wins

`finality_min_weight` is now `Field(default=1, ge=0)`; `TESTNET` and `MAINNET` set
it to `0`, so weight is `miner_stats.wins` and nothing else. A roster of zero-win
seats cannot finalise (`threshold_reached` refuses a zero total) and a fleet of free
seats contributes `0` to both sides of the fraction. `DEVNET` pins `1` so its pinned
genesis and block fixtures stay byte-identical; the field's default stays `1` for a
network that wants the tiny-roster bootstrap floor.

This is the one step that **moves `rules_hash`**: both public genesis documents and
the two `genesis_hash` pins in `config.py` were regenerated in the same change
(`python scripts/make_genesis.py`; devnet's hash is unchanged, which is the check
that its fixtures did not move).

Regression suite: `test_free_seats_do_not_outweigh_paid_honest_wins`, which asserts
the fixed arithmetic on `MAINNET` **and** reproduces the old 60/90 attack by
lowering the floor to `1` on the same roster.

### 8.4 L-07 — the write-only records are swept, with one correction

`src/sccp/chain/retention.py` holds the two sweeps, wired into `apply_block_body`
beside the HTLC reclaim:

| Sweep | Retention | What it drops |
| --- | --- | --- |
| `prune_settled_timeout_claims` | `TIMEOUT_CLAIM_RETENTION_WINDOWS` x `claim_window` (2x) | claims that are disputed or finalised and buried past every block that could still name them |
| `prune_epoch_commitments` | `EPOCH_COMMITMENT_RETENTION_EPOCHS` (1 epoch) | raw `availability`/`reveals` entries for an epoch that already opened and turned them into its roster |

An **open** claim is never pruned: it is the record that stops a second claim for
the same match. `epochs` is **not** pruned, and this is where §3.4 was wrong twice:

* **The records are not trie leaves.** §3.4 said `epochs`, `availability`,
  `reveals`, `witnesses` and `timeout_claims` are "serialised into the state trie
  (`state.py:1624-1646`), so every leaf is permanent". They are serialised into the
  *snapshot*; `State.leaf_count` counts accounts, pools, hash locks, swap
  commitments, tokens and the finalised checkpoint and nothing else. A sweep
  therefore cannot move `state_root` — it changes what a node remembers. That
  shrinks step 4's blast radius (there is no root divergence to reason about)
  without removing the reason to land it in the same pre-genesis change: two nodes
  that disagree about whether a pruned record exists still disagree about whether a
  *later* block that reads it is valid.
* **No retention window exists for `epochs`.** A checkpoint at any past epoch
  boundary can still be attested, and `verify_attestations` reads that epoch's
  roster, so an epoch record is read arbitrarily far in the future; pruning one
  would make a block that used to be valid invalid. That needs a new consensus
  window (and a `rules_hash` move), not a cleanup, so it stays open here on
  purpose. The growth keeps the shape §3.4 priced it at: one record per epoch,
  never per block.

Regression suite: `test_a_resolved_claim_is_pruned_but_an_open_one_never_is`,
`test_epoch_commitments_are_pruned_once_their_epoch_has_opened` and
`test_the_pruning_sweeps_agree_across_nodes_and_change_no_root` (two nodes given the
same state and height prune the same keys, and the root does not move).

### 8.5 The four PoCs, before and after

| Audit-era test | Now | What the inverted test asserts |
| --- | --- | --- |
| `test_the_claimant_can_witness_its_own_timeout_claim` | `test_the_claimant_can_no_longer_witness_its_own_timeout_claim` | the self-witnessed claim is refused ("flag receipt fails witness verification") by both `timeout.validate_claim` and `validate_transaction`, and no record opens |
| `test_a_roster_player_is_already_a_witness_for_its_own_match` | `test_a_roster_player_is_not_a_witness_for_its_own_match` | the fold still contains both seats, `independent_witness_keys` removes exactly them, and a third roster seat is still an independent witness |
| `test_free_seats_outweigh_paid_honest_wins` | `test_free_seats_do_not_outweigh_paid_honest_wins` | on mainnet the attacker holds weight 0 and the honest 30/30 finalises; a zero-win roster cannot finalise; the same roster on a floor of `1` still shows the 60/90 attack |
| `test_a_zero_balance_newcomer_drains_the_onboarding_reserve` | `test_a_zero_balance_newcomer_cannot_drain_the_onboarding_reserve` and `test_a_newcomer_can_still_be_sponsored_at_min_fee` | the oversized sponsored fee is refused by the validator and the applier with the reserve untouched, while a `min_fee` sponsorship still onboards the newcomer |

### 8.6 What the change cost, and what is still open

* **Verification:** the full suite is green with every PoC inverted — **1892 tests,
  0 failures, 0 errors** (58.2 s of test time), up from the 1888 the audit measured;
  `ruff check src tests`, `ruff format --check src tests` (239 files), `mypy src`
  (110 files) and `scripts/make_genesis.py --check` are all clean.
* **Still open, deliberately:** pruning `epochs` (§8.4); a `max_fee` concept for
  ordinary transactions (§2.2); and the witness *service* may still sign a match it
  is playing in — harmless now, because the chain refuses such evidence, but a
  relay-side guard would save it the wasted work.

*End of audit. The next pass should start from §8.5 and the retention window that
`epochs` still needs.*
