# Testnet operations runbook

> **Bond-free (current).** The chain is bond-free: there is no `min_bond`, no
> `clock_witness_bond` and no `min_timeout_bond` on any shipped network, and
> nothing must be *renewed* (docs/design/NO_BOND.md). Any
> guidance below about renewing leases, topping up a bond below a floor, or a
> witness seat lapsing is **historical**: the keeper now only needs to keep
> availability and reveals flowing, and clock-witness duty is folded into the
> miner set, so `witnesses: 0` can no longer deadlock pairing on its own.

This is the short, operational companion to the design docs. It covers the
stack in `docker-compose.yml`: one node, one relay, the deterministic bootstrap,
the relay's own witness key plus two independent witness services, four fixed
Stockfish seats and the two traffic-owned role seats (slow and GNU Chess). For
deployment setup and cost, see
[`../setup/TESTNET_DEPLOYMENT.md`](../setup/TESTNET_DEPLOYMENT.md). For the
cloud-side resource checklist, see [`../setup/GCP_RESOURCE_SETUP.md`](../setup/GCP_RESOURCE_SETUP.md).

When the stack is *broken* rather than merely busy, this page is the reference for
how it is put together; [`README.md`](README.md) is the triage index and
[`INCIDENT_RESPONSE.md`](INCIDENT_RESPONSE.md) is the process around it. Reach for
those first when something is down: this page explains the stack, they explain
what to do about it.


## Health checks

From the VM or a local Compose stack:

```bash
curl -fsS http://127.0.0.1:8645/v1/status   # node height, tip, mempool
curl -fsS http://127.0.0.1:8646/v1/status   # beacon epoch, matches, round, witness
curl -fsS http://127.0.0.1:8646/v1/matches  # per-game status and ply count
# The witnesses are not published on the host; ask them from inside the network.
docker compose exec -T witness-2 python -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8647/v1/status').read().decode())"
docker compose ps
docker compose logs --tail=100 node bootstrap relay miner-1 miner-2 miner-3 miner-4 drip traffic
```

From anywhere, check the public node endpoint and the page:

```bash
curl -fsS http://app.proofofchess.com:8645/v1/status
curl -fsS http://app.proofofchess.com:8646/v1/status
curl -fsSI https://app.proofofchess.com/ | head -1   # Caddy TLS + app
curl -fsSI https://proofofchess.com/ | head -1      # Caddy TLS + landing
```

The hash routes (`#/wallet`, `#/dex`, `#/bridge`) are client-side, so open them
in a browser; `curl` always returns the same document. `#/play` is a hidden,
unsupported legacy route and is not part of the health check.

Healthy after a deploy means:

- node `height` is at least 19 (the bootstrap chain);
- relay `matches` is at least 1, and its `epoch` follows the node (3 right after
  the bootstrap, 4 once the first post-bootstrap block settles);
- relay `/v1/status` reports a `witness` address, not `null`: a relay without a
  witness key signs no receipts, so no timeout can be claimed;
- each witness `/v1/status` reports `audited` matches with no `refusals` once a
  game has been flagged, and `quorum` 1 on testnet;
- `miner-1` through `miner-4` log an engine fingerprint (the Stockfish
  SHA-256), not an engine crash; `synthetic-miner-2` logs GNU Chess's binary hash;
- `drip` logs an occasional `dripped` line and `traffic` logs a `cycle N: ...`
  line every few minutes, including the extra-miner line
  (`miners: started ...; online: synthetic-miner-1, synthetic-miner-2`);
- when a game is decisive, the node log contains `mined height 20: 1 proof(s) ...`
  (draws produce no proof).

Those criteria describe a fresh deploy. Seats are **standing and bond-free**
(docs/design/NO_BOND.md §3): a miner is matchable once it has a registered key and
is not banned, and a clock witness counts toward quorum for as long as its record
exists. Nothing lapses, so there is nothing to renew. The `keeper` service is what
keeps a fresh or reset chain complete: every 30 seconds it reads each fixed seat's
account and, when the key is not registered (`/v1/accounts/ADDRESS` reports no
`public_key`, or `clock_witness: false` for a witness), it posts `register` /
`register_witness` -- fee only, no bond (`docker compose logs keeper` shows one
line per registration). The two `traffic` role seats register themselves when the
fleet starts them.

