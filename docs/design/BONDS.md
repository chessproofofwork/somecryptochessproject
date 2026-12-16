# Bonds: what is locked, what is returned, what is forfeited

> **Superseded by [`NO_BOND.md`](NO_BOND.md).** The chain is now **bond-free for
> participation**: `min_bond`, `clock_witness_bond` and `min_timeout_bond` are zero
> on every shipped network. The only optional stake is `timeout_dispute_bond` on a
> `timeout_dispute` (0.80.0), returned when the dispute stands and burned when the
> claimant proves it baseless. This page is kept as the record of the *historical*
> bonded design and its slashes; where it and `NO_BOND.md` disagree, `NO_BOND.md`
> and the code win.
>
> Status (historical): sections 1-3 were normative for the bonded chain and
> descriptive of the code. Finality checkpoints, the header attestation set,
> finalized-height state and `slash_equivocation` ship in this tree.
> [`ECONOMICS.md`](ECONOMICS.md) asks what a bond *prices*; this page records
> what the chain did with it. Wire formats are in [`PROTOCOL.md`](PROTOCOL.md)
> 10.2, 10.4 and 12.6.

A bond here is **locked capital, not a fee**. Moving coins into a bond does not
spend them: `Account.balance` falls and `Account.bonded` rises, and
`withdraw_bond` moves them back once the lock has expired. The chain's only uses
for a bond are (a) to make an identity expensive to hold, and (b) to have
something to take when the identity misbehaves.

## 1. Every bond on the chain

| Bond | Size | Held in | Released | Forfeited |
| --- | --- | --- | --- | --- |
| Miner registration | `min_bond` (500 ZQWX mainnet) | `Account.bonded` of the miner | `unregister` starts unbonding; `withdraw_bond` pays it back after `unbond_delay` (1,000 blocks) | Stall slash (10%); finality equivocation (100%) |
| Miner top-up | any amount | same account | same | same |
| Clock-witness registration | `clock_witness_bond` (50 ZQWX) | `WitnessRecord.bond` | renewing the seat (`register_witness` again) carries it; stopping releases it with `unregister_witness` (which starts `unbond_delay`) and `withdraw_bond` (which pays it back after) — on the CLI, `sccp witness unregister` and `sccp witness withdraw`. A witness that is also a miner releases it with its registration through `unregister`/`withdraw_bond`, and `unregister_witness` refuses a registered miner so the two exits never overlap | 100% on `slash_evidence` (contradictory receipts) |
| Timeout claim | `min_timeout_bond` (10 ZQWX) | `TimeoutClaimRecord.bond` | returned to the claimant on dispute or on finalisation | Never. It is a hold, not a penalty; a false claim costs the fee and the settled dispute |
| Finality attestation | none of its own | the miner's registration bond | not separately released | 100% of the account's bonded balance on proven checkpoint equivocation (`slash_equivocation`) |

The registration bond is **not** slashed for going offline, withholding a
reveal, or failing to attest. Those are liveness failures: the chain's answer is
to leave the miner out of the next roster (a withheld reveal is public and the
miner is dropped), not to take its capital. Slashing is reserved for
*contradiction* -- one identity signing two different things about the same
height -- because that is the only behaviour a bond can make irrational.

## 2. What the code enforces today

| Behaviour | Charge | Where |
| --- | --- | --- |
| Registering | `bond >= min_bond`, balance must cover bond + fee | `chain/tx.py: _validate_register` |
| Unbonding | `unregister` (a miner) or `unregister_witness` (a witness-only account) sets `unbonding_height = height + unbond_delay`; the bond is unspendable until then | `_apply_unregister`, `_apply_unregister_witness`, `_validate_withdraw_bond` |
| Ending a witness seat | `until_epoch` is capped at the current epoch, so the seat drops out of `active_witnesses` at the boundary while the record stays for `slash_evidence` until the bond is withdrawn | `_apply_unregister_witness`, `_apply_withdraw_bond` |
| Being in a roster | the account must be registered, bonded at `min_bond`, unexpired and unbanned at that epoch | `state.is_eligible`, `state.roster` |
| Losing on time | 10% of `min_bond`, split 30% claimant / 20% witnesses / 50% burned, capped at what the seat still holds (bond first, then balance) | `chain/timeout.py: apply_stall_slash` |
| A clock witness signing contradictory receipts | its whole witness bond is burned and the witness is de-registered and banned for `unbond_delay` | `chain/timeout.py: apply_slash` |
| A disproved timeout claim | nothing is forfeited: the claimant's bond is returned and the claim is void | `chain/timeout.py: apply_dispute` |

