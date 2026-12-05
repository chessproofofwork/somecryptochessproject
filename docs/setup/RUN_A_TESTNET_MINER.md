# Run a testnet miner

A miner is a wallet plus a UCI chess engine plus a process that polls the
matchmaking relay, plays the games the relay assigns, co-signs the result and
announces the win proof to a node. The engine is the work: a miner that cannot
win games cannot produce blocks.

There are three ways to see a miner run:

| Path | Command | What it proves |
| --- | --- | --- |
| In-process demo | `sccp devnet up --miners 4 --blocks 10 --engines mock` | The whole loop (pairing, play, proofs, blocks) in one process. |
| Hosted-style stack | `docker compose up --build` | Funded/registered miners, real engines, SQLite, and proof settlement. |
| Relay + miner processes | `sccp matchmaker run` and `sccp miner run` | The real multi-process wiring, over HTTP, with real clocks. |

> **Status.** Relay play, engine mining, win-proof construction, faucet funding
> and on-chain proof settlement work today. [`deploy/README.md`](../../deploy/README.md)
> runs the whole loop with four fixed Stockfish seats plus two traffic-owned role
> seats, and [`RUNBOOK.md`](../operations/RUNBOOK.md) covers operating it. Use
> `sccp devnet up` for the fast in-process demo, and the relay flow below for a
> miner you run yourself.
>
> The current public node is at
> `http://app.proofofchess.com:8645`. Its relay is exposed on
> `8646`, but the deployed six-miner stack is a demonstration, not a shared
> mining pool; run your own relay while developing a miner.

---

## 1. What the miner does

1. **Registers** on chain: locks a bond and publishes an engine label
   (`miner register`).
2. **Commits availability** for a future epoch with a secret nonce
   (`miner availability`), then **reveals** the nonce one epoch later
   (`miner reveal`) so the epoch beacon can be derived.
3. **Polls the relay** for its assigned matches, joins its seat, plays with the
   engine under a real **10+0** clock, and signs its moves.
4. **Co-signs the result** and turns the relay transcript into a `WinProof`.
5. **Announces the proof** to a node (`--node`), plus a bonded `timeout_claim`
   when it won on the clock and the relay's receipts are signed by a witness it
   trusts. Claim submission is on by default: the miner signs the claim as a
   transaction, sends it to the node, and queues the matching `time_forfeit`
   proof until the claim's dispute window closes and it can finalise.

The relay does not trust the miner's clock reports: its own monotonic clock is
authoritative and every accepted move gets a signed receipt.

---

## 2. Prepare

