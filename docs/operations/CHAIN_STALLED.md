# The chain is not producing proofs

> **Bond-free (current).** The witness-renewal deadlock this playbook was written
> for cannot recur: a clock witness needs no bond and does not expire, and clock
> witnessing is folded into the miner set (docs/design/NO_BOND.md). A
> `witnesses: 0` reading now means no miner has committed availability for the
> epoch, which the availability/reveal path — not a renewal transaction — fixes.

| | |
| --- | --- |
| Severity | SEV1 if it cannot recover on its own; SEV2 if a restart or a game settles it |
| Blast radius | settlement and every proof and transfer in the mempool; height moves only while some transaction keeps arriving |
| First move | is `witnesses` above zero, is the mempool empty, and is anyone actually finishing a game |

A proof-bearing block is minted by a decisive chess game, not by the clock. A
proofless heartbeat block is minted by exactly one transaction, and the drip keeps
one in the pool, so height can keep climbing while no game settles.
`--mine-interval-seconds 30` paces blocks so the difficulty retarget stays
neutral; it does not create proofs. Ten quiet minutes are normal between decisive
results, and a rising height is not evidence that matches are running. The
question is never "is the height moving right now", it is **"can this stack still
produce a proof, and if not, which of the four inputs is missing"**.

## How to tell

```bash
NODE=https://app.proofofchess.com
curl -fsS $NODE/v1/status | jq '{height, tip_hash, peers, witnesses, mempool}'
curl -fsS $NODE/v1/blocks | jq -r '.blocks[:8][] | "\(.height) \(.timestamp) \(.epoch) proofs=\(.proofs) txs=\(.transactions)"'
curl -fsS $NODE/v1/difficulty | jq '{wins_required, seal_bits, retarget_interval, retarget_enabled}'
curl -fsS $NODE/v1/games | jq -r '.games[:5][] | "\(.result) plies=\(.plies) epoch=\(.epoch) variant=\(.variant)"'
```

Call `/v1/status` twice a minute apart and compare `height` and `witnesses`. Then
read the block timestamps and proof counts: a steady 30-second cadence with every
recent block carrying `0` proofs and one transaction is the drip's heartbeat, not
chess activity. A flat height with an empty mempool means no block can be built at
all; a flat height with transactions waiting points at the node's builder or
mining configuration. If the intervals before a gap were trending up — 90 s,
200 s, 400 s — the stack is losing the ability to find a proof, and that is the
real symptom.

The four inputs a block needs, in the order they usually fail:

| Input | Where it shows |
| --- | --- |
| a game that ends decisively | `/v1/games` — every recent `result` is `draw`, or the rows have no `height` at all |
| a miner that announces the proof | `docker compose logs miner-1 miner-2 miner-3 miner-4` (or the matching `/data/synthetic-miners/logs` file) — a `proof` line at the end |
| a node that accepts it | node log: `mined height N: 1 proof(s)` when it lands, a rejection reason when it does not |
| a difficulty the roster can meet | `/v1/difficulty` — `wins_required` against how many games the seats win per epoch |

A seat that stops polling restarts itself. Every miner touches
`/tmp/sccp-miner-heartbeat` after each relay poll and its healthcheck fails after
five silent minutes, so `autoheal` restarts one whose loop stopped — a hung engine,
a request that never returned. The loop ticks whether or not the seat has a game,
so five quiet minutes is the seat, not the chain. A restart abandons that game: a
seat restarting on a cycle is crash-looping on something a restart cannot fix
(engine start-up, a rejected key, a full disk), so read
`docker compose logs miner-1` instead of waiting for it to settle.


## The cases, and how to tell them apart

**1. Nobody is finishing a game.** The relay shows matches in progress and
`plies` climbing, but nothing ends. Chess960 and standard seats share the host;
look for a crashed engine, a seat that was never registered, or a clock that
cannot flag:

```bash
ssh sccp@proofofchess.com 'cd /opt/sccp-testnet && docker compose logs --tail=80 --no-color miner-1 miner-3 | grep -iE "engine|error|resign|flag|timeout"'
ssh sccp@proofofchess.com "curl -fsS http://127.0.0.1:8646/v1/matches | jq -r '.[] | \"\\(.status) \\(.san_moves | length) plies\"'"
```