A slash does not lock a seat out on a schedule: an equivocating signer forfeits
its unvested coinbase, has its finality weight reset to zero and is excluded for
`ban_blocks`. A banned key is refused a registration, and the keeper reports the
refusal instead of retrying it. If a fixed seat's account cannot pay the
registration fee the keeper logs that too, and `/v1/status` reports
`witnesses: 0` until the seat is funded and registered (`sccp miner register`,
`sccp witness register`).

`deploy/check_testnet_stack.py` automates the first two checks. The deploy
workflow runs it inside the node container, then runs it a second time inside the
`traffic` container with `--fleet-only`, which waits for
`/stack/synthetic-fleet.json` to report both extra seats
(`--expect-seats 2 --expect-roles slow,gnuchess`). The generator's wallet
traffic is still watched rather than gated on: it paces itself in minutes.

For charts rather than raw JSON, `analysis/testnet_stats.ipynb` reads the same public
API: throughput and block intervals, the token distribution, the ten traffic wallets'
balances over time, and the wallet and miner graphs. It is read-only, caches its
snapshots under `analysis/cache/`, and is documented in
[`analysis/README.md`](../../analysis/README.md).

## Synthetic traffic

Two containers keep the chain busy, so a testnet nobody is watching still
exercises the paths a user takes:

- `drip` (`deploy/drip_testnet_traffic.py`) signs one faucet transfer whenever the
  pool is empty. An epoch is five blocks and the six-miner roster can supply up to
  twelve availability/reveal transactions, but a restarted miner or a slow reveal
  can leave a boundary without enough ledger work; the drip closes that gap.
- `traffic` (`deploy/synthetic_testnet_traffic.py`) is ordinary usage on top of
  that. It creates its whole pool of ten wallets on startup and funds them in the
  first cycle. Each later cycle picks a random 2-10 of them, tops up the ones that
  are short, waits for its grants to be mined, sends 1-10 transfers between the
  pool's wallets, then bridges an HTLC and exercises the DEX when the wallets hold
  what those paths need, and finally idles for 1-5 minutes. Both side paths are
  best-effort: a chain with no C960 holder logs a DEX skip rather than failing the
  cycle, and `--no-bridge` / `--no-dex` turn either off. `--bridge-coins` and
  `--dex-coins` size those transactions, while `--dex-asset` pins the variant a
  newly created pool pairs with ZQWX.

Because `drip` refills the pool as soon as it drains, the generator never waits for
an empty mempool: it tracks the txids it submitted and waits for those to leave.

```bash
docker compose logs -f traffic   # one "cycle N: ..." or "burst N: ..." line per phase
docker compose logs --tail=20 drip
```

The `traffic` line reports how each grant was paid (`faucet` or `key`). The public
faucet allows five grants per client per hour and one per address, and the
generator is one container IP, so a wide cycle spends that budget and signs the
rest with the published faucet key -- the bypass `sccp faucet send` already uses.
That line is expected, not an error; the endpoint is retried on the next cycle.

One more segment can appear on that same line, and it is on by default in
`docker-compose.yml`:

```
cycle 7: 6 wallets, funded 6 (2 faucet, 4 key), 5 transfers, 11 confirmed | bridge: locked 1.00000000 ZQWX and claimed htlc 1a2b3c4d5e6f | dex: swapped 1.00000000 ZQWX for 0.99003187 C960 in pool 693fa9c228d7 | miners: started synthetic-miner-1; online: synthetic-miner-1
```

- `| bridge: ...` is an HTLC lock plus either a claim (odd cycles, revealing the
  preimage) or a refund (even cycles, after the timelock). A cycle that cannot
  fund the lock reports the skip instead.
- `| dex: ...` is a pool creation or a swap/add/remove against an existing pool.
  The generator needs a variant asset to seed the first pool, so an early chain
  with no C960 reports `dex: skipped (...)` without failing the cycle.
