# Bootstrap, genesis custody and faucet plan

> **Superseded: the premine is removed.** Mainnet genesis now allocates nothing
> (docs/design/NO_BOND.md §9). `genesis/mainnet-premine.json` no longer exists and
> `scripts/make_genesis.py` mints no genesis coins, so there is no bootstrap grant
> and no custodian. The policy below is kept for history only.

> **Status: policy for a mainnet that has not launched.** No mainnet exists and
> no external audit has closed. Testnet and devnet coins are worthless. The
> custody and disbursement rules below are operator policy; the protocol does
> not enforce a vesting schedule, a lockup or a custodian identity. The three
> addresses currently in the manifest are **template entries** and will be
> replaced by three custodians' public wallet data before genesis is frozen.

This page replaces the single-sentence premine disclosure with the launch plan:
what genesis allocates, who is meant to control it, how it is spent, how a
custodian can renounce it, and how a new miner gets bond capital. The public
allocation is in [`genesis/mainnet-premine.json`](../../genesis/mainnet-premine.json);
the generator that pins the total is
[`scripts/make_genesis.py`](../../scripts/make_genesis.py).

## 1. Genesis allocation

Mainnet allocates **6 basis points of the 21,000,000 ZQWX cap**: **12,600 ZQWX**
in three equal **2-bps (4,200 ZQWX)** tranches. There is no custom-token
allocation at genesis; every C960 is mined or, on testnet only, seeded as demo
liquidity.

The addresses below are **templates** — real keys generated for rehearsal, not
final mainnet custody. The operator intends to be one of three custodians and
will replace all three entries with public data supplied by the actual
custodians. The labels stay; the address and public key change per tranche.

| Tranche | ZQWX | Template address | Template keyfile (gitignored) | Intended custodian |
| --- | ---: | --- | --- | --- |
| `sccp-bootstrap-1` | 4,200 | `sccp1qy8afs3x2phgqwdqkgjxn5sdzmj3lymkay2t5hhh4lrhug5j7g8ugu8hml7` | `.secrets/mainnet-premine-1.key` | Bootstrap operator 1, to be assigned |
| `sccp-bootstrap-2` | 4,200 | `sccp1q87watlrt0nv8u2258a5v7n7vphfgrxexug2usz0wgx6s74vq0p6xdwnyy4` | `.secrets/mainnet-premine-2.key` | Bootstrap operator 2, to be assigned |
| `sccp-bootstrap-3` | 4,200 | `sccp1qxu70p24ren0s46lyp54ex6jqhe5l7v2vyxws5n7rfeezqsf7g7kxaexpx0` | `.secrets/mainnet-premine-3.key` | Bootstrap operator 3, to be assigned |

Each tranche is sized for one initial k=3 roster: four miners at the 500 ZQWX
registration bond plus three clock witnesses at the 50 ZQWX witness bond costs
`4 * 500 + 3 * 50 = 2,150 ZQWX`, leaving 2,050 for fees, slashed-bond top-ups and
more miners. Three tranches are intended to let three people seed the first
roster independently, not to fund full target throughput. At 500 ZQWX per miner,
one tranche funds at most eight registration bonds before fees; the roster is
expected to grow from mined subsidies.

The split changes the genesis hash. The current mainnet pin is
`8e32aef463c65fc8fe12a9fe5b2f2634d2dffb361ec199612cb00d40150b1968`;
`make_genesis.py --check` fails if the committed document and the tranche total
drift. **That pin is provisional while the manifest says `"status": "template"`:**
replacing the template keys changes both `genesis/mainnet.json` and the hash.
Regenerate the document, update `MAINNET.genesis_hash`, and publish the new pin
before any launch announcement.

## 2. Template keys and the custody handoff

The current `.secrets` keyfiles are **template keys**, not launch custody. They
were generated from independent OS-random 32-byte seeds and independent random
passphrases, with mode `0600`, to rehearse the three-way split, verify the
manifest schema and pin the total:

