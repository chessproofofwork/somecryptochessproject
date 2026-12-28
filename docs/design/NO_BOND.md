# Moving to a bond-free chain: identity by participation, finality by play

> Status: **landed — this is the shipped rule set.** Implemented across the tree
> (docs/design/NO_BOND.md §9 phases 1-6 plus the clock-witness fold). `rules_hash`
> changed, so devnet and testnet reset to the new genesis and mainnet adopts it at
> genesis before launch. This page records the decision to remove every bond
> (`min_bond`, `clock_witness_bond`, `min_timeout_bond`) from both testnet and the
> mainnet launch genesis, why the renewal-by-transaction model was a liveness trap,
> and what replaces each job a bond did. It is the companion to
> [`BONDS.md`](BONDS.md), which now describes the *historical* bonded chain; the
> current chain is bond-free. Wire formats are in [`PROTOCOL.md`](PROTOCOL.md) and
> the rollout rules are in [`UPGRADE.md`](UPGRADE.md).


The change is a new rule set, so it changes `rules_hash` and therefore the
genesis hash: devnet and testnet reset, and mainnet adopts it **at genesis**
before launch (mainnet cannot reset later). See §8.

## 1. Why: the renewal paradox

On the bonded chain a seat is a **leased registration**, not a membership:

* a miner is matchable only while `registered_until_epoch >= epoch`, which
  `_apply_register` sets to `epoch + registration_epochs` (`tx.py:1320`);
* a clock witness is active only while `until_epoch >= epoch` and it still holds
  a bond, which `_apply_register_witness` sets the same way (`tx.py:1359`);
* both are refreshed only by resubmitting `register` / `register_witness` /
  `update_registration`, and `deploy/keep_testnet_seats.py` is the thing that
  resubmits them ("Nothing renews either on its own").

So seat liveness requires a transaction to be *mined* — and whether that
transaction can be mined depends on the liveness you are trying to restore. The
observed failure on the live testnet:

1. below `clock_witness_quorum` the relay refuses to pair (`open: 0`);
2. no games → no win proofs → every block is a proofless heartbeat;
3. a proofless block must carry **exactly one** transaction (consensus,
   `block.py:864`), chosen by `Mempool.select_transactions` ordering on
   `(-fee, sender)` (`mempool.py` ~`:502`);
4. all fees tie at `min_fee`, so the lowest sender address wins every block, and
   the witness renewal addresses sort after the miner addresses — the renewals
   never mine;
5. witnesses never renew, `active_witnesses` drains to zero, and (1) repeats.

The bond is **not** the cause of the loop — the **lease that needs a renewal
transaction** is. Removing the bond without removing the lease would keep the
deadlock. Removing *both* is the clean fix, and it also deletes a large amount of
edge-case machinery (`withdraw_bond`, `unbond_delay`, unbonding, top-ups,
bond-first-then-balance debit, the zero-bond devnet fallback). See §5 of
[`ECONOMICS.md`](ECONOMICS.md): the project's own analysis already concedes the
bond does not make self-play unattractive, so little security is lost.

## 2. Where each job a bond does today moves to

| Bond (today) | Its real job in code | Replacement |
| --- | --- | --- |
| `min_bond` (miner) | ① `matchable()` gate `account.bonded >= min_bond` (`state.py:1202`); ② **finality weight = bonded balance** (`finality.py:143`); ③ base of the 10% stall slash (`timeout.py: stall_slash_amount`); ④ equivocation burn | ① roster = availability committers (§3); ② finality weight = **settled wins** (§4); ③ stall slash **removed** (§6); ④ equivocation burns **pending rewards + resets weight** (§5) |
| `clock_witness_bond` | ① `active_witnesses` gate `bond > 0` (`state.py:1215`); ② 100% burn on `slash_evidence` equivocation (`timeout.py: apply_slash`) | ① active = a **standing, non-expiring** registration with no bond; ② equivocation → **ban + forfeit of pending rewards**; witness paid from the block it settles (§3) |
| `min_timeout_bond` (claim) | spam hold during the dispute window; **returned** on dispute/finalise | removed; a claim still costs its fee and must carry a valid witness quorum, which is the real gate (`timeout.py: validate_claim`). A new **optional** `timeout_dispute_bond` on a dispute is different: setup stays bond-free and only the accused who chooses to dispute locks it |
| finality attestation | uses the miner bond as weight | uses **settled wins** as weight (§4) |