- `| miners: ...` comes from `deploy/synthetic_miner_creation.py`. The generator
  keeps the two extra seats derived from published seeds under
  `/data/synthetic-miners`, with fixed roles rather than a churn
  (`--no-extra-miner-churn`): `synthetic-miner-1` is deliberately **slow**
  (36 s a move, no resignation) so a 10+0 game is really flagged and the
  timeout path runs on live evidence, and `synthetic-miner-2` plays **GNU Chess**
  (`--depth 5`) so the roster is not six copies of one engine. They are real
  `sccp miner run` children: they register, commit availability, play what the
  relay assigns and announce their proofs, and the generator funds them through
  the same faucet gateway as the wallets. A seat that exits is repaired at the
  start of the next cycle, and
  `/stack/synthetic-fleet.json` is rewritten with what is seated.
  Capacity is measured, not assumed: half a core and 256 MiB per miner, one core
  reserved for the node, relay and witnesses, so an `e2-standard-2` (2 vCPU, 8 GB)
  fits both seats. A host that
  cannot fit one logs
  `miners: no change; online: none (the host has ... leave room for 0)` and runs
  wallet traffic only; `--extra-miners 0` removes the seats entirely.

The deploy reads the same file. The workflow's "Verify the two extra seats" step
runs `check_testnet_stack.py` inside the traffic container and prints the report
as it changes:

```bash
docker compose exec -T traffic python /app/deploy/check_testnet_stack.py \
    --fleet /stack/synthetic-fleet.json --fleet-only \
    --expect-seats 2 --expect-roles slow,gnuchess --wait-seconds 1800
```

```text
waiting up to 1800s for 2 extra seat(s) (roles: slow, gnuchess) in /stack/synthetic-fleet.json
30s: seating, 0/2 seat(s) online (roles: none)
90s: online, 2/2 seat(s) online (roles: slow, gnuchess)
extra miners ready: 2 extra seat(s) online: ...
```

`phase` is `starting` before the first cycle, `seating` while the seats register,
`online` once they run and `starved` when the budget refused them (`failed`
carries what could not start, `updated` is when the file was written). A cause
waiting cannot clear -- a budget below two seats, or a missing engine binary --
ends the check at once instead of spending the whole wait, and a check that times
out while still `seating` is telling you the registrations never confirmed, which
is a chain problem and not a seat problem.

The loop cannot drain the faucet. Transfers run between the pool's own wallets, so
the coins circulate; the faucet is tapped only for new wallets (at most
`--max-wallets`, ten by default, at 10 coins each) and for fees (1,000 units per
transfer). Against the genesis faucet's 1,000,000 coins that is a rounding error,
and the generator reuses its wallets instead of minting new ones every cycle.
Because of that reuse, its addresses are derived from fixed seeds: nothing has to
be persisted, which is what makes it safe under `docker compose down -v`.

Keep it in the same Compose project as the chain. Unlike the explorer deploy -- a
separate workflow precisely because it must survive the chain being reset -- a
traffic generator that outlived `down -v` would send with nonces and balances that
no longer exist.

## Burst traffic

Every twelfth cycle (an hour or so at the default idle) `traffic` stops being a
trickle and fires a burst: it tops the pool up so each wallet can cover its
share, then queues 80 transfers over five waves, one second apart, and only then
waits for them to be mined. The point is a deep mempool across several blocks
and the ordering and eviction paths that a handful of transactions never reach.
The burst signs with the published operator key instead of the faucet endpoint:
those addresses already took their one public grant, and the endpoint would
refuse to fund them again. Ordinary cycles still try the faucet first.

The burst's line starts with `burst 12:` instead of `cycle 12:`. A burst that
cannot finish logs `burst after cycle 12: ...` on stderr; the ordinary cycle has
already completed and counted. The knobs are `--burst-every N` (`0` or
`--no-burst` disables it), `--burst-transfers`, `--burst-rounds`,
`--burst-interval-seconds`, `--burst-grant-coins` and
`--burst-min-balance-coins`. The stats notebook marks the burst windows and
groups consecutive minutes above `max(5, median + 6 * scaled MAD)` into one
window, so a burst reads as one event instead of five. The top-up needs the
operator key; without it the burst reports the failure instead of sending with
empty wallets.

## Restart and redeploy


A full redeploy intentionally wipes the chain and relay state. The bootstrap can
only start from height 0 (or verify an already-complete bootstrap chain):