```text
.secrets/mainnet-premine-1.key        .secrets/mainnet-premine-1.passphrase
.secrets/mainnet-premine-2.key        .secrets/mainnet-premine-2.passphrase
.secrets/mainnet-premine-3.key        .secrets/mainnet-premine-3.passphrase
```

`.secrets/` is gitignored. No private key, seed, mnemonic or passphrase is in the
repository, the genesis document or this page. The manifest publishes only the
addresses and hybrid public keys.

**Do not treat the template keys as the final allocation.** They are not to be
distributed as the premine and they should not be used on mainnet after the
handoff. The intended arrangement is three different people: the operator and
two prospective custodians. Each custodian will create their own wallet and
share only public data; nobody sends a private key, keyfile, passphrase, seed or
mnemonic to the operator.

### Handoff procedure before genesis freeze

1. **Name the three custodians.** Record who each tranche belongs to, with an
   independent contact channel for verification.
2. **Each custodian creates a dedicated mainnet wallet on their own machine.**
   Use a fresh wallet, not a testnet or reused key:

   ```bash
   sccp --network mainnet wallet new --out bootstrap-1.key
   ```

   The passphrase must be at least 12 characters and stays with the custodian.
   Back up the 24-word phrase offline; losing the key loses that tranche.
3. **Each custodian sends only public data.** The required fields are `address`
   and `public_key` from:

   ```bash
   sccp --json --network mainnet wallet address --key bootstrap-1.key
   ```

   The output also includes `network` and `scheme`. Confirm the public data
   through a second channel. Never send `bootstrap-1.key`, its passphrase, its
   mnemonic or its master seed.
4. **The operator replaces all three manifest entries.** Put each custodian's
   `address` and `public_key` under the matching `sccp-bootstrap-N` label in
   `genesis/mainnet-premine.json`, remove `"status": "template"` or change it to
   `"final"`, and delete the now-unused `note` field.
5. **Verify the address/public-key pair.** `scripts/make_genesis.py` refuses to
   build when a public key does not derive its declared address, so a pasted
   mismatch fails before a genesis file is written:

   ```bash
   python scripts/make_genesis.py
   python scripts/make_genesis.py --check
   ```

6. **Publish the new genesis hash.** Update `MAINNET.genesis_hash` in
   `src/sccp/config.py` and this page with the regenerated hash, then run
   `pytest tests/unit` before announcing the freeze.
7. **Retire the template keys.** Delete `.secrets/mainnet-premine-{1,2,3}.key`
   and their passphrase files after the final manifest is committed and each
   custodian has confirmed the address and public key in it. They must never be
   used for the live premine. If a template key was ever copied elsewhere,
   record that and treat it as burned, not as custody.

Until every step is complete, the honest description is "three template keys,
with a planned three-custodian handoff", not "three people already control the
premine". A template key is not evidence of a custodian.

If the handoff cannot be completed, do not launch with a one-person allocation.
Either delay the freeze or treat the grant as one custody domain and disclose
that explicitly.

## 3. Disbursement policy

There is no on-chain vesting or lockup. The following is a published commitment
by the operators, verifiable after the fact from public transactions but not
enforced by consensus:

- **Purpose.** A tranche is bootstrap capital: registration bonds for miners,
  clock-witness bonds, transaction fees and direct grants that put independent
  miners on the first roster. It is not an ICO, a sale or a treasury for
  discretionary spending.
- **Minimum program.** Each operator aims to fund at least four independent
  miners and three clock witnesses before keeping any balance idle. That is the
  `2,150 ZQWX` k=3 roster above. Operators should publish the funded addresses
  and transaction ids as they go.
- **No private pre-sale.** No tranche is sold, pledged or transferred for fiat,
  another token or an off-chain promise before mainnet launch.
- **Transparency.** Every spend from a tranche is a public transfer. Publish a
  running table of `(tranche, recipient, amount, txid, purpose)`.