Two facts make this cheap:

* **`MinerStats.wins` is already live consensus state.** `_apply_proof` does
  `stats.wins += delta` for the winner on every accepted proof (`block.py:830`)
  and it is under `state_root` (`state.py` snapshot `miner_stats`). The new
  finality weight reads existing state — no new counter to invent.
* **`Account.immature` already holds pending coinbase rewards**, released by
  `release_matured(height)` at the start of a block (`block.py:1001`). That is the
  "something to take" that replaces the equivocation bond with no deposit
  (§5).

## 3. Identity by participation: the roster is the availability commitment

Today `State.open_epoch` already builds each epoch's roster from the
**availability** commitment (`tx` AVAILABILITY, committed
`availability_lead` epochs ahead) plus the matching **reveal**, filtered by
`matchable()`. `matchable()` adds exactly two bond-era conditions we remove:
`registered_until_epoch >= epoch` and `account.bonded >= min_bond`
(`state.py:1196–1203`). Drop both and a seat is:

> an account that committed availability for this epoch, revealed its nonce, and
> is not banned.

Consequences, all simplifying:

* **No registration lease and no renewal transaction.** There is no
  `registered_until_epoch` to refresh, so the keeper's miner renewal path
  disappears and the paradox in §1 cannot recur for miners.
* **Retirement is implicit.** A miner that stops committing availability simply
  drops out of the next roster — self-pruning, no `unregister`/`withdraw_bond`.
* **The liveness-critical path becomes availability + reveal.** Those are the
  only transactions a miner must land to keep earning, so the mempool fairness
  fix in §7 is **mandatory**, not optional: a starved `availability` empties the
  next roster exactly as a starved `register_witness` emptied the witness set.
* **`availability_lead` friction** (a fixed two-epoch lead,
  `first_matchable_epoch`) is unchanged, but is now the only onboarding delay; a
  later tuning pass may lower it so a new miner joins faster.

Clock witnesses analogous: a witness is a **standing registration with no expiry
and no bond**. `active_witnesses(epoch)` becomes "every registered witness" — a
clock receipt is valid if its signer is *registered*, not if its seat is *live*.
The relay already counts *responsive* witnesses before pairing, so a dead
registration is skipped by responsiveness, not by a lease. There is no
`until_epoch` to renew, so the witness side of the paradox is gone too.

Standing is about *expiry*, not about retroactive effect. One lever this document
left free is **age**, and it turned out to be the one that matters: a seat
registered *inside* the epoch it signs for is not a witness for that epoch
(`registered_at_height < epoch_start_height(epoch)`, audit H-06). Otherwise the
quorum is purchasable — `register_witness` costs one `min_fee` and needs no
bond, no win and no history, so a claimant could buy the seats that certify its
own win. The age rule needs no new parameter: the height is already on the seat
and the epoch's first height is derivable from the params.

## 4. Finality by play: weight is settled wins

`eligible_weights` currently returns `account.bonded` on a bonded network and `1`
per seat when `min_bond == 0` (`finality.py:124–144`). The second branch is the
devnet path and must **not** be what mainnet silently inherits — a free-identity
network with seat-count finality lets an attacker buy a 2/3 quorum for the price
of a few CPU-hours, which is the one real security property the miner bond
provided (`THREAT_MODEL.md`, long-range reorg).

Replace the weight with **cumulative settled wins**:

```
weight(address) = wins(address)      # state.stats(address).wins, already consensus
```

Properties this preserves:

* **Sybil cost = the cost of playing.** To gain finality weight an identity must
  actually win games at a strength that beats honest opponents — the same
  compute-and-skill cost honest mining pays. A fleet of free identities buys no
  vote until they can play winning chess.
* **Non-transferable.** Wins accrue to the seat that won them; they cannot be
  bought, delegated or moved. This is "proof-of-work by play" rather than
  "stake of capital", and it fits the chain's stated identity economics better
  than a deposit did.
* **Deterministic.** It is read from the checkpoint's own state at the
  checkpoint height, exactly as `eligible_weights` is now, so every node agrees.

