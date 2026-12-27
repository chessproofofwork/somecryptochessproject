# Economics: bonds, rewards and what they are supposed to price

> **Bond-free (current).** The chain no longer requires a capital bond for
> participation: `min_bond`, `clock_witness_bond` and `min_timeout_bond` are zero
> on every shipped network (docs/design/NO_BOND.md). Read "bond" below as the
> *historical* mechanism; the current identity cost is availability plus settled
> wins, and equivocation burns unvested rewards and resets the weight a seat
> earned by playing. The one optional bond is `timeout_dispute_bond` on a dispute
> (0.80.0), which miners, witnesses and claims do not need. The analysis of what a
> bond *would* price is kept because it is the argument for why removing it costs
> little security.

> Status: **analysis, not a mainnet commitment.** The parameters below are the
> ones in `src/sccp/config.py` today. The testnet has not yet run continuously
> for the 30 days the implementation plan asks for, so the measurements this
> document calls for do not exist yet. Where a number is an estimate it says so;
> where a parameter is a policy choice it says that too. Nothing here changes
> consensus: the authoritative values are `NetworkParams`, and
> `PROTOCOL.md` is normative for the rules that use them.

The question this page answers is narrow: **what does it cost to produce a
block, what does a block pay, and what does an attacker have to lock up to
manufacture those rewards without doing the work?** It is deliberately not a
price model for ZQWX; a token with no market has no price to model.

---

## 1. Issuance

| Parameter | Testnet | Mainnet |
| --- | --- | --- |
| `subsidy` (native ZQWX per paying block) | 50 | 50 |
| `halving_interval` (blocks) | none | 210,000 |
| `max_supply` | none (valueless) | 21,000,000 |
| `target_block_seconds` | 30 | 600 |
| `wins_required` (`k`, proofs per paying block) | 1 | 3 |
| `rounds_per_epoch` | 3 | 5 |
| `epoch_length` (blocks) | 5 | 20 |
| `coinbase_maturity` (blocks) | 40 | 100 |
| `bootstrap_end_height` (last proofless block) | 19 | 101 |

The last row is the bootstrap window (WHITEPAPER §5.2): the blocks that pay the
subsidy without carrying a proof. Mainnet's window is the maturity floor rather
than the epoch bound, because the coin credited at height 1 is spendable only at
101 and a premine-free chain cannot pay a fee before that -- so its first 101
blocks mint 5,050 ZQWX without a proof, and the first fee-paying heartbeat block
is 102. Testnet and devnet allocate a faucet at genesis and keep the epoch bound.

The mainnet schedule sums to exactly the cap, which is why the two numbers were
chosen together: `50 × 210,000 × 2 = 21,000,000`. Each halving halves the
per-block subsidy, and the total over all eras is twice the first era. There is
no tail emission and no fee-funded security budget after the cap; transaction
fees (minimum 1,000 base units = 0.00001 ZQWX per transaction) are negligible at
today's volumes and are not modelled as miner revenue.

At 10-minute blocks the first era runs about four years. That is long enough
that the schedule has not been calibrated against observed miner behaviour; it
is the same order as Bitcoin's for the same reason (a four-year constant makes
hardware investment legible), not because it was measured here.

**A block is only paid if it carries its proofs.** A block with fewer than `k`
proofs mints nothing (`block.py: minted_subsidy`). A bootstrap block (before
the first matchable epoch) is the one exception, and that window is a fixed
function of the parameters, not something a miner can extend. A proofless
"heartbeat" block mints nothing and earns only seal work, so it cannot be farmed
(`block.py: proofless_allowed`).

## 2. Who is paid, and for what

The coinbase pays the **block producer**, and a proof is only admissible when
`proof.winner == header.miner` (`block.py: check_proof`). So:

- winning a game is a **licence to mint**, not a payment;
- the licence cannot be transferred: nobody else can put your proof in their
  block, so proofs are not a tradeable commodity and there is no proof market to
  manipulate;
