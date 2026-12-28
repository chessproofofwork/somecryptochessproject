# Onboarding without a premine: first identities, the reserve and the fee burn

> **Bond-free, premine-free (current).** Mainnet genesis allocates nothing, so the
> only way a new miner enters is by paying three fees it does not yet hold. This
> page is the live design note for how a zero-balance newcomer is onboarded --
> the bootstrap window, the proof-aware retarget, the softer availability
> windows, the onboarding reserve and the fee burn -- and for what that
> mechanism does and does not bound. It is the material that
> [`BOOTSTRAP.md`](BOOTSTRAP.md) §8 held before that page became pre-11/30
> history, and the operating procedure is
> [`docs/operations/REBOOTSTRAP.md`](../operations/REBOOTSTRAP.md).

> **Status: testnet only. Unaudited. No mainnet. Test coins are worthless.**

## 1. The problem

A miner becomes matchable by landing three transactions -- `register`,
`availability`, `reveal` -- and every transaction pays a fee. A premine-free
chain has no account that can pay one at height 0, and the only balance it can
ever produce is a coinbase, which is not spendable until `coinbase_maturity`
blocks after it was credited. Two things follow, and both are consensus
properties rather than operating advice:

1. the first blocks of a premine-free chain must settle **without** a proof, or
   the chain cannot reach a height at which anyone can buy the transactions that
   would produce one; and
2. after that, an account with a zero balance still cannot pay its *first*
   three fees, so a slice of everybody else's fees has to be able to pay them.

Nothing here mints a coin. The window moves the proof requirement; the reserve
moves fees that were already paid; the burn removes them. Total issuance is the
same as a chain without any of it.

## 2. The bootstrap window

`bootstrap_end_height` (`chain/block.py`) is the last height at which a block may
carry no proofs and still take the subsidy. It is derived from two facts, not
chosen: availability is committed two epochs ahead, so the first epoch that can
*actually* hold a roster is one past the nominal first matchable epoch; and a
proof may only reference an epoch that has ended, so the first block that can
carry one is the first block of the epoch after that. On mainnet that is
height 79.

`bootstrap_covers_maturity` then stretches the window to reach the first
spendable coinbase. A premine-free chain that stopped at 79 would owe
`wins_required` proofs at a height where no account can pay for the transactions
that produce one -- the chain stops dead, and the reserve stays empty too,
because it only ever receives a slice of fees already paid
(`docs/audits/GOAL_ALIGNMENT_12_8_26.md`, GA-12-01). With the floor, mainnet's
window ends at **101** (`coinbase_maturity + 1`), so its first 101 blocks mint
50 ZQWX each without a proof: **5,050 ZQWX**, 0.024% of the cap, collected by
whoever mines first. That is the honest description of a bootstrapped
premine-free chain -- Bitcoin's first blocks have the same shape -- and it is a
grant, so it is disclosed rather than implied.

The flag is a `NetworkParams` field rather than a bare `max()` inside
`bootstrap_end_height` because it changes which blocks are valid, so it rides in
`rules_hash`: a node on the old rule set refuses to sync instead of forking at
the window's edge (audit D-14). Testnet and devnet allocate the public faucet at
genesis, so they pay a fee from height 0 and keep the epoch-schedule-only window
(`bootstrap_covers_maturity = False`). `tests/unit/test_coldstart.py` mines a
premine-free chain through the window with the real builder and validator and
fails if a network whose genesis allocates nothing sets the floor aside.

## 3. Proof-aware retarget

`proof_starvation_retarget` (`chain/difficulty.py: _proof_starved`). Difficulty
normally reads only block spacing, so a chain kept alive by heartbeat blocks at
the target cadence looks "on schedule" and `wins_required` never falls. A two-
or three-seat roster cannot fill a `wins_required = 3` proof block, so it would
be stranded even after the window. When a whole retarget window settles fewer
proofs than one block owes, `k` now drops toward `k_min` even at the target
cadence. It retimes the schedule; it credits no work and mints nothing.

The window counts **qualifying** proofs -- `BlockHeader.proofs_settled`, which
from `token_isolation_height` is the block's proofs of the network's own variants
only -- so a chain-registered token's extra proofs cannot mask a starved roster's
window and hold `k` up (PROTOCOL.md 12.2). A heartbeat block reports none, as
before.

## 4. Softer availability windows

`availability_grace_epochs`. An `availability` commit may target an epoch up to
`availability_lead + grace` ahead, and a `reveal` is valid in any epoch before
its target rather than only in `E-1`. A stalled or irregular clock -- exactly
what a chain being restarted by hand has -- can no longer void a commitment that
was already paid for.

## 5. The onboarding reserve

`onboarding_rebate_bps` (`1_000` = 10% on testnet and mainnet; devnet leaves it
off so its pinned fixtures do not move). A slice of
each block's fees is credited to a protocol-owned account,
`onboarding_reserve_address(params)`: a well-formed hybrid public-key blob whose
tail is a hash of a public seed, so no one holds a private key for it and only
the protocol rules spend it. It is an ordinary account leaf, so its balance is
committed by `state_root` and survives a restart.

There is no custodian handoff and no template key to replace: the premine those
keys belonged to was removed on 2026-11-30, and `BOOTSTRAP.md` §2 is pre-11/30
history. The reserve and the bootstrap window are the only onboarding mechanisms.

`_onboarding_sponsored` (`chain/tx.py`) decides when the reserve, not the
sender, pays a fee. All four conditions must hold:

* the transaction is one of `ONBOARDING_TX_TYPES` -- `register`, `availability`,
  `reveal`, and nothing else;