The weight function is settled in §10 (open decision 2) and shipped:
`weight = max(finality_min_weight, wins)` over the eligible roster, with
`finality_min_weight = 0` on `MAINNET` and `TESTNET`, so a seat that has won
nothing carries no weight. A floor of `1` was the first default and it was
rejected: it is the old seat-count fallback in disguise, and 60 zero-win
identities outvoted 3 miners with 10 wins each
(`docs/audits/DEEPSEEK_AUDIT_12_8_26.md` H-05). Devnet keeps `1` so its pinned
fixtures do not move. There is no window and no cap: no `wins_window` field
exists, and the retarget reads the epoch record's settled proofs instead. The
live values are `config.py` and `chain/finality.py: eligible_weights`.

## 5. Equivocation without a bond: burn the pending rewards, reset the weight

`apply_equivocation` (finality) and `apply_slash` (witness) currently take bonded
capital. With no bond, an attacker that intends to leave could double-sign for
free. The replacement needs something to take that costs nothing to hold:

* **Burn pending (immature) rewards.** `Account.immature` already holds coinbase
  rewards until `coinbase_maturity` (`block.py:1001`). Equivocation forfeits the
  seat's immature balance (and, optionally, a fixed look-back of realised
  `balance` if a stronger deterrent is wanted). No deposit is required; the stake
  is the seat's own unvested earnings, exactly as a miner accrues it. "Pending"
  is *both* coinbase ledgers — the native subsidy and every variant-token
  coinbase (`Account.immature_assets`), which vest identically — so the slash
  empties both (`chain/slashing.py`, audit M-08).
* **Reset finality weight.** Set the seat's `miner_stats.wins` to zero (or stamp a
  `weight_reset_height` the weight function subtracts) and `ban` it for
  `unbond_delay`, so the accumulated "proof-of-work by play" is destroyed. A seat
  only has weight worth attacking after it has won many games, and equivocating
  burns exactly that — the analogue of "at 500 ZQWX the loss is larger than any
  single block's subsidy" in [`BONDS.md`](BONDS.md) §3.
* **Witness contradiction.** A witness that signs two receipts for the same
  `(game, ply)` is banned and forfeits immature rewards; if it is also a miner,
  its weight resets too. The evidence path (`timeout.py: validate_slash`) is
  unchanged except it no longer requires `record.bond > 0` to be slashable.

Residual: a brand-new, zero-weight seat can equivocate once cheaply because it
has nothing accumulated yet. That is the same residual the bonded chain already
accepts ("a bonded seat can still equivocate once"); here the *cost* is the future
income and weight it forfeits, and it buys only a fork below the finality
checkpoint, exactly as today.

## 6. Timeouts: witnesses are paid from the block they settle, not by a slash

You were right that settlement does not need the slash: a `time_forfeit` proof
already finalises via a witness-quorum-signed `clock_evidence`
(`block.py:831–839`), and the winner gets paid whether or not the loser is
punished. So:

* **Drop `apply_stall_slash` and `min_timeout_bond`.** The staller still loses the
  game and earns nothing; stalling is self-punishing (it burns the staller's own
  epoch quota and wall-time) and does not deny the winner a proof. The only loss
  is a mild grief of a relay round, which a later pass can address by trimming
  the flagged seat's future `max_games` instead of its purse.
* **A time forfeit never touches the flagged seat's rewards or its weight.**
  `forfeit_pending_rewards` and the `miner_stats.wins` reset are reachable only
  from `slash_evidence` and `slash_equivocation` — two contradictory signatures
  at one height (`chain/slashing.py`, `chain/finality.py: apply_equivocation`,
  `chain/timeout.py: apply_slash`). `finalise_claim` does neither: the flagged
  seat keeps every unvested coinbase (`Account.immature`,
  `Account.immature_assets`) and every win it has already banked, so its finality
  weight `max(finality_min_weight, wins)` is unchanged and the only thing it
  loses is the game (`block.py: _apply_proof` books the loser as
  `wins += 0`). Losing on time is therefore already repeat-tolerant: one
  accidental flag costs one game, and only a seat that keeps flagging spends the
  epoch quota and wall-time that stalling always cost it.