The install is in [`INSTALL.md`](../guides/INSTALL.md#install); this page assumes
`sccp` is already on your `PATH`. A real engine also needs a binary (section
4.4); the `mock` profile needs none. Always pass `--network` to `miner run`:
without it the CLI falls back to `testnet`, not to the keyfile's network.

---

## 3. Sanity check: one command, no setup

```bash
sccp devnet up --miners 4 --blocks 10 --engines mock
```

A smaller run (`--miners 2 --blocks 4`) prints:

```text
devnet up: height 4 after 1.3s
tip: 3f423dba...
genesis: e10f1b50...
epochs: 3; 3 matches; 1 proofs mined
  sccpt1q9ejahp48496x4zw7d6qsj020kq3l9tly9tgt5el4km824nnjpzmwddqavq 99.99990000
  sccpt1q8c97qs6ehcm6c6aw6pwlqjt9jlmqgdjxfsvq4vu7k6jsysfkwme79lm4gn 99.99990000
```

This runs a complete network in process: it funds and registers the miners,
commits and reveals availability, pairs them by beacon, plays mock games, mines
the proofs and reports balances. It writes nothing to `--data-dir`; it is a
deterministic demonstration, not a chain you can query afterwards. If this
command fails, fix the install before starting real miner processes.

### The same bootstrap, with you playing on it

To keep the chain, and to play one of its epochs yourself against testnet
parameters:

```bash
python scripts/play_miner.py --on-chain --network testnet --color auto
```

This bootstraps the same testnet chain `deploy/bootstrap_testnet_stack.py`
publishes — a scripted block per height, tip at 19, epochs 3 and 4 able to pair
— without a node, Docker or a relay process. It then seats you in epoch 3
against a mock engine, plays the game, and mines the proof into block 20, the
block that opens epoch 4. `--games 3` keeps going: each game takes the epoch the
last proof opened, at blocks 25 and 30.

That is the closest you can get to the deployed flow without deploying it: the
same blocks, the same transactions, the same proof, only the node's HTTP API and
a real engine are missing.
[`PLAY_AND_EXPORT.md`](../guides/PLAY_AND_EXPORT.md#the-same-game-on-testnet-parameters)
has the exact heights and why a game costs five blocks.

---

## 4. Run a relay and miners (works today)

This is the same fixed-seat wiring as `docker compose up`, without Docker; the
Compose traffic container adds the two role seats separately (see
[`deploy/README.md`](../../deploy/README.md)).

### 4.1 Create a local stack

```bash
python deploy/init_testnet_stack.py --out ./stack
```

```text
stack for testnet in stack
  miner-1: sccpt1q87tje7...
  miner-2: sccpt1q9l8ptm...
  miner-3: sccpt1q8samj3...
  miner-4: sccpt1qychc3g...
  witness-1: sccpt1qxhs30d...
  witness-2: sccpt1qxd9tmj...
  witness-3: sccpt1qyhm6zx...
```

It writes:

| Path | Contents |
| --- | --- |
| `stack/keys/miner-1..4.key` | Four encrypted keyfiles, derived from fixed, published seeds: two standard-chess seats and two Chess960 seats. |
| `stack/keys/witness-1..3.key` and `.pub` | Three clock-witness keyfiles. Witness 1 is the relay's own signing key; witnesses 2 and 3 are independent auditors. The `.pub` file holds the hybrid public key that miners and other witnesses verify against. |
| `stack/keys/miner-1..4.nonce` | The availability secret each miner uses to commit and reveal for itself every epoch. |
| `stack/passphrase` | The published stack passphrase, mode `0600`. |
| `stack/stack.json` | Addresses, keyfile paths, witness public-key paths, endpoints and availability nonce secrets. |

These keys and that passphrase are **public on purpose**. Testnet coins have no
value. Never reuse them on another network.

Two roster entries of the same variant are the minimum for a match, so the two
standard seats pair with each other and the two Chess960 seats pair with each
other. The bootstrap writes `stack/relay.json` after it has funded/registered all
four fixed miners for their variants, registered the three clock witnesses and
opened a matchable epoch; on a node that is already bootstrapped it leaves the
existing file alone (a second build has different beacons, so overwriting it
would point the relay at a chain that does not exist).

A fresh testnet has no proofs to mine, so start a local node and run the
deterministic bootstrap once:

```bash
sccp --data-dir ./data node run --network testnet --port 8645 &
python deploy/bootstrap_testnet_stack.py \
    --stack ./stack \
    --node http://127.0.0.1:8645 \
    --engine-path /path/to/stockfish
```

The bootstrap writes 19 blocks (`height 19`) and `stack/relay.json` for epoch 3.
It funds each miner with 100 test coins, registers a 10-coin bond and commits
availability for three games. It also funds the three clock witnesses, registers
each with its 1-coin bond, and records their endpoints in `relay.json`; witness 1
is the relay's own signing identity and witnesses 2 and 3 are the independent
auditors. `--dry-run` builds the same chain in memory without touching the node.

### 4.2 Start the relay

```bash
sccp matchmaker run \
    --network testnet \
    --config ./stack/relay.json \
    --store ./stack/relay-state.json \
    --node http://127.0.0.1:8645 \
    --witness-key ./stack/keys/witness-1.key \
    --host 127.0.0.1 \
    --port 8646
```

```text
matchmaker on 127.0.0.1:8646 for testnet epoch 3 (2 matches, round 0, witness sccpt1qxhs30d...)
```

- `--store` persists sessions and reputation across a relay restart.
- `--node URL` makes the relay follow the chain. `relay.json` pins epoch 3, and
  once the chain opens epoch 4 the relay swaps in that epoch's beacon and roster
  (`relay moved to epoch 4 with 4 matchable miner(s)`), so matches keep
  referencing an epoch whose proofs the node still accepts. `--node-poll-seconds`
  sets how often (default 2 s) the relay asks for the tip height. Without
  `--node` the relay stays on the epoch in the config file.
- For open admission, drop the config roster and start the relay from the chain's
  current matchable epoch:

  ```bash
  sccp --passphrase-file ./stack/passphrase matchmaker run \
      --network testnet \
      --roster-source chain \
      --store ./stack/relay-state.json \
      --node http://127.0.0.1:8645 \
      --witness-key ./stack/keys/witness-1.key \
      --host 127.0.0.1 \
      --port 8646
  ```

  The relay reads `GET /v1/status` and `GET /v1/epochs/{e}` and admits every
  registered miner with an engine fingerprint and positive quota. No
  `relay.json` is read for the roster; a config file is optional and supplies
  only policy such as `round_seconds` or `timeout_seconds`. A miner that
  registers and covers an epoch with availability joins in that epoch without a
  relay edit or restart.
- `relay.json` opens a fresh round every 60 seconds. `--round-seconds 900`
  overrides that interval (15 minutes); without a configured interval only the
  round named in `relay.json` (or `--round N`) is opened.
- The relay also refuses to open a round while the epoch's clock witnesses are
  below `clock_witness_quorum` (1 on testnet, 3 on mainnet): it reads `witnesses` from
  `GET /v1/status` on every `--node` poll, and a match played short of the
  quorum could never settle a flag on chain. `sccp node status` shows the same
  number, and `sccp witness run` shows an independent witness going live. Pairing
  resumes on its own when coverage returns while the bootstrap registrations still
  cover the epoch; after `registration_epochs` no round opens until the stack is
  reset (section 5.1). `--allow-unwitnessed-rounds` turns the gate off (devnet
  only, where no witness service runs).
- `--witness-key ./stack/keys/witness-1.key` signs the clock receipts with the
  stack's first witness. Pass the same `--passphrase-file ./stack/passphrase` if
  you do not want the prompt. Without a witness key, receipts carry no signatures
  and cannot settle a timeout on chain. A claim only settles against a witness
  that is registered and bonded on chain; the bootstrap registered witness 1, so
  the stack is ready. A witness you create yourself needs its own seat
  (PROTOCOL section 10.2): `sccp witness register --key ./my-witness.key` locks
  the network's `clock_witness_bond`, and running it again before the seat's
  `registration_epochs` run out renews the seat without a second bond. A witness
  that stops witnessing releases the bond with `sccp witness unregister` (which
  starts `unbond_delay`) and `sccp witness withdraw` (which pays it back once the
  delay has passed).

Leave the relay running.

### 4.3 Start the miners

In one terminal per miner:

```bash
sccp --passphrase-file ./stack/passphrase miner run \
    --network testnet \
    --key ./stack/keys/miner-1.key \
    --nonce-secret-file ./stack/keys/miner-1.nonce \
    --engine-profile stockfish-19 \
    --engine-path ./bin/stockfish-macos-universal \
    --nodes-per-move 5000 \
    --relay http://127.0.0.1:8646 \
    --node http://127.0.0.1:8645 \
    --relay-witness-key-file ./stack/keys/witness-1.pub
```

The first line names the identity and the engine fingerprint:

```text
miner sccpt1q87tje79rytrvlasq2g4g86c09yzalk3g4hlepzkz7p95hdlemdxgwqrd9g on testnet polling http://127.0.0.1:8646 with 8eed61129d1493c5...
```

Start `miner-2` the same way with its own keyfile and nonce. `miner-3` and
`miner-4` play the Chess960 pair and also need `--variant token-0960`; the two
standard seats and the two Chess960 seats meet only inside their own variant, so
these four seats produce two matches per round. The Compose stack's two standard
role seats join the pool once they are matchable, so a fully seated hosted round
opens a second standard game as well. A match needs both seats, so a lone
miner joins and waits; two miners that the beacon paired play. Use the same
`--engine-path` the bootstrap registered, otherwise the relay refuses the
certificate. Progress looks like this:

```text
stopped after 30 polls (6.22s): 1 joins, 32 moves, 0 results, 0 proofs, 0 timeout claims (0 submitted), 0 resignations
```

When a game ends decisively, the winner announces its proof to `--node`; a node
started with `--mine --miner-address ADDRESS --no-mine-bootstrap` then settles it
in the next block. A draw produces no proof.

`--nonce-secret-file` (or `--nonce-secret HEX`) keeps the miner on the roster
without any further help from the bootstrap. Availability is committed two
epochs ahead and revealed one epoch ahead, so a miner that never commits
availability is dropped from the roster and its epoch stops being matchable --
a small testnet can keep producing heartbeat blocks while no game can be paired
once the bootstrap's own reveals run out. With the secret, the miner submits its
own `availability` and `reveal` transactions each epoch (the JSON summary lists
them under `pipeline`) and the chain keeps finding proofs. It needs `--node`;
without one the flags are ignored with a warning.
`deploy/init_testnet_stack.py` writes `<name>.nonce` next to each
keyfile and `stack.json` records the same value, so
`--nonce-secret-file ./stack/keys/miner-2.nonce` is enough for the second miner.

**Timeout claims are submitted automatically.** When this miner wins on time, it
signs a `timeout_claim` transaction and sends it to `--node` with the next free
nonce (shared with availability/reveal, so the transactions cannot collide). The
claim spends the network's `min_timeout_bond` from the miner's spendable balance
and needs at least one trusted `--relay-witness-key`; without a trusted witness
the miner refuses the flag locally instead of signing an unverifiable claim.
Once the node reports the claim in a block, the miner builds the matching
`time_forfeit` proof and re-announces it until the dispute window has passed and
the claim finalises. Claims left in the mempool are re-checked and, if the node
dropped them, rebuilt with a fresh nonce.

Submission is the default whenever `--node` is set. Turn it off for an
observation-only miner:

```bash
# submit claims to the node (default; shown explicitly)
sccp --passphrase-file ./stack/passphrase miner run \
    --network testnet \
    --key ./stack/keys/miner-1.key \
    --nonce-secret-file ./stack/keys/miner-1.nonce \
    --engine-profile stockfish-19 \
    --engine-path ./bin/stockfish-macos-universal \
    --relay http://127.0.0.1:8646 \
    --node http://127.0.0.1:8645 \
    --relay-witness-key <witness-public-key-hex> \
    --submit-timeout-claims

# keep the locally verified claim in memory and never spend the bond
sccp --passphrase-file ./stack/passphrase miner run \
    --network testnet \
    --key ./stack/keys/miner-1.key \
    --relay http://127.0.0.1:8646 \
    --node http://127.0.0.1:8645 \
    --relay-witness-key <witness-public-key-hex> \
    --no-submit-timeout-claims
```

The summary counts both the claims built and the claims actually submitted, and
prints each submitted txid:

```text
stopped after 240 polls (120.0s): 1 joins, 32 moves, 0 results, 0 proofs,
1 timeout claims (1 submitted), 0 resignations
  timeout claim 49e2b5...: txid 7b20...
```

Use the txid to follow the claim:

```bash
curl -s http://127.0.0.1:8645/v1/transactions/<txid>
sccp --data-dir ./data chain account <claimant-address> --network testnet
```

`--json` reports the same records under `claims` (match ids) and
`claim_transactions` (`match_id`, `nonce`, `txid`, `included`). A claim is only
finalised by the proof the miner queues after the claim is mined; if you stop
the miner in that interval, restart it while the relay still serves the flagged
match so it can rebuild the claim and proof.

Stop a miner with `Ctrl-C`; it closes the engine and prints the summary. Useful
options while testing:

| Option | Meaning |
| --- | --- |
| `--iterations N` | Stop after N relay polls instead of running until interrupted. |
| `--poll-seconds 1.0` | Wait between polls (must be positive). |
| `--heartbeat-file PATH` | Touch this file after every poll, so a healthcheck can tell a wedged miner from a quiet one (the testnet stack's miners all use it). |
| `--max-games-per-epoch N` | Availability quota this miner offers (default: the round count). |
| `--nonce-secret HEX` | Availability secret; the miner commits and reveals by itself each epoch. |
| `--nonce-secret-file PATH` | Read that secret from a file instead of the command line. |
| `--json` | Print one JSON summary instead of human lines; refusals appear under `refusals`. |
| `--node URL` | Announce win proofs and submit timeout claims to a node (section 6). |
| `--submit-timeout-claims/--no-submit-timeout-claims` | Sign and submit a bonded claim when this miner wins on time (default: on; needs `--node` and a trusted witness key). |
| `--relay-witness-key HEX` | Trust a relay clock witness, so a flag can become a timeout claim. Repeatable. |

Without `--iterations`, the process runs until you interrupt it. It never exits
because a game was lost: it keeps polling for the next assignment.

If a miner refuses to act, the reason is printed (deduplicated) at the end:

```text
  refused: relay unavailable: cannot reach http://127.0.0.1:8646/v1/matches: [Errno 61] Connection refused
```

Fix the relay or the `--relay` URL; the miner does not silently retry with
different settings.

### 4.4 Use a real engine

Download a pinned Stockfish build (the script verifies the archive SHA-256):

```bash
python scripts/fetch_engine.py --list
python scripts/fetch_engine.py --engine stockfish-19 --dest ./bin
```

Run the miner with the matching profile and the binary:

```bash
sccp --passphrase-file ./stack/passphrase miner run \
    --network testnet \
    --key ./stack/keys/miner-1.key \
    --engine-profile stockfish-19 \
    --engine-path ./bin/stockfish-macos-universal \
    --relay http://127.0.0.1:8646 \
    --nodes-per-move 50000
```

- `--engine-profile` is one of `stockfish-19`, `stockfish-18` or `mock`. A real
  profile refuses to guess a binary: it needs `--engine-path`.
- `--nodes-per-move` is the search limit per move; the default comes from the
  network parameters (`50_000` on testnet, `250_000` on mainnet).
- `--depth N` uses a fixed depth instead of a node limit.
- `--resign-after-plies N` resigns on your own turn once a game reaches `N`
  plies. Off by default. Two engines of comparable strength shuffle into a
  draw, and a draw has no winner, so it yields no proof: the epoch then has
  only the availability/reveal transactions to settle. A resignation is a
  consensus-valid decisive result both seats co-sign, so the winner can prove
  it like any other game. The stack's miners pass `60`.
- The fingerprint in the first line is the SHA-256 of the binary you passed. The
  relay records an engine label from its roster in the match certificate; a
  verifier sees both, so publish an honest label.

`fetch_engine.py` writes a platform-specific file name into `./bin` (for example
`stockfish-macos-universal` on macOS, `stockfish-linux-x86-64-universal` on
Linux, `stockfish-windows-x86-64-universal.exe` on Windows). Check `ls ./bin`
and pass that exact path.

The mock profile is deterministic and fast; it is for wiring, not for earning.
A real engine needs a working UCI binary for your platform.

### 4.5 Add your own key to the roster

With `--roster-source chain`, the relay has no address allow-list: a funded,
registered miner that commits and reveals availability is admitted when its
availability epoch opens. There is no `relay.json` edit and no relay restart.

```bash
# 1. Create the miner key and fund it from the testnet faucet.
sccp --passphrase-file alice.passphrase wallet new --network testnet --out alice.key
sccp --network testnet faucet send --node http://127.0.0.1:8645 \
    --to <alice-address> --amount 20

# 2. Register and lock the testnet bond. The engine string is the label the
#    certificate will carry; miner run prints the binary's real fingerprint.
sccp --data-dir ./data --passphrase-file alice.passphrase miner register \
    --network testnet --key alice.key \
    --bond 10 --engine stockfish-19 \
    --node http://127.0.0.1:8645

# 3. Give the miner one persistent availability secret, then run it. The
#    pipeline commits availability two epochs ahead and reveals one ahead.
openssl rand -hex 32 > alice.nonce && chmod 600 alice.nonce
sccp --data-dir ./data --passphrase-file alice.passphrase miner run \
    --network testnet --key alice.key --nonce-secret-file alice.nonce \
    --engine-profile stockfish-19 --engine-path ./bin/stockfish-macos-universal \
    --relay http://127.0.0.1:8646 --node http://127.0.0.1:8645 \
    --relay-witness-key-file ./stack/keys/witness-1.pub
```

The miner appears in `GET /v1/epochs/{e}` for the epoch its availability covers,
and the relay admits it on its next poll of that epoch. No operator action is
needed. `miner run` keeps refreshing availability every epoch, so the miner stays
on later rosters as long as the registration bond covers them.

A static `relay.json` is still supported for a curated venue. In that mode the
steps above are not enough: add the address, public key and engine label to the
file and restart the relay, and use a fresh store if the old store already holds
round 0 for that epoch. The public testnet uses chain mode; prefer it.

The `engine` value is a printable label recorded in the certificate; the real
fingerprint of your binary is what `miner run` prints. Using the printed value
keeps the two consistent.

### 4.6 Run an independent clock witness

The relay signs the receipts it issues when started with `--witness-key`, but it
is still a single process: if it is down, or its own bundle is unavailable, a
miner has no evidence to settle a flag. `sccp witness run` is the second pair of
eyes. It polls the relay read-only, re-runs the protocol's clock arithmetic,
co-signs every receipt and the flag checkpoint, and serves its own copy of the
bundle on `GET /v1/matches/{match_id}/receipts`.

The stack already has two independent witnesses registered on chain
(`witness-2` and `witness-3`). Start one beside the relay:

```bash
sccp --passphrase-file ./stack/passphrase witness run \
    --network testnet \
    --key ./stack/keys/witness-2.key \
    --relay http://127.0.0.1:8646 \
    --node http://127.0.0.1:8645 \
    --relay-witness-key-file ./stack/keys/witness-1.pub \
    --host 127.0.0.1 \
    --port 8647
```

```text
witness sccpt1qxd9tmj... on testnet watching http://127.0.0.1:8646 (1 trusted key(s), quorum 1)
signed receipts for <match-id>
```

- `--relay-witness-key-file` names the keys whose signatures the witness checks
  before adding its own. Here it is the relay's witness key, `witness-1.pub`.
  Without it the witness still signs what it sees, but it cannot distinguish a
  correctly signed relay receipt from an unsigned one.
- `--node` teaches the witness the node's custom-token registry, which it needs
  to verify Chess960 clocks. Without it only the built-in variants are known.
- `--host` and `--port` choose where its bundle is served (default
  `127.0.0.1:8647`); `--poll-seconds` sets the relay poll interval.
- It writes nothing to the chain. The bootstrap already registered this key with
  a 1-coin bond; a witness you create yourself needs its own seat, which is
  `sccp witness register --key ./stack/keys/witness-1.key`. That seat lasts
  `registration_epochs` and the bootstrap does not renew it, so run the same
  command before the window closes -- or let the stack's `keeper` service do it,
  which is what the deployed stack runs -- because the chain carries the bond the
  seat already holds and only moves `until_epoch`, which is what keeps the relay's
  `clock_witness_quorum` satisfied. To stop witnessing and take the bond back,
  `sccp witness unregister --key ...` starts `unbond_delay` and
  `sccp witness withdraw --key ...` pays it out once the delay has passed.

Point the miners at it as a fallback. Each `--witness-url` is tried when the
relay does not produce a complete bundle, and the matching key must also be
trusted so the claim can verify the signature:

```bash
sccp --passphrase-file ./stack/passphrase miner run \
    --network testnet \
    --key ./stack/keys/miner-1.key \
    --nonce-secret-file ./stack/keys/miner-1.nonce \
    --engine-profile stockfish-19 \
    --engine-path ./bin/stockfish-macos-universal \
    --relay http://127.0.0.1:8646 \
    --node http://127.0.0.1:8645 \
    --relay-witness-key-file ./stack/keys/witness-1.pub \
    --relay-witness-key-file ./stack/keys/witness-2.pub \
    --witness-url http://127.0.0.1:8647
```

On mainnet, `clock_witness_quorum` is 3 rather than 1, so one fallback is not
enough: run all three witnesses and pass every key. See
[`deploy/README.md`](../../deploy/README.md#clocks-and-witnesses) for the Compose
wiring and [`PROTOCOL.md`](../design/PROTOCOL.md#104-bonded-timeout-settlement)
for the exact claim rules.

---

## 5. Put the miner on chain

The relay can pair a roster entry without any chain state, but the network only
treats an address as a matchable miner when the ledger says it is registered
through the epoch, holds at least the minimum bond, and is not banned.
Registration is what turns a wallet into a miner identity on chain.

You need a funded keyfile and the node's chain database:

```bash
sccp --data-dir ./data node run --network testnet --port 8645
```

The keyfile's **spendable** balance must cover the bond plus the fee. On testnet
the minimum bond is 10 coins; on mainnet 500; on devnet 0.

### 5.1 Register

```bash
sccp --data-dir ./data miner register \
    --network testnet \
    --key alice.key \
    --bond 10 \
    --engine stockfish-19
```

```text
registered sccpt1... with a 10.00000000 bond
txid: 1c9d...
```

- `--bond` is in whole coins and must be at least the network minimum.
- `--engine` is a printable label; use the fingerprint `miner run` prints.
- The bond moves from `spendable` to `bonded`; it is not spent, but it is locked.
  `unregister` starts `unbond_delay` and `withdraw_bond` pays the whole bonded
  balance back once it has elapsed (PROTOCOL section 10.2). `sccp miner` has no
  commands for either yet, so a miner running from the CLI treats the bond as
  locked for the life of the deployment; a clock witness has both, as
  `sccp witness unregister` and `sccp witness withdraw`.

Registration is valid for `registration_epochs` (20 on testnet, 30 on mainnet).
Extend it before it lapses with `sccp miner renew --extend-epochs N`, which moves
the lease and keeps the bond where it is; re-running `sccp miner register` still
works but locks another bond (the earlier bond stays bonded). A running
`miner run` does not renew itself, so the renewal is a cron entry -- or the
stack's `keeper` service, which is what the deployed testnet runs -- because a
lease that runs out takes the seat off the roster and leaves its rounds to
settle as draws. The transaction must be included in a block before the ledger
changes; the CLI gets as far as the node's mempool (`PROTOCOL.md` section 10).

### 5.2 Commit availability

Availability tells the beacon which miners intend to play a future epoch:

```bash
sccp --data-dir ./data miner availability \
    --network testnet \
    --key alice.key \
    --max-games 3
```

```text
committed availability for epoch 3 (3 games)
txid: 7b20...
nonce secret (needed for the reveal): 5f3c...
reveal by tip 13 (block 14 is the last of epoch 2), or the commitment is void
```

- The target is always **two epochs ahead** (`availability_lead = 2` on testnet
  and mainnet). Building for any other epoch is refused.
- `--max-games` cannot exceed the epoch's round quota (3 on testnet).
- Keep the printed `nonce secret`: it is the only value that reveals the
  commitment. Losing it means the commitment cannot be opened.
- The last line is the deadline: a reveal for epoch 3 is only valid in a block of
  epoch 2, so it has to be built on tip 13 at the latest (block 14). `--json`
  reports the same number as `reveal_by_tip`.

### 5.3 Reveal

```bash
sccp --data-dir ./data miner reveal \
    --network testnet \
    --key alice.key \
    --nonce-secret 5f3c...
```

```text
revealed for epoch 3
txid: 9d11...
```

A reveal is only valid in the epoch immediately before its target. Once it is in
a block, the epoch's beacon can include your nonce. A registration without a
matching reveal leaves the miner out of the beacon data for that epoch.

### 5.4 What "submitted" means here

`miner register`, `miner availability` and `miner reveal` sign against the local
chain and submit to the node, exactly like `wallet send`. The node validates them
and puts them in its mempool. Registration and availability take effect when a
block includes them.

A node accepts blocks from any miner; in the deployment,
`node run --mine --miner-address ADDRESS --no-mine-bootstrap` also settles a
proof that is already in the mempool, whoever won it. Registration and
availability still take effect only when a block includes them, so check the
mempool and block height rather than assuming a submitted transaction is instantly final.

---

## 6. Point the miner at a node

`--node` is optional. Without it the miner still plays and co-signs, but keeps
win proofs and timeout claims local; with it, every verified proof is announced
and a flag it wins is submitted as a signed `timeout_claim` transaction:

```bash
sccp --passphrase-file ./stack/passphrase miner run \
    --network testnet \
    --key ./stack/keys/miner-1.key \
    --engine-profile stockfish-19 \
    --engine-path ./bin/stockfish-macos-universal \
    --relay http://127.0.0.1:8646 \
    --node http://127.0.0.1:8645
```

If the node rejects a proof, the miner records a refusal with the node's reason
instead of crashing. Check that the node is the same network and serves the chain
you registered on; proofs carry the network id and are rejected on a mismatch.

A timeout claim has the same node requirement plus a witness requirement: the
miner only signs it after `--relay-witness-key` (or `--relay-witness-key-file`)
lets it verify the flag receipt locally. If the claim transaction is rejected
(balance below the bond plus fee, a bad nonce, or a node on another network) the
reason becomes a `refused:` line and the miner retries on later polls. Use
`--no-submit-timeout-claims` when you want the old local-only claim behavior.

---

## 7. Verify what is happening

The relay is HTTP; watch it directly:

```bash
curl -s http://127.0.0.1:8646/v1/status
curl -s http://127.0.0.1:8646/v1/matches
```

`/v1/matches` shows the pairing (white/black), status, SAN moves, the certificate
and the game result. `/v1/status` reports the beacon epoch, match count, current
round and reputation.

The chain side:

```bash
sccp --data-dir ./data chain info --network testnet
sccp --data-dir ./data chain blocks --limit 5 --network testnet
sccp --data-dir ./data chain account sccpt1... --network testnet
sccp --data-dir ./data wallet balance --network testnet --key alice.key
sccp --data-dir ./data wallet history --network testnet --key alice.key
```

`chain account` prints `registered until epoch N (engine)` once the
registration is in the adopted chain, or `not registered` before that.

Always finish a debugging session with a full replay check:

```bash
sccp --data-dir ./data chain verify --network testnet
```

```text
ok: N blocks replay to height N-1 (tip...)
```

---

## 8. Troubleshooting

| Message | Cause | Fix |
| --- | --- | --- |
| `error: engine profile 'stockfish-19' needs an explicit binary; pass an engine path or run scripts/fetch_engine.py` | A real profile was selected without `--engine-path`. | Fetch a pinned build and pass its path, or use `--engine-profile mock`. |
| `error: cannot start engine ...` | The binary is missing, not executable, or not a UCI engine. | Check the path and permissions; run it by hand once. |
| `error: relay unavailable: cannot reach ...` | The relay is not listening at `--relay`. | Start `sccp matchmaker run` and check the URL/port. |
| `error: --relay-witness-key '...' is not valid hex` | The witness key is not a hex public key. | Pass the hybrid `public_key` from `wallet address --json`, or use `--relay-witness-key-file` with the witness's `.pub` file. |
| `error: --poll-seconds must be positive` | `--poll-seconds 0` or negative. | Use a positive number. |
| `error: --iterations cannot be negative` | Negative poll count. | Use `0` (forever) or a positive count. |
| `error: keyfile belongs to network '...', but --network '...' was requested` | Keyfile and relay/network disagree. | Use a keyfile for the relay's network. |
| `error: relay config needs a non-empty roster object` | Static mode: `relay.json` lost its roster. | Re-run `deploy/init_testnet_stack.py`, add entries, or use `--roster-source chain`. |
| `error: --config is required unless --roster-source chain is selected` | No config and no chain mode. | Pass `--config relay.json`, or `--roster-source chain --node URL`. |
| `error: --roster-source chain requires --node` | Chain mode without a node to read. | Add `--node http://127.0.0.1:8645`. |
| `error: epoch N is not matchable yet` | The chain has not settled registrations, bonds and availability for that epoch. | Wait for the epoch's availability/reveal window; the relay does not admit an unready epoch. |
| `error: relay config needs a beacon object` | `relay.json` is missing the epoch beacon. | Regenerate the stack; the beacon must match the epoch. |
| `error: relay roster entry ... needs an engine fingerprint` | A roster entry has no `engine`. | Add a printable engine label to the entry. |
| `error: config is for 'testnet', but --network selected 'devnet'` | `--network` and the config disagree. | Drop `--network` or fix the config. |
| `round 0 of epoch 1 is already open` | The relay store already contains that round and `open_round` tries again. | Remove the store for a fresh start, or open another `--round N`. |
| A miner joins but never moves | The other seat never joined, or the round has no match for it. | Run at least two roster miners; check `/v1/matches`. |
| `refused: ...` lines in the summary | The miner saw an error it could not fix. | Read the reason; it is the node's or relay's own message. |
| `refused: ... cannot submit timeout claim: ...` | The node rejected the `timeout_claim` (balance, nonce, network, or missing witness registration). | Check `/v1/transactions/<txid>` and the claimant balance; the miner retries every poll. |
| `--submit-timeout-claims needs --node` | Auto-submission is on but there is no node to receive the transaction. | Pass `--node URL`, or run with `--no-submit-timeout-claims`. |

Exit codes: `0` clean shutdown, `1` refused by the CLI or a service, `2` invalid
usage.

---

## 9. Operational safety

- **The bond is real.** Registration locks coins; slashing can take them. Read
  [`THREAT_MODEL.md`](../design/THREAT_MODEL.md) before running a miner with value at
  stake.
- **Stack keys are public.** `deploy/init_testnet_stack.py` derives its keys from
  fixed seeds and publishes the passphrase. Never use them on mainnet.
- **One process per keyfile.** Two miners signing with the same key race on
  nonces and confuse reputation.
- **Trust only witnesses you know.** `--relay-witness-key` lets the miner build and
  submit a timeout claim from that witness's receipts. A wrong or malicious key
  can make the claim unverifiable and cost the bond. The bond is debited from the
  miner's spendable balance when the claim is mined, not when it is signed.
- **Protect the availability secret** until the reveal is in a block, and keep
  the keyfile passphrase in a mode-0600 file or the environment, as described in
  [`OPEN_A_WALLET.md`](../guides/OPEN_A_WALLET.md).
- **Watch maturity.** Mining rewards are `immature` until `coinbase_maturity`
  blocks pass (40 on testnet, 100 on mainnet); they cannot pay a bond before
  then.

---

## See also

- [`OPEN_A_WALLET.md`](../guides/OPEN_A_WALLET.md) — create and back up the miner's
  keyfile.
- [`deploy/README.md`](../../deploy/README.md) — the docker-compose testnet stack
  and what it deliberately does not do yet.
- [`THREAT_MODEL.md`](../design/THREAT_MODEL.md) — adversaries, slashing and
  self-play.

All pages, by task: [`docs/README.md`](../README.md).
