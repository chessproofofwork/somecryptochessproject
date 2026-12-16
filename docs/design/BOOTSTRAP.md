# Bootstrap, genesis custody and faucet plan (pre-11/30 history)

> **History: this page describes a mainnet that no longer exists.** The premine
> was removed on 2026-11-30: mainnet genesis allocates nothing
> ([`NO_BOND.md`](NO_BOND.md) §9), `genesis/mainnet-premine.json` was deleted,
> and `scripts/make_genesis.py` mints no genesis coins. There is no bootstrap
> grant and no custodian. Everything below is the record of the policy that was
> replaced -- the tranches, the template keys, the disbursement and renunciation
> paths -- and no line in it is a current instruction. The live mechanism is
> [`ONBOARDING.md`](ONBOARDING.md); the bond-free decision is
> [`NO_BOND.md`](NO_BOND.md); the operating procedure is
> [`docs/operations/REBOOTSTRAP.md`](../operations/REBOOTSTRAP.md).

> **Status at the time: policy for a mainnet that had not launched.** No mainnet
> existed and no external audit had closed, and testnet and devnet coins were
> worthless then as they are now. The three addresses in the manifest were
> **template entries** that were never promoted to custody: the grant they were
> to hold was removed first.

This page replaced the single-sentence premine disclosure with the launch plan:
what genesis was to allocate, who was meant to control it, how it was spent, how
a custodian could renounce it, and how a new miner was to get bond capital. The
public allocation was to be in `genesis/mainnet-premine.json` (deleted); the
generator that pinned the total is
[`scripts/make_genesis.py`](../../scripts/make_genesis.py).

## 1. Genesis allocation

Mainnet allocates **6 basis points of the 21,000,000 ZQWX cap**: **12,600 ZQWX**
in three equal **2-bps (4,200 ZQWX)** tranches. There is no custom-token
allocation at genesis; every C960 is mined or, on testnet only, seeded as demo
liquidity.

The addresses below were **templates** — real keys generated for rehearsal, not
final mainnet custody. The operator intended to be one of three custodians and
would have replaced all three entries with public data supplied by the actual
custodians. The labels would have stayed; the address and public key would have
changed per tranche.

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

The split changed the genesis hash. The pin at the time was
`8e32aef463c65fc8fe12a9fe5b2f2634d2dffb361ec199612cb00d40150b1968`;
that document and that hash were retired when the premine was removed, and
`make_genesis.py --check` now pins the premine-free `genesis/mainnet.json`
instead. The rest of this section is the record of how a live pin was meant to
be republished -- replacing the template keys changed both the document and the
hash, and the new pin went out before any launch announcement -- not a task.

## 2. Template keys and the custody handoff (withdrawn)

The `.secrets` keyfiles of that period were **template keys**, not launch
custody. They were generated from independent OS-random 32-byte seeds and
independent random passphrases, with mode `0600`, to rehearse the three-way
split, verify the manifest schema and pin the total:

```text
.secrets/mainnet-premine-1.key        .secrets/mainnet-premine-1.passphrase
.secrets/mainnet-premine-2.key        .secrets/mainnet-premine-2.passphrase
.secrets/mainnet-premine-3.key        .secrets/mainnet-premine-3.passphrase
```

`.secrets/` is gitignored. No private key, seed, mnemonic or passphrase is in the
repository, the genesis document or this page. The manifest published only the
addresses and hybrid public keys.

The policy at the time was that the template keys were **not** the final
allocation: they were not to be distributed as the premine or used on mainnet
after the handoff. The intended arrangement was three different people: the
operator and two prospective custodians. Each custodian was to create their own
wallet and share only public data; nobody was to send a private key, keyfile,
passphrase, seed or mnemonic to the operator. The procedure below was never
carried out -- the premine was removed before custody was assigned.

### Handoff procedure before genesis freeze (never completed)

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

Until every step was complete, the honest description was "three template keys,
with a planned three-custodian handoff", not "three people already control the
premine". A template key was not evidence of a custodian.

The plan was that if the handoff could not be completed, the operators would not
launch with a one-person allocation: they would either delay the freeze or treat
the grant as one custody domain and disclose that explicitly.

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

## 4. Renunciation (historical)

A custodian could have renounced in two ways:

- **Before genesis was frozen.** Remove that tranche from
  `genesis/mainnet-premine.json`, regenerate `genesis/mainnet.json` with
  `scripts/make_genesis.py`, update the mainnet pin, and publish the new hash.
  This was the clean path because no coins would ever exist. It was also how a
  template entry was to be replaced: overwrite the placeholder with the
  custodian's address and public key, then regenerate.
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

## 7. What this did not solve

- At the time the manifest held template keys. The operator intended to use three
  people (the operator and two prospective custodians), but until they generated
  wallets, supplied public data and published a new genesis hash, the
  three-custodian claim was a plan, not a fact. The premine was removed before
  that handoff ever happened.
- The disbursement and renunciation rules were policy, not consensus.
- A 6-bps grant would have been a genesis allocation, so "no issuer" would have
  needed the caveat.
- Early issuance would still have accrued to the first roster; the bond, subsidy
  and bootstrap budget needed the 30-day soak and an external review before launch.

The honest claim at the time was: the supply cap counted the grant, the grant was
to be split across three custodian keys before the genesis freeze, and the
distribution policy was disclosed. The template keys did not count as custody.
The claim "no operator holds the coins" would have been false at height 0.

## 8. Recovery controls (moved to ONBOARDING.md)

The premine-free recovery controls that used to be this section -- the
maturity floor on the bootstrap window, the proof-aware retarget, the softer
availability windows, the onboarding reserve and the fee burn -- are current,
not history, so they live in [`ONBOARDING.md`](ONBOARDING.md). The operating
procedure is
[`docs/operations/REBOOTSTRAP.md`](../operations/REBOOTSTRAP.md).