* **Pay the witness quorum from that block's subsidy.** When a block carries a
  `time_forfeit` proof, split a fixed slice of that block's minted subsidy to the
  witnesses named in `proof`'s `clock_evidence.final.witnesses`, and reduce the
  miner's coinbase by exactly that slice. A custom token's forfeit pays its
  witnesses the same slice of **that token's** mint, in the token, so the ZQWX
  slice funds standard-chess forfeits only. The value checks in
  `connect_block` change from `expected_value = subsidy + fees` to
  `subsidy - witness_slice(proofs) + fees` (`block.py:1147–1157`), with the
  witnesses credited during `_apply_proof` — the same place `apply_stall_slash`
  used to credit them. It stays deterministic and inside `state_root`.

Consequence to accept honestly: **time-forfeits are rare** in this stack (games
mostly end by resignation or mate), so this pays witnesses rarely. If witnesses
must stay online around the clock, either (a) fund them from a small standing
share of each paying block to the `active_witnesses` set, or (b) **fold
clock-witness duty into the miner set** — a non-playing miner signs a match's
clock receipts and is paid from that block's slice, so there is no separate role,
seat, or bond at all. §10 tracks this as the one open economic decision.

### Optional dispute bond (0.80.0)

Hardening the disputed timeout path changed what a *dispute* must prove without
reintroducing a bond on participation:

* miners, clock witnesses and timeout **claims** still need no bond to exist,
  register, commit availability or open a claim;
* a `timeout_dispute` is optional and must carry the accused's next signed move,
  a witness-signed `MoveReceipt` and its hybrid checkpoint, plus
  `timeout_dispute_bond` (10 ZQWX on the shipped networks);
* the bond is returned when the dispute stands unanswered and is **burned** when
  the claimant answers with flag evidence showing the flag receipt arrived no
  later than the disputed move receipt (`timeout_answer`).

This stays inside the no-bond ethos: setup and settlement remain capital-free,
while the one action that can take a valid win off the board carries a refundable
stake that is forfeited only when its evidence is disproved. A claim is still
limited to one attempt per match, so a disputed claim cannot be re-opened by a
war of attrition.

## 7. The mempool fairness fix (mandatory)

Removing the lease does not remove the starvation mechanism — it moves it onto
`availability` and `reveal`, which are now the liveness-critical transactions.
`Mempool.select_transactions` orders by `(-fee, sender)` (`mempool.py` ~`:502`),
so under identical fees the lowest address drains every heartbeat slot. Fix the
tie-break so no sender is starved during a heartbeat stretch: order equal-fee
transactions by `added_height` then arrival (FIFO), or do a per-sender
round-robin within a fee tier. A priority fee on the seat-critical transactions
(`availability`, `reveal`, witness receipts) is a cheap belt-and-suspenders on top.

## 8. Code touch points, parameters, and upgrade

**Remove / simplify**

| Area | Location | Change |
| --- | --- | --- |
| Params | `config.py` | `min_bond`, `clock_witness_bond`, `min_timeout_bond` → `0` and drop the bond fields from `rules_hash` inputs, or remove the fields entirely (§3 of `UPGRADE.md` removal pattern) |
| Matchable | `state.py:1191–1203` | drop `registered_until_epoch` and `bonded >= min_bond` checks |
| Active witnesses | `state.py:1205–1216` | `until_epoch`/`bond > 0` → "registered" |
| Miner register | `tx.py:549` `_validate_register` / `_apply_register` | stop setting `registered_until_epoch`; `register` becomes optional metadata over availability, or is retired |
| Witness register | `tx.py:830` `_validate_register_witness` / `_apply_register_witness` | no bond required, no `until_epoch` expiry (standing registration) |
| Bond exits | `tx.py` `unregister`, `unregister_witness`, `withdraw_bond`, `_validate_withdraw_bond` | remove, or keep `unregister*` as "de-register" only |
| Keeper | `deploy/keep_testnet_seats.py` | drop the bond top-up and lease-renewal paths; keeper becomes health/availability only |
| Timeout | `timeout.py` | drop `min_timeout_bond`, `stall_slash_amount`, `apply_stall_slash`, `_debit_for_stall`; keep `validate_claim`/`finalise_claim`, drop `record.bond > 0` gate in `validate_slash`; 0.80.0 adds the optional, slashable `timeout_dispute_bond` and `timeout_answer` rebuttal |

**Add / change**