The deliberate time forfeit in the traffic fleet takes about twenty minutes of play
by design (`synthetic-miner-1` waits 36 s per move, so its 20+0 clock is gone
after roughly thirty-three of its own moves, near ply 66 — the forty-ply floor
is why the clock is twenty minutes and not ten); a forfeit that never arrives means the
witness quorum is not signing, so no timeout claim can be made. The relay must
report a `witness` address, not `null` — a relay without one signs no receipts
and no timeout can ever be claimed. If the four fixed witness seats are missing,
`/v1/status` reports `witnesses: 0`, the seats are absent from the epoch roster,
and the relay opens no rounds, so no game or proof can settle. Height still creeps
forward on the drip's one-transaction heartbeat blocks, which is why a rising
height is not evidence that matches are running. Seats are standing and bond-free
(docs/design/NO_BOND.md §3), so they do not lapse; if `/v1/status` reports no
witnesses the seat is *unregistered* (a reset
chain or a key that was never posted), which is a keeper problem first:
`docker compose ps keeper`, then `docker compose logs keeper`. The chain accepts a
registration from outside the stack too: `sccp miner register --engine ...` and
`sccp witness register --key /stack/keys/witness-N.key`, each fee-only. Run those
against the node's data directory before resetting, and treat `docker compose down
-v` plus a fresh deploy as the last resort rather than the fix (see
[`RUNBOOK.md`](RUNBOOK.md)).

**2. Games end, but as draws.** Draws produce no proof, by consensus. If the
seats are too weak or too evenly matched, `--nodes-per-move 5000` at 60 plies of
resign tolerance can draw a run of games, so no proof settles for an hour; the
drip's heartbeat blocks still advance height.
This is the one case where the remedy is a parameter, not a repair: raise the
search or lower `--resign-after-plies` so games resolve, and treat it as a
capacity change rather than an incident.

**3. Proofs are announced and rejected.** The node log carries the reason, and the
reason is the diagnosis:

| Log line | Means |
| --- | --- |
| `stale` / `superseded` | the miner announced after another proof settled the block; harmless, and it retries |
| `not registered` / `bond` | the seat's key in `stack` no longer matches the registration the chain holds (a registration is standing and never expires, docs/design/NO_BOND.md §3), so re-register the key; the `bond` token is only the vestigial zero bond field |
| `bad signature` / `invalid` | the miner and the relay disagree on the certificate — usually a mixed image |
| nothing at all | the node is not mining: check it was started with `--mine` |

```bash
ssh sccp@proofofchess.com 'cd /opt/sccp-testnet && docker compose logs --tail=200 --no-color node | grep -iE "reject|invalid|stale|bond|registered"'
```

**4. The node is not mining.** `docker compose ps` says `Up`, the API answers, the
faucet pays, and no block is ever proposed because the process has no `--mine`
flag. This happens after someone runs `sccp node run` by hand to "check
something". Compare the running command to the compose file:

```bash
ssh sccp@proofofchess.com 'cd /opt/sccp-testnet && docker compose config node | sed -n "/command:/,/environment:/p"'
docker inspect sccp-testnet-node-1 --format '{{json .Config.Cmd}}'
```

**5. The difficulty outran the roster.** The retarget reads block timestamps,
which are wall clocks. Blocks produced faster than `target_block_seconds` make the
chain look fast, the retarget raises `wins_required`, and once it is above what
the six seats can win per epoch, a proof cannot settle. The heartbeat keeps height
and epochs moving, so the tip looks alive while no game reaches the chain; the
difficulty document shows a `wins_required` no roster could meet.
`--mine-interval-seconds 30` exists to keep this neutral; a hand-run node without
it is the usual way in.

The remedy is the *pacing*, not the difficulty: restart the node with the compose
flags. Editing the stored difficulty or `wins_required` is a consensus change on a
running network, and every other node will reject the result.

**6. The clock moved.** A large NTP correction rewrites the next block's
timestamp; intervals go negative or enormous and the retarget misfires. Nothing in
the store is wrong, and a restart does not help:

```bash
ssh sccp@proofofchess.com 'timedatectl; chronyc tracking 2>/dev/null | head -5'
```

Let the schedule window re-target with a correct clock; note it in the incident log
so the odd interval is explained later.

## Two tips: is it a fork or two chains?

A stall is sometimes reported as "the other node disagrees with the primary", and
the answer is decided by one comparison, in this order. Set `NODE` to the primary
and `OTHER` to the other node's base URL:

```bash
NODE=https://app.proofofchess.com
OTHER=https://other-node.example
curl -fsS "$NODE/v1/blocks/0" | jq -r '.hash'
curl -fsS "$OTHER/v1/blocks/0" | jq -r '.hash'
curl -fsS "$NODE/v1/blocks/1" | jq -r '.hash'
curl -fsS "$OTHER/v1/blocks/1" | jq -r '.hash'
```

- **Genesis differs** → `OTHER` is on another chain. It is not a fork; a node
  verifies the genesis before adopting a peer's blocks, so this means it was
  pointed at a different primary or kept data across a primary reset that changed
  the genesis. Stop using it and rebuild it from the primary.
- **Genesis equal, block 1 differs** → the primary was reset (the deploy workflow
  bootstraps a fresh chain) and `OTHER` still holds the old one. It is stale, not
  forkable; rebuild it from the primary.
- **Genesis and block 1 equal, tips differ** → `OTHER` is simply behind by up to
  one poll. Nothing to do. A divergence *above* block 1 with the same genesis is a
  real fork, and on a single-miner network it means two nodes were both mining:
  find the second `--mine` process before anything else.

```bash
curl -fsS "$NODE/v1/status" | jq -r .tip_hash
curl -fsS "$OTHER/v1/status" | jq -r .tip_hash
```

## Prove the store is not the problem

Before blaming the roster, replay the chain. `sccp chain verify` re-validates every
stored block through full consensus and reports the tip; it is the one check that
separates "the block store is unsound" from "the stack cannot find a proof".

```bash
ssh sccp@proofofchess.com 'cd /opt/sccp-testnet && docker compose exec -T node \
  sccp --network testnet --data-dir /data chain info'