- a winner who does not run a node earns nothing, and a miner who never wins
  earns nothing.

A paying block needs `k` distinct proofs from *ended* epochs, each spent once, and
a roster member may play at most `max_games` games per epoch (the availability
commitment, capped at `rounds_per_epoch`). On mainnet that is at most 5 games per
miner per epoch of 20 blocks. A single miner can therefore produce at most
`floor(5 / 3) = 1` paying block per epoch from its own proofs; the rest of the
epoch's blocks must be produced by other miners' proofs.

This is the property that makes the chess work the scarce input: seal work is
cheap (mainnet seal target is 16 bits, roughly 65k hashes per block, which a
laptop does in milliseconds), so the cost of a block is dominated by producing
`k` wins, and producing wins is dominated by playing strength and by getting
paired.

## 3. Costs

| Cost | Mainnet value | Notes |
| --- | --- | --- |
| Seal work | ~2^16 hashes | negligible on any modern CPU; the difficulty retarget keeps it near that |
| Engine compute | `nodes_per_move = 250,000` | about a second per move on one core for a modern engine; 5 games × ~120 plies per epoch is a few minutes of CPU |
| Registration bond | 500 ZQWX, locked for `registration_epochs = 30` epochs, `unbond_delay = 1,000` blocks | returned on unbond, not spent; the cost is the opportunity cost of holding it |
| Clock-witness bond | 50 ZQWX | for a witness seat, not a miner |
| Timeout-claim bond | 10 ZQWX per claim | returned on dispute or finalisation; a false claim costs its fee, not its bond (`BONDS.md` §2) |
| Fees | 0.00001 ZQWX per transaction | availability, reveal and registration transactions; negligible |

A miner's real cost is therefore the bond (capital) plus a few minutes of CPU
per epoch (operating). There is no specialised hardware: the work is chess
search, which gets cheaper every year, so the cost side of the system trends
down while the subsidy is fixed. That is a deliberate difference from Bitcoin:
the work cannot be bought in bulk from a hardware vendor, but it also does not
create a hardware moat.

## 4. Reward arithmetic and variance

Per epoch, a miner's expected paying blocks are `min(wins, quota) / k`, and each
pays 50 ZQWX. A miner that wins every game it plays (5 per epoch) can expect
`floor(5/3) = 1` paying block per 200 minutes, worth 50 ZQWX, before any
competition for the *same* block: because the block must be produced by the
winner, there is no competition for a proof, only for the seal, which is cheap.
The variance is in *winning*, not in settling.

That has an important consequence the whitepaper states as a goal rather than a
result: a strong engine's income is close to deterministic, and a weak engine's
is zero. There is no lottery in the Bitcoin sense, because a proof cannot be
raced on once produced. The remaining variance is pairing: a miner that is not
paired in an epoch earns nothing that epoch.

`k = 3` is what makes the income lumpy rather than per-game: a miner that wins one
or two games in an epoch earns nothing, and a miner that wins three earns one
subsidy. With 5 games per epoch, the possible outcomes are 0 or 1 paying blocks,
so the income distribution is `P(0) = P(wins < 3)` and `P(1) = P(wins ≥ 3)`.
Lowering `k` to 1 (as the testnet does) makes every win pay immediately and
removes the lumpiness; raising it to 5 makes a perfect epoch pay once and
nothing less pays. `k = 3` is a policy choice between "too noisy" and "too
forgiving", not a measured optimum.


## 5. Self-play and Sybil: what the bond has to price

A pair of identities that always plays each other wins every game by
construction. The cost of that arrangement is two registration bonds, and the
return is bounded by the quota: on mainnet, at most one paying block per epoch
per pair, 50 ZQWX, if the pair settles its own proofs.

| Persistent self-play pair (mainnet) | Value |
| --- | --- |
| Capital locked | 1,000 ZQWX (two 500 bonds) |
| Maximum income | 50 ZQWX per epoch (200 min) |
| Gross return on bonded capital if always paired | ~1.5% per hour, ~36% per day |
| Time to repay the bond from income | ~3 days |