* `onboarding_rebate_active(height)`;
* the fee is at most `min_fee`; and
* the sender's balance is **below** the fee and the reserve's is not.

Two properties come out of that list. A funded account always pays its own fee,
so the reserve cannot be drained by someone who could simply pay. And the
sponsored fee is capped at `min_fee` -- the reserve pays the *onboarding* price,
never an amount the newcomer names; without the cap one sponsored transaction
would name the reserve's whole balance and move it into a miner's coinbase
(audit H-04). With it, the reserve's exposure is `balance // min_fee` distinct
free identities.

### 5.1 How fast it fills

The reserve receives **10% of each fee**, so a `min_fee` transaction (1,000
units) adds 100 units to it. Onboarding is three fees, 3,000 units. Therefore:

* **~30 settled fee-paying transactions must land before the reserve can
  sponsor one newcomer** (3,000 / 100), not "once any block carries a fee";
* a sponsored fee is itself a fee in the block that carries it, so 10% of it
  returns to the reserve: the net cost of one sponsored newcomer is ~2,700
  units, **~27 fee-paying transactions**; and
* ten `min_fee` transfers leave the reserve holding 1,000 units -- enough to
  sponsor one *transaction*, not one newcomer
  (`docs/audits/GOAL_ALIGNMENT_12_8_26.md` §12.2, probe 2).

That is the number a first operator must size a keeper against, which is why
[`REBOOTSTRAP.md`](../operations/REBOOTSTRAP.md) states it instead of promising
that any fee funds everyone after it.

## 6. The fee burn

`fee_burn_bps` (`1_000` = 10%). A second slice of each block's fees is destroyed
rather than paid to the miner: it is credited to no account, so it leaves
circulating supply and is recorded in `State.burned`, the counter slashing
already maintains (the reduced balances commit it through `state_root`). It runs
alongside the reserve -- testnet and mainnet route 10% of fees to each, leaving
the miner the remaining 80% plus the subsidy -- and, like the reserve, it mints
nothing. `onboarding_rebate_bps + fee_burn_bps` may not exceed 10,000.

## 7. What this bounds, and what it does not

The reserve makes identity creation **free at the margin** and bounds it by
*other people's fee volume*, not by an attacker's capital. A Sybil operator that
wants free identities keeps them at zero balance: forward any subsidy out, and
the next epoch's `availability` and `reveal` (2 x `min_fee` per identity per
epoch) are sponsored again. What stops that from being unbounded is the inflow,
not a price: a network with no fees can sponsor nobody, which is exactly the
state of a chain at launch, and why the bootstrap window has to carry the first
identity itself.

Real wins and pairing diversity remain the defences that cost something; the
reserve does not make them cheaper. `README.md` §3.3 is the canonical statement
and [`NO_BOND.md`](NO_BOND.md) §3-§6 the design behind it.

## 8. Parameters

| Field | Mainnet | Meaning |
| --- | ---: | --- |
| `bootstrap_covers_maturity` | `True` | stretch the proofless window to the first spendable coinbase (window ends at 101; `False` on testnet/devnet, whose genesis funds a faucet) |
| `coinbase_maturity` | `100` | blocks before a coinbase is spendable; the window floor is `coinbase_maturity + 1` |
| `subsidy` | `50 ZQWX` | paid to every block, proof or not, inside the window |
| `proof_starvation_retarget` | `True` | lower `wins_required` toward `k_min` when a window settles fewer proofs than one block owes |
| `availability_grace_epochs` | `2` | how far past `availability_lead` an `availability` commit may target |
| `onboarding_rebate_bps` | `1_000` | fee slice routed to the reserve |
| `onboarding_rebate_height` | `None` | `None` = every block, which is what a fresh genesis gets; a running chain pins its upgrade height |
| `fee_burn_bps` | `1_000` | fee slice destroyed, recorded in `State.burned` |
| `fee_burn_height` | `None` | as above |
| `token_isolation_height` | `None` | first height at which only the network's own variants fill a block's quota; `None` = every block, as a fresh genesis gets, and a running chain pins its upgrade height. A registered token's proofs then ride along as extras and earn no chain work, no witness slice and no finality weight |
| `min_fee` | `1_000` units | also the per-identity cap on a sponsored fee |

All of these are `NetworkParams` fields and part of `rules_hash`, so changing
one is a coordinated upgrade with a new genesis (`UPGRADE.md`).

## 9. Where it is enforced

| Behaviour | Code | Test |
| --- | --- | --- |
| Window end, maturity floor | `chain/block.py: bootstrap_end_height` | `tests/unit/test_coldstart.py` |
| Proof starvation | `chain/difficulty.py: _proof_starved` | `tests/unit/test_chain_difficulty.py` |
| Fee split, reserve credit, burn | `chain/block.py: settle_block_rewards`, `apply_block_rewards` | `tests/unit/test_recovery_controls.py` |
| Sponsorship, `min_fee` cap | `chain/tx.py: onboarding_reserve_address`, `_onboarding_sponsored` | `tests/unit/test_recovery_controls.py`, `tests/unit/test_poc_audit_12_8.py` |
| Availability grace, reveal window | `chain/tx.py`, `chain/state.py` | `tests/unit/test_recovery_controls.py` |

## 10. History

`BOOTSTRAP.md` is kept as the record of the premine/tranche policy that preceded
the bond-free model; nothing in it is current. The bond-free decision itself is
[`NO_BOND.md`](NO_BOND.md), and the cold-start procedure is
[`REBOOTSTRAP.md`](../operations/REBOOTSTRAP.md).