| Area | Location | Change |
| --- | --- | --- |
| Finality weight | `finality.py` `eligible_weights` | weight = `max(finality_min_weight, state.stats(address).wins)` over the eligible roster; the `min_bond == 0 → 1` seat-count fallback is gone, and the floor ships at `0` on mainnet and testnet (§4) |
| Equivocation | `finality.py` `apply_equivocation`; `timeout.py` `apply_slash` | burn `Account.immature`, reset `miner_stats.wins`, ban; no bond |
| Witness pay | `block.py` `_apply_proof` + `connect_block` coinbase check (`:1147–1157`) | credit the time-forfeit witnesses from the subsidy slice; subtract from `expected_value` |

**New `NetworkParams`**: `witness_time_forfeit_share_bps` (the subsidy slice;
e.g. 1000 = 10%), `timeout_dispute_bond` (the optional dispute bond, 10 ZQWX on
the shipped networks; 0.80.0), plus `finality_min_weight` (shipped at `0` on
mainnet and testnet; see §4 — there is no `wins_window` field). Every one is
part of `rules_hash`.

**Upgrade / migration** (per `UPGRADE.md`): this changes `rules_hash`, so it is a
new genesis. Devnet and testnet reset on deploy; the mainnet launch genesis is
built with these fields and **no premine** (no bond means no capital roster to
seed — `BOOTSTRAP.md` is rewritten). `HEADER_VERSION` only bumps if the header
encoding changes (it does not for a finality-weight or coinbase-arithmetic
change). Fixtures (`tests/fixtures/`, `genesis/*.json`, `openapi.json`) and the
web types move in the same commit.

## 9. Phased plan

Each phase is independently shippable and testable; the bond-free chain is only
*rules_hash*-final at the end.

1. **Fairness first (no consensus change).** `select_transactions` FIFO /
   round-robin tie-break + a priority-fee path for seat-critical txs. Unblocks
   the current testnet without any protocol change. Tests:
   `tests/unit/test_chain_mempool.py`.
2. **De-lease (consensus, smallest surface).** Drop `registered_until_epoch`
   renewal and witness `until_epoch` expiry; `active_witnesses` = registered.
   Keep bonds for one more phase so this lands alone. Tests: registration,
   roster, `test_chain_timeout.py`.
3. **Finality weight = wins.** Swap `eligible_weights`; add equivocation
   weight-reset + immature burn. Tests: `test_chain_finality.py` (new
   seat-count-vs-wins cases), `test_chain_timeout.py`.
4. **Remove bonds.** Delete the three params and their apply/validate paths;
   keeper simplification; rewrite `BONDS.md`, `ECONOMICS.md §2/§7`,
   `THREAT_MODEL.md` rows, `PROTOCOL.md` 10.2/10.4/12.6. Tests: remove the
   bond-specific cases (e.g. `test_an_equivocating_witness_loses_its_bond` →
   "…is banned and its weight resets").
5. **Witness pay-on-time-forfeit.** The coinbase split + `_apply_proof` credit.
   Tests: `test_chain_block.py` (coinbase value with a time-forfeit proof),
   `test_chain_timeout.py`.
6. **Genesis + fixtures + docs.** New genesis/no-premine, hashes, `openapi`,
   `BOOTSTRAP.md`, `IMPLEMENTATION_PLAN.md` gates, `RUNBOOK`/`ECONOMICS`.

## 10. Risks, residuals, and open decisions

**Residual risks (accept or bound):**

* **Equivocation by a zero-weight seat** is cheap once; bounded because it buys
  only a below-checkpoint fork and costs all future income/weight.
* **Stall griefing** is free (no slash) but self-punishing and does not deny a
  proof; optionally trim the flagged seat's future `max_games`.
* **Witness uptime** is a real cost even when compute is not; the pay-on-rare-
  time-forfeit model may under-incentivise 24/7 presence (see below).
* **Onboarding lead** is `availability_lead` epochs; a brand-new network needs a
  bootstrap window before its first matchable epoch (unchanged).
* **Finality on a tiny roster**: weighting by wins means a lone active miner
  cannot finalise alone when another seat holds more wins — the same shape as the
  current "both seats must sign" small-roster behaviour in `BONDS.md` §3.

**Open decisions:**