- **No promise of profit.** A grant to a miner buys a bond and fees, not a share
  of the chain or a claim on future issuance.

The 500 ZQWX bond and the 50 ZQWX witness bond are provisional. The 30-day
testnet soak and the external review should decide whether they are frozen as
written; a change before mainnet changes this plan and the genesis hash.

## 4. Renunciation

A custodian can renounce in two ways:

- **Before genesis is frozen.** Remove that tranche from
  `genesis/mainnet-premine.json`, regenerate `genesis/mainnet.json` with
  `scripts/make_genesis.py`, update the mainnet pin, and publish the new hash.
  This is the clean path because no coins ever exist. It is also how a template
  entry is replaced: overwrite the placeholder with the custodian's address and
  public key, then regenerate.
- **After genesis.** Transfer the unspent balance to the network's unspendable
  zero address and publish the transaction id. The protocol has no `renounce`
  transaction and no vesting contract; this is an ordinary transfer whose effect
  is visible to every node.

Renunciation is per tranche. The other operators can proceed without a quorum.
An unreachable custodian is not a chain halt: its tranche stays unspent until it
returns or the balance is burned. This is also the honest limit: a lost key means
that tranche's capital is permanently unavailable.

## 5. Faucet plan

**Mainnet has no faucet.** The genesis tranches are not a public faucet and the
node serves no `/v1/faucet` route on mainnet. A new mainnet miner gets capital
from the bootstrap program above or buys ZQWX in the market once one exists.

Testnet and devnet have a faucet because their coins are worthless:

- Genesis funds a published, deterministic faucet key.
- `POST /v1/faucet` grants 100 ZQWX per address with an in-memory cooldown.
- The cooldown resets with the node and is not authenticated. That is acceptable
  for a disposable testnet, not for anything valuable.
- If the public testnet remains open, the next step is persistent quotas
  (SQLite or a shared service), a per-client/IP window and a published budget,
  so a restart or a second node cannot reset the grant. Until then this is a
  testnet-only edge and the docs should not call it a production faucet.

## 6. Open relay admission

The bootstrap plan assumes the relay does not have an allow-list. Start the
public relay with:

```bash
sccp matchmaker run --network mainnet --roster-source chain \
    --node http://127.0.0.1:8645 --store ./relay-state.json \
    --witness-key relay.key --round-seconds 900
```