ssh sccp@proofofchess.com 'cd /opt/sccp-testnet && docker compose exec -T node \
  sccp --network testnet --data-dir /data chain verify'
```

`info` prints height, tip, genesis and the current difficulty target; `verify`
exits non-zero on the first block that no longer validates, which is
[`DATA_LOSS.md`](DATA_LOSS.md) territory, not this page.

## Verifying a recovery

One block is not a recovery — the pacing is 30 s, the next game may take minutes,
and a heartbeat block carries no proof. Watch for a block with `.proofs > 0`, then
confirm the invariants:

```bash
NODE=https://app.proofofchess.com
curl -fsS $NODE/v1/status | jq '{height, tip_hash}'
curl -fsS "$NODE/v1/blocks?limit=20" | jq -r '.blocks[] | select(.proofs > 0) | "\(.height) proofs=\(.proofs)"'
ssh sccp@proofofchess.com 'cd /opt/sccp-testnet && docker compose logs --since=15m --no-color node | grep "mined height"'
EPOCH=$(curl -fsS $NODE/v1/blocks | jq -r '.blocks[0].epoch')
curl -fsS "$NODE/v1/epochs/$EPOCH" | jq
```

The web app's blocks page is the same data through nginx, so a page that still
shows the old height with a moving API is a proxy cache, not a chain.

## What makes it worse

- `docker compose down -v` "to get mining going": that is a chain reset, and it
  destroys `stack` too. Every seat loses its registration and every reader's history is
  gone.
- lowering `wins_required` or the target in the store to unstick an epoch — the
  next honest node rejects the chain from that block on;
- starting a second `--mine` process on another host with a copied key: two
  signers for one seat is equivocation, and the network cannot tell it from an
  attack;
- restarting the relay in the middle of a claimed timeout. The claim is a signed
  receipt; a relay restart does not lose it, but the witnesses' bundles are what
  settle it, and confusing the two sends you looking in the wrong log.

## Prevention

The generator that produces proofs is a chess engine, so the health of the stack
is a roster property. What makes a stall less likely and shorter:

- the external check from [`README.md`](README.md#detection), which fails when
  `height` has not moved in the minute it watches. That catches a node that has
  stopped mining, but not a heartbeat-only chain: the drip keeps a transaction in
  the pool and height moving;
- an alert when `/v1/blocks?limit=120` shows no block with `.proofs > 0`: at the
  30-second cadence that is an hour without a settled game, and it catches the
  expired roster or witness registration that the height check cannot see;
- an alert if `/v1/status`'s `mempool.proofs` stays above zero for the same window:
  that is the signature of proofs being rejected rather than not produced, and it
  is the case that never recovers on its own;

- keeping `--mine-interval-seconds` equal to the network's `target_block_seconds`
  in every run of the node, hand-run ones included.