That return is high enough that the bond alone does **not** make self-play
unattractive, and this document should not pretend otherwise. Three things bound
it, and only the first is consensus:

1. **The quota.** Five games per epoch per identity is the hard ceiling. No
   amount of capital buys more games from one identity; it buys more identities.
2. **The beacon decides the opponent.** `protocol/pairing.py` sorts the round's
   candidates by a score over the beacon and pairs neighbours; distinct
   addresses and remaining quota are the only constraints. A pair that wants to
   play itself can only be drawn against itself, and a rematch the draw makes is
   played like any other game. Earlier revisions separated pairs on a
   node-derived funder/subnet/ASN projection and later on an epoch-roster
   opponent-cooldown window; both were removed because each was an input a relay
   and a block had to agree on, and a mismatch there cost liveness rather than
   collusion (`WHITEPAPER.md` sections 10.5 and 13.3). Rematch friction is the
   bond's job, not consensus's.
3. **Detection and slashing.** There is no consensus rule that proves
   self-play; only timeout and stall evidence is slashable (10% of the loser's
   bond on a proven stall). A self-play pair that plays legal chess is
   indistinguishable from two honest miners that happen to be owned by the same
   person, which is the honest limit of the design.

The mainnet bond of 500 ZQWX was chosen so that a self-play pair is expensive in
absolute terms, not so that it is unprofitable in percentage terms. If the
testnet measures the return above as sustainable, the parameter to raise is the
bond (or lower the per-block subsidy), not `k`: raising `k` reduces every
miner's income, honest or not, while the bond targets the identity cost that
Sybil behaviour actually pays. **Recommendation for mainnet: keep 500 ZQWX as the
floor, and require the 30-day testnet run to show a self-play return below the
cost of capital before freezing it.** If it does not, the next candidates are a
2,000 ZQWX bond or a 10 ZQWX per-block subsidy at the same 21M cap, both of which
change the return by 4× and 5× respectively without touching the chess rules.

## 6. Draws, resignations and pooling

A draw is a valid, provable result and pays nothing: both seats spent an epoch's
quota and produced no proof. Two comparable engines shuffle into draws, which is
why `sccp miner run --resign-after-plies` exists (the devnet harness sets 60, the
deployed testnet stack passes none so its games reach a real result): a
resignation is a decisive result both seats co-sign, so it converts a worthless
draw into a proof for the stronger side. That is an operator policy, not a
consensus rule; a miner that resigns too eagerly gives away its own income.

There is no pool payout mechanism. The coinbase pays one address, so a mining
pool would have to be custodial: participants would have to trust the operator to
distribute, and the operator would be the registered identity for bond and
pairing purposes. That is why pooling is not built, and why the plan treats it as
an open decision rather than a missing feature. The honest summary is: variance
is low for a strong engine (section 4), so the demand for pooling that exists in
Bitcoin does not exist here yet.


## 7. Bonds other than registration

| Bond | Value | Slashed when | Where |
| --- | --- | --- | --- |
| Registration | 500 ZQWX | not slashed; the bond is returned after `unbond_delay` | `chain/tx.py: _validate_register` |
| Clock witness | 50 ZQWX | a witness that signs contradictory receipts has its whole bond burned and is de-registered, not merely removed from the quorum | `chain/timeout.py: apply_slash`, `state.active_witnesses` |
| Timeout claim | none | never forfeited: a claim locks no bond (`min_timeout_bond` is zero on every shipped network); the claim is gated by its fee and witness quorum, and is limited to one attempt per match | `chain/timeout.py: validate_claim` |
| Timeout dispute | `timeout_dispute_bond` (10 ZQWX on shipped networks) | burned when the claimant answers with flag evidence proving the disputed move was not accepted (`timeout_answer`); returned when the dispute stands | `chain/timeout.py: apply_dispute`, `apply_answer`, `release_dispute_bonds` |
| Stall (proven time forfeit) | nothing | nothing is charged: the staller loses the game and earns nothing (`miner_stats.games` rises, `wins` does not), so a flag costs it no reward and no finality weight; the block that finalises the claim pays the *witnesses* 10% of its own subsidy (`subsidy * witness_time_forfeit_share_bps / 10000`) | `chain/timeout.py: finalise_claim`, `chain/block.py: _apply_proof` |