```bash
docker compose down -v --remove-orphans
SCCP_IMAGE=ghcr.io/OWNER/REPO:testnet docker compose pull
SCCP_IMAGE=ghcr.io/OWNER/REPO:testnet docker compose up -d --no-build
```

If only one process is unhealthy, restart it without dropping volumes:

```bash
docker compose restart node
docker compose restart relay
docker compose restart miner-1
```

Restarting the node replays SQLite from the last snapshot. Restarting the relay
replays its JSON store. Do not delete `/stack/relay.json`: the bootstrap writes it
from the chain and the relay needs the matching beacon and roster.

Every container is capped in memory and processes (`mem_limit`/`pids_limit` on
the `x-sccp-service` anchor in `docker-compose.yml`, with larger caps for the
node and the relay). The caps are backstops for a runaway, not reservations, and
the anchor carries the reasoning; `tests/unit/test_deploy_compose.py` pins them
against the 256 MiB per-seat budget in [Synthetic traffic](#synthetic-traffic). A
container killed with status `137` is the cap doing its job — `docker compose
logs` for the service shows what it was doing when it reached it. `docker stats`
is the quickest read on how much room is left on the guest.

## The stack will not start

`docker compose up` reporting `container ... is unhealthy` with every other
service `not started` means the node exited before it bound the port: the
dependents are a symptom, not the fault. Read the node log first:

```bash
docker compose logs --tail=40 node
```

An immediate container `Error` and a log line like

```text
error: 'sccpt1q...' is not a valid testnet address
```

is a **stale address literal in the compose file**, not a chain problem. `node
run` validates `--miner-address` before it starts serving, so an address written
before an address-scheme change stops the whole stack. Deploy the compose file
from the same commit as the image (the deploy workflow uploads it) and reset:

```bash
docker compose down -v --remove-orphans
SCCP_IMAGE=ghcr.io/OWNER/REPO:testnet docker compose up -d --no-build
```

`tests/unit/test_deploy_compose.py` pins that literal to the address the `init`
service writes for stack miner-1, and `tests/unit/test_docs_addresses.py` parses
every address the guides quote, so this class of failure fails a test rather than
a deploy.

## Faucet

The public endpoint exists only on `testnet` and `devnet`. Defaults are:

| Limit | Default |
| --- | --- |
| Grant | 1,000 test coins |
| Maximum per request | 1,000 test coins |
| Same address cooldown | 3,600 seconds (one hour) |
| Client grants | 5 per 3,600-second window |

`GET /v1/faucet` returns the live policy. `POST /v1/faucet` takes
`{"address": "sccpt1...", "amount": 1000}` and returns the txid. A refused
address or client gets HTTP 429 with `Retry-After` in seconds. Invalid addresses
and out-of-range amounts get HTTP 400.

The limits are **in memory**. Restarting the node forgets every cooldown and
client history. That is acceptable for a valueless testnet; do not treat the
faucet as a security boundary. The published faucet key is also available to the
offline `sccp faucet send` command, so an operator can bypass the HTTP limits
when recovering a test wallet.

`--no-faucet` disables the endpoint on a node (it answers HTTP 404). Use it when a
deployment must not give away coins.

For a copy-paste walkthrough that creates a keyfile, calls the faucet and checks
the resulting balance, see
[`CREATE_A_TESTNET_WALLET.md`](../guides/CREATE_A_TESTNET_WALLET.md).

## Mining and the bootstrap window

`node run --mine --miner-address ADDRESS` starts a background settler. It does
not search for games, own a bond, or invent proofs: it takes an eligible proof
already announced to the mempool and builds the next block around it.

The flag that matters for a pre-built chain is:

```text
--mine-bootstrap / --no-mine-bootstrap
```

Bootstrap blocks may be empty up to `bootstrap_end_height` (height 19 on
testnet, 101 on mainnet -- mainnet's window reaches its first spendable coinbase,
because a chain with no premine cannot pay a fee before `coinbase_maturity`).
A node started on a fresh `--data-dir` can use the default
`--mine-bootstrap` to extend that window. A deployment that feeds the node a
pre-built bootstrap chain (this stack) must pass `--no-mine-bootstrap`; otherwise
the background miner can race the bootstrap and build a competing block at the
same height.

The other flag a deployment sets is the settler's pace:

```text
--mine-interval-seconds 30
```

A block's timestamp is the wall clock, and the difficulty schedule reads those
timestamps every `retarget_interval` blocks (heights 10, 20, 30 on testnet),
comparing their span with `target_block_seconds * (retarget_interval - 1)`. A
settler that builds a block on every poll makes a 30-second chain look
one-second fast, and the retarget answers by raising `wins_required` -- one block
then has to carry two verified wins by the same miner, which the roster cannot
supply in one epoch, so no chess proof settles at that difficulty. `30` is
testnet's `target_block_seconds`: one block per half minute keeps the retarget
window in its neutral band and `wins_required` at `1`. `GET /v1/difficulty` reports
values and the retarget history. The bootstrap script paces its synthesized
timestamps the same way.

After height 19 a block needs a proof, or exactly one transaction when it is a
proofless heartbeat block. The stack's miners commit and reveal availability
every epoch, so those transactions carry the chain forward even when a round ends
in a draw; without them (a miner started without `--nonce-secret-file`) only a
decisive game supplies work. The stack's `drip` service covers that gap: an epoch
is five blocks and the six-miner roster generates up to twelve transactions, so
`deploy/drip_testnet_traffic.py` submits one ordinary faucet transfer whenever the
pool is empty, and height keeps moving even when no proof does.

## Stuck chain or mempool

- **Height 19 after a fresh bootstrap, with the mempool filling up:** blocks pace
  on the chain's own timestamps, not on the wall clock alone. `node run --mine`
  builds the next block only once
  `clock() - tip_timestamp >= --mine-interval-seconds`, so a tip stamped *ahead*
  of the clock freezes the chain until real time catches up -- and nothing can
  confirm in that window: registrations, availability reveals and grants all wait
  in the pool. A bootstrap that walked forward from `now` produced exactly that
  gap (a full window, 9.5 minutes on testnet, which is what left a fresh deploy
  sitting at height 19 with its traffic bot's seats unregistered); the bootstrap
  now backdates its window to end at the wall clock. Compare `date +%s` with the
  tip's `timestamp` in `GET /v1/blocks?limit=1`: the difference is how long the
  wait still has to run. The same symptom appears if the host clock is stepped
  backwards (NTP) after a block was stamped.
- **No proof settles while relay games are active:** height can still creep on
  heartbeat blocks, so check the miners are running and their logs show moves.
  CPU-starved miners make slow progress; the clock is real even on testnet. Check
  each miner's log for `refused:` lines — the miner's own node bookkeeping now
  runs on a cadence (`--finality-interval-seconds`, default 15 s, for the node's
  epoch-boundary walk; `--chain-interval-seconds`, default 5 s, for the
  availability step, claim checks and proof retries) so a slow node no longer
  sets the poll period a sudden-death clock charges to the seat.
- **Height advances but every relay game is drawn:** draws earn nothing, so no
  proof arrives. The miners' availability/reveal transactions and the drip's
  transfer are the heartbeat that still produces blocks; if `GET /v1/mempool`
  stays empty, restart the miners with `--nonce-secret-file` (section 4.3 of
  [`RUN_A_TESTNET_MINER.md`](../setup/RUN_A_TESTNET_MINER.md)).
- **The tip stops mid-epoch with an empty mempool:** a block needs a proof or a
  transaction, and a proofless block takes exactly one transaction, so an epoch
  of `epoch_length` blocks needs that much ledger work to end. The six stack
  miners supply up to twelve items per epoch (availability plus reveal each), so
  one decisive game -- or a timeout claim, which is a transaction too -- carries
  the epoch; a roster of three or more miners is self-sustaining. The stack's `drip`
  service refills an empty pool with one ordinary transfer, so a pool that is
  empty *and* stays empty means the drip is not running (`docker compose logs -f
  drip`). `GET /v1/mempool` shows which proof ids and tx ids are still waiting,
  and the relay log shows rounds that never end.
- **No proof settles with `wins_required` above what the roster can win:** check
  `GET /v1/difficulty`. The chain was mined faster than `target_block_seconds`,
  the retarget raised `k` at an epoch boundary, and one block now has to carry `k`
  wins by the same miner at the same height. Blocks with transactions still
  advance (a heartbeat block needs no proof) but no proof can settle, so the
  stack has to be mined at the target pace: `--mine-interval-seconds 30`. `k`
  only moves at an epoch boundary and only outside the neutral band, so a chain
  that already raised it needs blocks averaging slower than 4/3 of the target to
  bring it back down; on a stack you control, `docker compose down -v` and a
  fresh bootstrap is quicker.
- **Every game in the epoch finished as a draw:** a draw has no winner, so it
  yields no proof and leaves the pool with only the roster's own transactions.
  Two engines of comparable strength draw long games, so give the miner
  `--resign-after-plies 60`: the side to move resigns, both seats co-sign a
  `resignation` result, and the winner's proof carries the epoch. Check with
  `GET /v1/matches`: `"termination": "draw"` on every session is the symptom,
  and `--resign-after-plies` on either miner is the fix.
- **The relay keeps matching epoch N while the node is on a later epoch:** start
  the relay with `--node http://<node>:8645`. It logs
  `relay moved to epoch N+1 with 6 matchable miner(s)` and swaps in the chain's
  beacon and roster; proofs for the old epoch are refused as
  `epoch ... is not matchable`.
- **A miner's proofs are all refused with "committed no availability":** that
  miner was not running two epochs earlier, so it has no commitment for this
  epoch. Availability is committed `availability_lead` epochs ahead; the miner
  rejoins the roster by itself one epoch after it starts committing. Its reveal
  for the epoch it cannot play is refused once and then skipped: the commitment
  it needs is mined in epoch `E - availability_lead`, so no later block can add
  one, and the pair is asked about again when the chain moves on. Expect one
  `epoch pipeline:` refusal per epoch until the roster catches up, not one every
  chain tick.
- **A transaction never confirms:** check `GET /v1/mempool` and the node log.
  The pool expires transactions after the network's TTL; resubmit after the
  expiry if the sender still has the nonce.

## Relay, beacon and drand

The testnet relay's beacon is derived from the on-chain availability reveals, not
from drand. A relay error such as `epoch 3 was never opened` means it was started
against a chain that has not run the bootstrap, or with a stale `relay.json`.
Rebuild it with:

```bash
python deploy/bootstrap_testnet_stack.py --stack /stack --node http://node:8645
```

The bootstrap is idempotent when the node is already past height 19: it rebuilds
the deterministic chain in memory, posts no duplicate blocks and keeps the
existing relay config, whose epoch 3 beacon belongs to the chain that is running.

A beacon that carries `drand_used = 1` is checked offline against quicknet's
pinned chain key by `sccp verify proof`; a failure reads `drand signature does
not verify against the pinned chain key`. No key is fetched at run time, so an
attestation can be rechecked without network access, and the same check runs on
a machine that never talked to drand. The chain still derives beacons from
reveals alone, so a beacon this node produces is not drand-attested.

## Clock witnesses and time forfeits

Three witnesses are registered in the bootstrap chain: the relay itself
(`witness-1`) and two independent services (`witness-2` on 8647, `witness-3` on
8648). All three are registered bond-free and record the same hybrid key files in
`/stack/keys/witness-*.key`/`.pub`.

```bash
docker compose logs -f relay witness-2 witness-3
curl -fsS http://127.0.0.1:8646/v1/status | jq '{witness, matches, open}'
# The independent witnesses publish no host port: they are evidence sources for
# the miners inside the compose network, not a public API.
docker compose exec -T witness-2 python -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8647/v1/status').read().decode())" | jq '{address, polls, matches, audited, refusals}'
docker compose exec -T witness-2 python -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8647/v1/matches').read().decode())" | jq '.[] | {status, flagged, audited, audit}'
```

What each piece does:

- the **relay** signs a receipt per accepted move and a flag receipt when a clock
  reaches zero (`--witness-key`). This is what makes a `timeout_claim` possible
  at all; without the key, receipts are unsigned and every claim is refused.
- the **two independent witnesses** (`witness-2` and `witness-3`, beside the
  relay's own witness key) poll the relay every two seconds, verify the relay's
  signature, re-run the protocol's clock arithmetic, and co-sign each receipt and
  the evidence checkpoint with their own keys. They serve the bundle at
  `GET /v1/matches/{match_id}/receipts`, so a miner can settle a timeout even if
  the relay cannot produce its own bundle. Their `audit` endpoint answers whether
  the bundle they signed verifies under the protocol's verifier.

Race and reporting:

- **the relay refuses to open a round** with a message like `epoch 12 has 0
  active clock witness(es) and needs 3; refusing to pair` on testnet (`needs 5`
  on mainnet). That is the pairing gate, not a bug: the requirement is
  `clock_witness_quorum` *plus the match's own two seats* -- both players are in
  the epoch's witness set and neither may witness its own match -- so a flag
  signed by fewer independent witnesses than `clock_witness_quorum` can never
  settle a `timeout_claim`, and the relay stops instead of producing unplayable
  games. `curl -fsS
  http://127.0.0.1:8645/v1/status | jq .witnesses` shows the count it is reading.
  Bring a witness back (`docker compose up -d witness-2 witness-3`), and the next
  poll opens the round by itself while its on-chain registration still exists.
  Registration is standing and bond-free (docs/design/NO_BOND.md §3): a witness
  counts toward quorum for as long as its record exists, so it never lapses and
  nothing needs renewing. The `keeper` service only re-posts a *missing*
  registration (a reset chain or a key that was never posted); check it first if
  `/v1/status` reports `witnesses: 0` (`docker compose ps keeper`, then `docker
  compose logs keeper`). Register a seat by hand with
  `sccp witness register --key ./stack/keys/witness-1.key` (fee only, no bond);
  registering a key that already holds a seat simply refreshes the record. Do not
  re-run the bootstrap against the running node: it posts no blocks. Never "fix"
  this on testnet or mainnet with `--allow-unwitnessed-rounds`; that flag is for a
  devnet, which runs no witness service at all. `/v1/accounts/{address}` reports
  `clock_witness: true` for a key that holds a seat, which is the quickest way to
  tell an unregistered seat from a stopped process.
- **a claim the chain refuses** means quorum was not met or a receipt did not
  verify: read the miner log for `the match was flagged but no witness has a
  complete bundle` (no witness polled the flag) or `evidence does not verify`
  on the witness itself.
- **`refusals` mentioning `unsigned`** means the relay was restarted without
  `--witness-key`. Fix the config; the witnesses keep auditing but their bundles
  are the only attestations.
- **`refusals` mentioning `no registered public key`** means a witness was given
  the wrong `--relay-witness-key-file`.

The deliberate time forfeit comes from the extra fleet: `synthetic-miner-1`
waits 36 seconds before every move, so a 10+0 clock runs out after sixteen of
its own moves, which puts the flag at ply 32 — two plies above the fifteen-move
floor a proof has to clear. Do not expect a flag before ten minutes after the
match starts. When it happens the opponent files a timeout claim and the node
settles it; check with:

```bash
docker compose logs --tail=50 traffic | grep -E 'claim|slow'
docker compose logs --tail=50 miner-1 miner-2 | grep -i timeout
curl -fsS http://127.0.0.1:8645/v1/status | jq '.mempool'
```

## Engine crashes

The miners use `/usr/games/stockfish` from the image. A crash normally appears as
`cannot start engine` or a `UCI` error in one miner's log. Restart that miner; if
it repeats, rebuild the image and confirm the binary runs:

```bash
docker compose exec -T miner-1 /usr/games/stockfish <<<'uci'
```

The engine fingerprint is part of the match certificate. Changing the image's
Stockfish version changes that fingerprint, so a redeploy must also rebuild the
bootstrap registration (the workflow's `down -v` does this). Do not mix images
between the bootstrap, the relay config and the miners.

## Reorgs

Reorgs are possible on a shared testnet but unusual on this single-node stack.
The node keeps orphaned blocks out of the main chain, rebases the mempool after a
reorg and rebroadcasts transactions and proofs from the discarded branch. If a
relay still references a match whose proof was orphaned, it will re-announce the
proof when the miner retries; no operator action is normally needed. The
restart, partition, reorg, disk-pressure and clock-skew drills are automated in
`tests/e2e/test_testnet_resilience.py`.
