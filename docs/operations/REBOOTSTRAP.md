# Re-bootstrapping a premine-free chain after everyone leaves

> **Bond-free, premine-free (current).** Mainnet has no genesis allocation and no
> faucet (docs/design/NO_BOND.md §9, `genesis/mainnet.json`). The only issuance is
> the block subsidy paid to miners, so a chain whose miners have all gone offline
> has to be brought back by people who already hold coins and by the recovery
> controls below -- there is no premine to fall back on.

| | |
| --- | --- |
| When | every miner is offline, `witnesses: 0`, and height is flat or heartbeat-only |
| Blast radius | onboarding (nobody can pay a fee) and proof production (the roster is too small to fill a proof block) |
| First move | fund one returning miner's dust, keep the clock moving, then let the roster grow |

Two problems block a cold re-start, and neither needs new money:

1. **Capital.** A newcomer with a zero balance cannot pay the `register` /
   `availability` / `reveal` fees that make it matchable.
2. **Clock and roster.** The chain only advances on transactions or proofs, and a
   2-3 seat roster cannot assemble a `wins_required = 3` proof block.

## What changed to fix this

Four consensus controls (a coordinated upgrade, `rules_hash` bumped) plus one
operational playbook. All are premine-free: none mints a coin.

| Control | Parameter | What it does |
| --- | --- | --- |
| **A. Proof-aware retarget** | `proof_starvation_retarget` | Lowers `wins_required` toward `k_min` when a whole retarget window settled fewer proofs than one block owes, even at the target cadence. A two-seat roster can then fall to a single-proof block instead of stalling forever. |
| **B. Softer onboarding windows** | `availability_grace_epochs` (+ reveal rule) | An `availability` commit may target an epoch up to `lead + grace` ahead, and a `reveal` is valid in *any* epoch before its target (not only `E-1`), so a slow or irregular clock cannot void a commitment. |
| **C2. Onboarding reserve** | `onboarding_rebate_bps`, `onboarding_rebate_height` | A slice of every block's fees is routed to a protocol-owned reserve account. That account pays a zero-balance account's first onboarding fees -- recycled fees, never minted. A funded account always pays its own fee, so the reserve cannot be drained by someone who could just pay. |
| **C3. Fee burn** | `fee_burn_bps`, `fee_burn_height` | A slice of every block's fees is destroyed rather than paid to the miner -- credited to no account, so it leaves circulating supply and is recorded in `burned`. It runs alongside the reserve (10% reserve + 10% burn leaves the miner 80% plus the subsidy); never minted. |
| **D. Bounded-clock keeper** | (operations) | A funded account submits one dust transaction per block so a heartbeat block always has a transaction to carry. No consensus change. |

See docs/design/ONBOARDING.md for the design rationale and
`src/sccp/config.py` for the shipped values.

## Re-bootstrap checklist

Do these in order. The first two are the only ones that need a funded human; the
rest are mechanical.

1. **Fund one returning miner's dust (cold start only).** The onboarding reserve
   starts empty on a brand-new chain and only fills from fees, and fees need a
   matured balance. So the very first newcomer still needs a tiny transfer:
   ```bash
   # from any account that already holds ZQWX, send ~3 fees of dust
   sccp --network mainnet --node $NODE wallet transfer --to <new-miner-addr> --amount 0.00003
   ```
   `min_fee` is 1000 units = 0.00001 ZQWX, and onboarding is three transactions
   (3,000 units). The reserve receives 10% of every fee, so a `min_fee`
   transaction adds 100 units: **one sponsored newcomer needs ~27-30 settled
   fee-paying transactions first** (3,000 / 100, less the 10% its own sponsored
   fees return), not one. Ten dust transfers leave it enough for a single
   transaction, so keep the keeper's fee volume in mind, not just the height.

2. **Start a clock keeper (or expect a stall when the mempool is empty).** A
   proofless heartbeat block must carry exactly one transaction; with nothing in
   the pool the builder returns `None` and height stops. Run a funded account
   that sends one dust transfer per block interval (this is the testnet `drip`
   idea, run by hand on mainnet):
   ```bash
   # one dust self-ish transfer every target_block_seconds keeps a tx in the pool
   while true; do
     sccp --network mainnet --node $NODE wallet transfer --to <keeper-addr> --amount 1 || true
     sleep 600
   done
   ```
   At 600 s and `min_fee` 1000 units this costs ~0.00144 ZQWX/day, and most of it
   returns to the miner as fees.

3. **Let newcomers commit availability.** With the reserve funded, a zero-balance
   miner's `register` / `availability` / `reveal` are paid by the reserve. Because
   of `availability_grace_epochs`, a commit that lands an epoch or two late still
   makes the roster.

4. **Wait out the lead.** Availability is committed `availability_lead = 2` epochs
   ahead, so a newcomer first becomes matchable two epochs after it commits. On
   mainnet (20-block epochs, 600 s) that is ~40 blocks / ~6.7 h of steady blocks;
   the clock keeper supplies them.

5. **Keep at least two same-variant matchable seats.** A proof needs a winner and
   a distinct same-variant loser. With `wins_required` able to fall to `k_min = 1`
   (control A), two seats suffice; three or four make blocks land sooner.

6. **Check the quorum inputs.** A heartbeat block still needs the relay to be
   chain-sourced (`--roster-source chain`), drand to answer, and
   `clock_witness_quorum` (3 on mainnet) met -- reference `witnesses`,
   `register_witness` keys may be fee-only. Pairing needs two more than that,
   because neither seat of a match may witness it: 5 active witnesses on mainnet.

7. **Confirm recovery.** `/v1/status` shows a rising height, `/v1/difficulty`
   shows `wins_required` stepping down toward `k_min` while proofs are scarce, and
   `/v1/blocks` shows blocks carrying proofs again. See
   [`CHAIN_STALLED.md`](CHAIN_STALLED.md) if any of the four proof inputs is still
   missing.

## Upgrading a running chain

`onboarding_rebate_height` and `balance_invariant_height` pin a rule to a height:
set them to the coordinated-upgrade height on a live chain so blocks below it
replay exactly as they were validated. A fresh launch leaves both `None` (active
from genesis). Changing any of these fields changes `rules_hash`, so re-run
`scripts/make_genesis.py` and republish the genesis hash for a new network; a
running network activates the change by height instead.