The claim is what stops a miner from spamming claims against an opponent that is
merely slow to publish: it costs its fee, must carry a witness quorum (3
witnesses on mainnet) whose receipts the chain verifies, and only one claim
attempt per match is allowed. The optional dispute bond is what makes taking a
valid win off the board costly when the dispute is baseless; the witness
registration remains bond-free, and the dispute bond is returned after an
unanswered answer window.

## 8. Faucet

The testnet faucet grants 100 ZQWX per address with an in-memory cooldown. It is
unauthenticated and resets with the node, which is acceptable only because the
network is valueless. A public faucet needs persistent quotas, a proof-of-work or
attestation gate, and a budget, none of which is built; the plan lists it as a
testnet-only edge. The faucet grants are a visible funding link on a testnet,
where every account shares one benefactor, so a funder indexer should exclude them
or the whole roster looks like one operator.

Mainnet has no faucet and no genesis allocation. A newcomer is funded by two
mechanisms instead: the proofless bootstrap window, which pays the subsidy to
whoever mines the first 101 blocks because that is how long the chain needs for a
coinbase to mature, and the onboarding reserve, which pays a zero-balance
account's first three fees out of 10% of block fees. Both are in
[`ONBOARDING.md`](ONBOARDING.md), and the reserve's fill rate -- about 27 settled
fee-paying transactions per sponsored newcomer -- is the number a launch plan has
to be sized against. There is no registration bond to size: the bond-free model
is [`NO_BOND.md`](NO_BOND.md).

## 9. What is missing before these numbers are trustworthy

1. **A continuous testnet run of at least 30 days** with two or more independent
   miners and a published block cadence. The current Compose stack resets on
   every deploy, so no long-run measurement exists.
2. **Engine-strength distribution.** The testnet roster is a handful of engines of
   known strength; a real network's win-rate distribution determines the variance
   in section 4.
3. **Bond opportunity cost.** The analysis treats the bond as locked capital with
   no return; a market price for ZQWX would change that, and the point of the
   bond is that it is expensive to hold idle.
4. **Self-play data.** How often the beacon draws two identities one operator
   funds is measurable off chain from `transfer` transactions and a published
   roster, and has not been measured yet. The chain stores no such label, by
   design (`WHITEPAPER.md` section 10.5).
5. **Fee revenue.** Fees are negligible today. If they become material, they add
   a second income stream this document does not model.
6. **The cap.** 21M is a statement about scarcity, not a measured optimum; the
   halving schedule follows from it.

Until (1)-(4) exist, mainnet parameters are provisional and the launch decision
in `IMPLEMENTATION_PLAN.md` section 2.4 stays open.

## 10. Attack cost summary

| Behaviour | What it costs | What it buys | Bound by |
| --- | --- | --- | --- |
| Self-play pair | 1,000 ZQWX bonded, plus CPU | ~50 ZQWX per epoch if always paired | quota, pairing diversity, section 5 |
| Sybil fleet (N identities) | 500 ZQWX × N | one quota per identity; no more per identity | bond cost; the quota is per identity, so this is the parameter that matters |
| False timeout claim | 10 ZQWX per claim | pressure on an opponent | witness quorum, claim bond, `test_chain_timeout.py` |
| Withholding a won game's proof | the win itself (no block) | nothing: the proof is not transferable | `check_proof`'s winner/miner rule |
| Playing a weak engine | the bond plus CPU | nothing: losses earn nothing | `minted_subsidy` pays only proven wins |
| Proofless heartbeat | seal work only | a block with no subsidy | `proofless_allowed`, `earned_block_work` |