The relay bootstraps from the node's current `GET /v1/epochs/{e}` and follows
later epochs. A miner that registers, bonds and covers an epoch with availability
is admitted in that epoch without an operator editing `relay.json`. Because
availability is committed `availability_lead` epochs ahead, a brand-new miner
first appears two epochs after it starts the pipeline on testnet/devnet; there is
no manual relay edit or restart in between. The static file remains a curated
fallback for a venue that deliberately wants a closed roster; it is not the
public default in this plan. See
[`../setup/RUN_A_TESTNET_MINER.md`](../setup/RUN_A_TESTNET_MINER.md) for the
operator commands and [`PROTOCOL.md` §13](PROTOCOL.md#13-genesis-documents) for
the genesis format.

## 7. What this does not solve

- The manifest currently holds template keys. The operator intends to use three
  people (the operator and two prospective custodians), but until they generate
  wallets, supply public data and the new genesis hash is published, the
  three-custodian claim is a plan, not a fact.
- The disbursement and renunciation rules are policy, not consensus.
- A 6-bps grant is still a genesis allocation, so "no issuer" needs the caveat.
- Early issuance still accrues to the first roster; the bond, subsidy and
  bootstrap budget need the 30-day soak and an external review before launch.

The honest claim is: the supply cap counts the grant, the grant is public and
will be split across three custodian keys before the genesis freeze, and the
distribution policy is disclosed. The template keys do not count as custody.
The claim "no operator holds the coins" is still false at height 0.

## 8. Recovery controls (premine-free, current)

The superseded policy above assumed a genesis grant. With the premine removed,
a chain whose miners all leave is restarted by people who already hold coins,
using three consensus controls and one operational playbook. None mints a coin.

- **A bootstrap window that reaches the first spendable coin
  (`bootstrap_covers_maturity`).** The window is what lets a chain start with no
  premine at all, and it has to outlast `coinbase_maturity`, not just the epoch
  schedule. A roster is built from `register` / `availability` / `reveal`
  transactions, every transaction pays a fee, and the only balance a premine-free
  chain can pay one with is a coinbase older than `coinbase_maturity`. The first
  coinbase is credited at height 1 and spendable at `1 + coinbase_maturity`, so
  mainnet's window ends at 101 (its 79-block epoch bound plus 21 blocks) and its
  first 101 blocks mint 5,050 ZQWX prooflessly. With the epoch bound alone the
  chain would owe three proofs at height 80, no account on it could buy the
  transactions that produce one, and the reserve would stay empty too, because it
  only ever receives a slice of fees already paid
  (`docs/audits/GOAL_ALIGNMENT_12_8_26.md` GA-12-01). Testnet and devnet allocate
  the faucet at genesis, so a fee is payable from height 0 and they keep the
  epoch bound; the parameter is what records the difference, and
  `tests/unit/test_coldstart.py` fails if a network with no genesis allocation
  sets it aside.

- **Proof-aware retarget (`proof_starvation_retarget`).** Difficulty normally
  reads only block spacing, so a chain kept alive by heartbeat blocks at the
  target cadence looks "on schedule" and `wins_required` never falls. A 2-3 seat
  roster cannot fill a `wins_required = 3` proof block, so it would be stranded
  forever. When a whole retarget window settles fewer proofs than one block owes,
  `k` now drops toward `k_min = 1` even at the target cadence
  (`chain/difficulty.py: _proof_starved`). It retimes the schedule; it credits no
  work and mints nothing.

- **Softer onboarding windows.** `availability` may target an epoch up to
  `availability_lead + availability_grace_epochs` ahead, and a `reveal` is valid
  in any epoch before its target rather than only in `E-1`. A stall or an
  irregular clock can no longer void a commitment.

- **Onboarding reserve (`onboarding_rebate_bps`).** A slice of each block's fees
  funds a protocol-owned reserve account (a fixed, network-derived address whose
  key nobody holds). The reserve pays the fee of a zero-balance account's first
  `register` / `availability` / `reveal`. Because the fee is only recycled, never
  minted, total issuance is unchanged; and because a funded account always pays
  its own fee, the reserve cannot be drained by someone who could simply pay.
  The sponsored fee is **capped at `min_fee`**: the reserve pays the onboarding
  price, never an amount the newcomer names, so its exposure is
  `reserve // min_fee` distinct free identities rather than whatever a single
  transaction asks for (`docs/audits/DEEPSEEK_AUDIT_12_8_26.md` H-04).
  `onboarding_rebate_height` pins the rule to a coordinated-upgrade height on a
  live chain.

- **Fee burn (`fee_burn_bps`).** A second slice of each block's fees is destroyed
  rather than paid to the miner: it is credited to no account, so it leaves
  circulating supply and is recorded in `State.burned`, the same counter slashing
  already maintains (the reduced balances commit it through `state_root`). It runs
  alongside the onboarding reserve -- testnet and mainnet route 10% of fees to
  each, leaving the miner the remaining 80% plus the subsidy -- and, like the
  reserve, it mints nothing. `fee_burn_height` pins the rule to a
  coordinated-upgrade height on a live chain, and `onboarding_rebate_bps +
  fee_burn_bps` may not exceed 10000.

The operating procedure -- cold-start dust, the clock keeper, the two-seat proof
floor -- is [`docs/operations/REBOOTSTRAP.md`](../operations/REBOOTSTRAP.md).