That last row is a correction: [`ECONOMICS.md`](ECONOMICS.md) described the claim
bond as forfeited when a claim is disproved. The implementation returns it. The
claim bond's job is to make a claim a capital commitment for the length of the
dispute window, and the fee is what a false claim actually costs. If a real
penalty is wanted it should be written here first and implemented as a separate
rule, not inferred from the existing code.


## 3. Finality checkpoints and the equivocation slash

> **Status: implemented.** `BlockHeader.finality` carries an optional
> `FinalitySet`; `State.finalized_height`/`finalized_hash` are consensus state;
> `/v1/finality` collects attestations and `/v1/status` reports the finalised
> height; and `slash_equivocation` is a signed transaction. The build order in
> `IMPLEMENTATION_PLAN.md` was followed: signatures and the collection route
> existed before the header field shipped.

Finality is a signed statement, so it is the one place where a single identity
can provably contradict itself.

* **What is signed.** At every epoch boundary a roster miner signs
  `H("sccp/v1/checkpoint", {network, height, block_hash})`, where `block_hash`
  is `checkpoint_hash(header)`: the header hash *without* its finality set.
  Excluding the set keeps the digest computable before the attestations exist;
  when the set is absent the key is absent from every other header's preimage,
  so existing block hashes do not move.
* **Where it rides.** A block at a later height may carry a `FinalitySet` in its
  header. A set below the threshold is valid and accumulates across blocks; a
  block may carry the same set again, but only the first threshold-crossing one
  changes state.
* **What makes a block final.** When `3 * attested_weight >= 2 * total_weight`
  over the miners eligible at the checkpoint height (registration live,
  `min_bond` held, not banned), the checkpoint becomes final. Weight is the
  account's bonded balance, including top-ups; a zero-bond network (devnet)
  counts each eligible seat once so the mechanism remains testable.
  `State.finalized_height`/`finalized_hash` are part of `state_root`, and
  `Chain` refuses to adopt a branch whose block at that height differs. The
  status route reports the finalised height and the lag behind the tip.
* **What is slashable.** Two attestations signed by the same address for the
  same `(network, height)` with different `block_hash`. One identity cannot vote
  for two forks; `slash_equivocation` carries both attestations in its payload.
* **The penalty.** `apply_equivocation` burns the account's whole bonded
  balance -- not shared with a reporter, not paid to anyone -- and de-registers
  and bans the miner for `unbond_delay`. Burning is deliberate: a reporter
  reward would pay a third party to hunt, and would make a false accusation
  profitable to attempt.
* **The evidence.** The accused's registered public key is read from state, so an
  offline verifier can check the whole claim from the transaction and the chain
  alone: no header has to be trusted and no history has to be fetched.
* **The quorum on a small roster.** Weight is the seat's bond, so on a
  two-miner roster *both* seats must sign or nothing finalises. That is accepted
  rather than lowered: a 51% threshold would let one seat finalise alone.
  Testnet is expected to show a finality lag most of the time, which is exactly
  the signal an operator needs.

The residual: a bonded seat can still equivocate **once**, if it is willing to
lose the bond, and only its own stake is taken. At 500 ZQWX the loss is larger
than any single block's subsidy, which is what makes one contradiction
irrational; it does not stop a seat that has already decided to leave.

## 4. Where a bond is *not* the answer

* **Liveness.** A miner that stops attesting only shrinks the quorum's weight;
  the chain reports a finality lag and waits. Confiscating a bond for absence
  would punish a restart.
* **Weak play.** Nothing on chain compares a move to an engine line
  (`PROTOCOL.md` 9.2), so there is no quality rule a bond could back.
* **Disputes about the past.** A bond cannot retroactively settle a fork. That
  is what the checkpoint mechanism provides, and the bond protects the
  signature that contradicts it.