1. **Witness duty model** — separate standing witnesses paid per time-forfeit
   (simplest to land, may under-provide uptime) vs. folding clock-witnessing into
   the miner set (no separate role at all, but every miner must serve as a
   witness for matches it is not playing). Recommend shipping the first, targeting
   the second.
2. **Weight function** — *closed, shipped.* Settled wins with the floor at `0`
   on the public networks (`max(finality_min_weight, wins)`), no window and no
   cap; §4 states why a floor of `1` was rejected. The remaining question is
   only whether to weight by contiguous epochs-active, which nothing has asked
   for.
3. **Time-forfeit share** — `witness_time_forfeit_share_bps` (a starting 1000 =
   10%), and whether to also route a standing cut to `active_witnesses`.
4. **`availability_lead`** — two epochs today; whether to shorten for faster
   onboarding now that it is the only join delay.

**Docs to bring along (normative in this repo):** `PROTOCOL.md`
(bond/timeout/finality sections), `BONDS.md` (rewrite as "the bond-free chain, and
why"), `ECONOMICS.md` §2/§3/§5/§7, `THREAT_MODEL.md` (Sybil, self-play,
long-range reorg, stall rows), `WHITEPAPER.md` (identity economics),
`BOOTSTRAP.md` (no premine), `IMPLEMENTATION_PLAN.md` (launch gates),
`docs/operations/RUNBOOK.md` and `CHAIN_STALLED.md` (renewal is gone), and this
page becomes the record of the decision.

## Landing notes (shipped)

What actually landed, and the choices among the open decisions above:

* **Witness duty model (open decision 1): folded into the miner set.** Shipped
  the target, not just the stopgap: `State.active_witnesses(epoch)` is the
  registered witnesses unioned with the epoch's roster, so any available miner can
  clock-witness and there is no separate role. A dedicated `register_witness`
  key still works and needs no bond. The fold is an *epoch* fact, and a *match*
  fact narrows it: neither seat of a certificate may witness that certificate's
  evidence (``clocks.independent_witness_keys``), because a receipt is a statement
  about the opponent's clock and the fold otherwise put both players in the set
  that could prove it (`docs/audits/DEEPSEEK_AUDIT_12_8_26.md` H-03).
* **Weight function (open decision 2): settled wins, with the floor at 0 on the
  public networks.** `eligible_weights` reads `miner_stats.wins`
  (`finality_min_weight`), removing the `min_bond == 0 -> 1` seat-count fallback.
  The floor shipped at `1`, which *was* that fallback in disguise -- 60 zero-win
  seats outvoted 3 miners with 10 wins each -- so `MAINNET` and `TESTNET` now set
  `finality_min_weight = 0` and a seat that has won nothing carries no weight
  (`docs/audits/DEEPSEEK_AUDIT_12_8_26.md` H-05). Devnet keeps `1` so its pinned
  fixtures do not move; the parameter is `ge=0` so a network that wants the
  tiny-roster bootstrap floor can still ask for it.
* **Time-forfeit share (open decision 3): 10% (`witness_time_forfeit_share_bps =
  1000`), paid only to the settling witnesses.** No standing cut is routed to
  `active_witnesses` yet; that remains a possible follow-up if 24/7 witness
  uptime needs a steadier income.
* **Bonds (removed):** the bond machinery is gone, not merely inert. `min_bond`,
  `min_timeout_bond`, `clock_witness_bond` and `registration_epochs` no longer
  exist; `unbond_delay` became `ban_blocks` (the slash consequence only);
  `withdraw_bond`, `unregister` and `unregister_witness` are no longer
  transaction types; `Account` carries no
  `bonded`/`unbonding_height`/`registered_until_epoch`; the witness record has no
  bond and no expiry; a timeout claim carries no bond; and the stall slash is
  deleted. Genesis, the OpenAPI fixture and the web vectors were regenerated to
  match, and the keeper/CLI/web were updated to the bond-free model.
* **Premine (removed):** mainnet has no genesis allocation. `make_genesis.py`
  mints nothing at height 0, `genesis/mainnet-premine.json` and its generator
  path are deleted, and the mainnet genesis pin is regenerated. Every ZQWX and
  C960 is a mined subsidy; the old three-tranche bootstrap is superseded
  (`BOOTSTRAP.md`).






