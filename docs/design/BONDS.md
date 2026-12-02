# Bonds: what is locked, what is returned, what is forfeited

> Status: sections 1-2 are normative for implemented consensus behaviour and
> descriptive of the code. Section 3 is design-only and is not wired.
> [`ECONOMICS.md`](ECONOMICS.md) asks what a bond *prices*; this page records
> what the chain actually does with it, and is the reference for every implemented
> bond and slash. Wire formats are in [`PROTOCOL.md`](PROTOCOL.md) 10.2 and 10.4.

A bond here is **locked capital, not a fee**. Moving coins into a bond does not
spend them: `Account.balance` falls and `Account.bonded` rises, and
`withdraw_bond` moves them back once the lock has expired. The chain's only uses
for a bond are (a) to make an identity expensive to hold, and (b) to have
something to take when the identity misbehaves.

## 1. Every bond on the chain

| Bond | Size | Held in | Released | Forfeited |
| --- | --- | --- | --- | --- |
| Miner registration | `min_bond` (500 ZQWX mainnet) | `Account.bonded` of the miner | `unregister` starts unbonding; `withdraw_bond` pays it back after `unbond_delay` (1,000 blocks) | Stall slash (10%); finality equivocation (100%) is design-only (§3) |
| Miner top-up | any amount | same account | same | same |
| Clock-witness registration | `clock_witness_bond` (50 ZQWX) | `WitnessRecord.bond` | `unregister_witness` returns it | 100% on `slash_evidence` (contradictory receipts) |
| Timeout claim | `min_timeout_bond` (10 ZQWX) | `TimeoutClaimRecord.bond` | returned to the claimant on dispute or on finalisation | Never. It is a hold, not a penalty; a false claim costs the fee and the settled dispute |
| Finality attestation (design-only; §3) | none of its own | the miner's registration bond | not separately released | 100% of the registration bond on proven equivocation in the intended design; no such transaction ships |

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
| Unbonding | `unregister` sets `unbonding_height = height + unbond_delay`; the bond is unspendable until then | `_apply_unregister`, `_validate_withdraw_bond` |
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


## 3. Finality equivocation (the one full-bond slash)

> **Status: design only, not implemented.** No checkpoint header field, finality
> transaction, finalized-height state or `slash_equivocation` path exists in
> this tree. The rules below describe the intended design, not current
> consensus behaviour; sections 1-2 record the slashes that ship.

Finality is a signed statement, so it is the one place where a single identity
can provably contradict itself.

* **What is signed.** At every epoch boundary, a roster miner may sign
  `H("sccp/v1/checkpoint", {network, height, block_hash})`, where `block_hash`
  is the hash of that block's header *without* the finality set. Excluding the
  attestations is what keeps the digest computable before they exist.
* **What would make a block final.** A block whose attestation set reaches
  `3 * weight >= 2 * total` of the roster's bonded weight -- counting only
  miners eligible at that height (registration live, `min_bond` held) -- would
  be final. A node would not reorg a finalised block, and the status route
  would report the finalised height so an operator could see the lag.
* **What is slashable.** Two attestations signed by the same address for the
  same `(network, height)` with different `block_hash`. One identity cannot vote
  for two forks; that is the equivocation this slash exists for.
* **The penalty.** The intended penalty would burn the whole registration bond
  -- not share it with a reporter, not pay it to anyone -- and would de-register
  and ban the miner for `unbond_delay`. Burning is deliberate: a reporter reward
  would pay a third party to hunt, and would make a false accusation profitable
  to attempt.
* **The evidence.** A `slash_equivocation` transaction would carry both
  attestations. The accused's registered public key would be read from state, so
  an offline verifier could check the whole claim from the transaction and the
  chain alone: no header has to be trusted and no history has to be fetched.
* **The quorum on a small roster.** Weight would be the seat's bond, so on a
  two-miner roster *both* seats would have to sign or nothing would finalise.
  That is accepted rather than lowered: a 51% threshold would let one seat
  finalise alone. Testnet is expected to show a finality lag most of the time,
  which is exactly the signal an operator needs, and the status route would show
  it.

The residual: a bonded seat can still equivocate **once**, if it is willing to
lose the bond, and only its own stake is taken. At 500 ZQWX the loss is larger
than any single block's subsidy, which is what makes one contradiction
irrational; it does not stop a seat that has already decided to leave.

## 4. Where a bond is *not* the answer

* **Liveness.** In the intended design, a miner that stops attesting only
  shrinks the quorum's weight; the chain would report a finality lag and wait.
  Confiscating a bond for absence would punish a restart.
* **Weak play.** Nothing on chain compares a move to an engine line
  (`PROTOCOL.md` 9.2), so there is no quality rule a bond could back.
* **Disputes about the past.** A bond cannot retroactively settle a fork. That
  is what finality is intended to provide, and the design in section 3 is what
  the bond would protect.
