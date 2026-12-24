# somecryptochessproject

**Chess as proof of work.**

A cryptocurrency prototype in which the scarce resource is *winning chess games
against another miner*, not SHA-256 hashing. Two adversarial chess engines are
paired by a public randomness beacon, play one game, and only the winner gets
credit. A miner must collect several verified wins - from different opponents and
featuring never-before-mined games - before it may produce a block and claim the
reward.

 - [Project overview](https://proofofchess.com/)
 - [Block explorer](https://app.proofofchess.com/)
 - [Web wallet](https://app.proofofchess.com/#/wallet)
 - [CLI pip package](https://pypi.org/project/sccp/)
 - [Living Whitepaper](https://github.com/chessproofofwork/somecryptochessproject/blob/main/docs/design/WHITEPAPER.md)
 - [All documentation](docs/README.md)
 - [Node API docs (Swagger UI)](http://app.proofofchess.com:8645/docs)
 - [Node API reference (ReDoc)](http://app.proofofchess.com:8645/redoc)
 - [Public testnet](http://app.proofofchess.com:8645/v1/status)
 - [Reddit](https://www.reddit.com/r/chessproofofwork/)

> **Status: protocol v1 is implemented and deployed on testnet.** The repository
> contains the complete path from wallet to block: PGN validation and canonical
> game hashing; commit/reveal beacons, deterministic pairing, signed match
> certificates and the timed relay; the account ledger, block validation, fork
> choice, difficulty, SQLite storage and block builder; the node API, gossip and
> pull-sync; the unattended engine miner; and a funded six-miner testnet (four
> fixed seats plus two traffic-owned role seats) with a public faucet, automated
> deployment and operator runbooks. Normative formats
> are in [`docs/design/PROTOCOL.md`](docs/design/PROTOCOL.md); next steps and
> improvement areas are in
> [`docs/design/IMPLEMENTATION_PLAN.md`](docs/design/IMPLEMENTATION_PLAN.md).
> Mainnet parameters exist, but no mainnet has launched or been audited; testnet
> and devnet coins have no value.

> **Public testnet:** <http://app.proofofchess.com:8645>. The
> `GET /v1/status` endpoint is the health check. The chain is reset on every
> deployment, so wallets, balances and faucet grants do not survive a redeploy.
> This endpoint is plain HTTP and carries worthless test coins only.

> **The relay runs timed sessions.** Every session is a real clock game, on the
> variant's own control — **10+0** on every network, testnet included: the
> testnet chain ran twenty minutes a side for one release (0.80.5) to carry its
> deliberate slow seat over a forty-ply proof floor, and with that floor back at
> fifteen moves the clock is sudden-death ten minutes again. The second start
> signature starts both clocks, the relay's monotonic clock is
> authoritative (a move's `clock_ms` is display data, never trusted), each
> accepted move is charged to the mover and answered with a signed receipt, and a
> clock that reaches zero auto-flags the match even if the losing seat never
> answers. Those receipts are exactly the evidence a `timeout_claim`
> settles on chain (`src/sccp/protocol/clocks.py`, `src/sccp/chain/timeout.py`):
> the winner pulls `GET /v1/matches/{match_id}/receipts`, verifies it against the
> relay's witness key it was configured with, and the miner refuses to build a
> claim it cannot reproduce. `sccp matchmaker run --witness-key` signs the
> receipts, `--round-seconds` adds the opt-in round scheduler, and
> `sccp miner run --relay-witness-key --node` trusts that witness and submits
> the claim by default; `--no-submit-timeout-claims` keeps it local. The
> formats are normative in
> [`docs/design/PROTOCOL.md`](docs/design/PROTOCOL.md) section 8.4 and 10.4. The
> ledger rules, clock evidence, local claim verification and automatic claim
> submission from the engine miner are implemented; the standalone
> `scripts/play_miner.py` demo still holds its claim locally.

> **Naming.** The repository and project name is `somecryptochessproject`. The
> Python package and console command use the short form `sccp` (import `sccp`,
> run `sccp ...`), because the full name is impractical for imports and shell
> commands. If you prefer the full name everywhere, that is a mechanical rename.

---

## 1. The idea

Hash-based proof of work is a lottery: miners spend electricity on a computation
that has no use outside of securing the chain. somecryptochessproject keeps the lottery but
makes the lottery ticket a *game of chess*.

- A **miner** runs a real UCI chess engine (Stockfish by default).
- A **matchmaker** pairs two miners using a randomness beacon that nobody can
  predict or bias.
- The two engines play a normal, legal game of chess from a beacon-selected
  opening.
- The **winner** earns one "win credit". The loser earns nothing.
- A miner that accumulates `k` win credits (from distinct opponents, all games
  unique and unexpired) can assemble them into a **block** and claim the block
  reward.

No new chess logic is written for this project. Board state, move generation,
legality, SAN/PGN parsing and UCI engine control all come from
[`python-chess`](https://python-chess.readthedocs.io/). The novel parts are the
matchmaking protocol, the proof format, the anti-collusion rules and the chain.

### Project goals

> **Status: testnet only. Unaudited. No mainnet. Test coins are worthless.**

- **An ongoing engine arena, open by protocol.** Any UCI engine can play;
  Stockfish is the default reference engine, not an admission requirement.
  Miners play under the same pairing, opening and proof rules, but not on the
  same hardware: consensus cannot observe engine identity, search limits or
  machine speed. A win contributes to a block claim that pays the subsidy; a
  draw earns nothing. The relay can now build its roster from chain
  registrations and availability (`--roster-source chain`), so admission does
  not require an operator to edit `relay.json`.
- **A public archive of decisive, legally verified games.** A win becomes a
  `WinProof`, and the games stored in block bodies are public, replayable and
  never pruned by the node. Draws are not proofs, are not committed to the
  chain and do not affect ratings. "Well played" is not a consensus property,
  and the archive is only as permanent as the chain's finality: a 2/3
  win-weighted checkpoint is not reorged, but an unfinalised tip can be.
- **Non-custodial settlement with decentralized validation.** User keys, the
  DEX and the HTLC bridge have no operator custodian, and any full node can
  validate the public record. The deployment is not completely decentralized:
  the seed list, explorer origin, clock-witness quorum and drand each add an
  operator or external trust edge. Mainnet genesis allocates nothing: there is
  no premine and no custodian to hold one, so every coin is a mined subsidy. A
  new miner can still join a chain with no premine, because a slice of each
  block's fees (10%) funds an onboarding reserve that pays a zero-balance
  account's first `register`/`availability`/`reveal` fees; the money is
  recycled, never minted, and the number of identities it can sponsor is bounded
  by the rest of the network's fee volume, not by anyone's capital
  ([ONBOARDING.md](docs/design/ONBOARDING.md)). Two parts of that are worth
  stating plainly. The reserve only receives fees somebody already paid, so it
  sponsors identity 2 onwards and fills at 10% of fees -- about 27 settled
  fee-paying transactions per sponsored newcomer. And the first 101 mainnet
  blocks need no proof and pay the subsidy, so whoever mines first collects
  5,050 ZQWX (0.024% of the cap) at zero competitive cost before the proof
  requirement binds; the window is that long because it has to reach
  `coinbase_maturity`. The superseded premine policy is kept for history in
  [`BOOTSTRAP.md`](docs/design/BOOTSTRAP.md).
- **A candidate long-term asset, not a proven one.** Supply is capped at
  21,000,000 ZQWX and issued on a predictable halving schedule; keys are hybrid
  Ed25519 + ML-DSA-65 with no classical fallback; consensus rules replay from
  the chain, and a 2/3 win-weighted checkpoint is final. It is unaudited and
  has never run on mainnet, so long-term safety remains a research hypothesis.

### Capability matrix

Status means: **shipped** = code and tests exist; **partial** = a real path
ships but the stated property is narrower or has a known trust edge;
**design-only** = specified but not implemented; **not planned** = deliberately
out of scope. "Shipped" does not mean audited or mainnet-proven.

| Goal | Property | Status | Evidence and limit |
| --- | --- | --- | --- |
| 1 | Any UCI engine may enter | **Shipped** | `open_engine` runs any UCI binary and pinning is opt-in ([engines.py](src/sccp/chess/engines.py), [test_engine_pinning.py](tests/unit/test_engine_pinning.py)); the chain roster admits every registered miner with an engine fingerprint and positive quota ([epoch_follower.py](src/sccp/miner/epoch_follower.py)) |
| 1 | Same rules, not same hardware | **Shipped** | Beacon-derived pairing, colour and opening ([pairing.py](src/sccp/protocol/pairing.py)); engine identity, search limit and hardware are not observed |
| 1 | Wins are the only paid claim | **Shipped** | `build_win_proof` requires a decisive PGN ([transcript.py](src/sccp/protocol/transcript.py)); only proofs enter a block ([block.py](src/sccp/chain/block.py)); [test_pgn_valid.py](tests/unit/test_pgn_valid.py) |
| 1 | Permissionless relay admission | **Shipped** | `matchmaker run --roster-source chain --node URL` bootstraps from `/v1/epochs/{e}` and follows later epochs ([epoch_follower.py](src/sccp/miner/epoch_follower.py), [test_epoch_follower.py](tests/unit/test_epoch_follower.py)); a static `relay.json` remains a curated fallback |
| 1 | Sybil or collusion resistance is cryptographic | **Not planned** | Self-play remains possible; the beacon-chosen pairing, the availability/reveal fees (sponsored from an onboarding reserve that 10% of fees fund, so identity cost is bounded by network fee volume) and the win-weighted finality make it costly but not cryptographic ([ONBOARDING.md](docs/design/ONBOARDING.md), [README.md §3.3](README.md#33-self-play-sybils-and-collusion)), and no quality or collusion proof exists |
| 2 | Decisive games are archived | **Shipped** | Proof-bearing blocks retain PGNs and the exporter reads them ([block.py](src/sccp/chain/block.py), [test_export_block_games.py](tests/unit/test_export_block_games.py)) |
| 2 | Draws are archived or attested | **Not planned** | Draws never become proofs (`require_win=True`, [transcript.py](src/sccp/protocol/transcript.py)); no draw attestation is planned |
| 2 | Game quality is a consensus property | **Not planned** | Move quality is not checked ([PROTOCOL.md §9.2](docs/design/PROTOCOL.md#92-why-quality-is-not-arbitrated-on-chain)); "well played" is an off-chain judgement |
| 2 | The archive is permanent | **Partial** | Block bodies are not pruned and a 2/3 win-weighted checkpoint cannot be reorged ([NO_BOND.md §4](docs/design/NO_BOND.md), [test_chain_finality.py](tests/unit/test_chain_finality.py)); testnet resets still drop games and mainnet has never run |
| 4 | A finalised block cannot be reorged | **Shipped** | Epoch-boundary attestations ride in a later header; `State.finalized_height` is in `state_root`, `/v1/status` reports it, and `Chain` refuses a conflicting heavier branch ([finality.py](src/sccp/chain/finality.py), [test_chain_finality.py](tests/unit/test_chain_finality.py)) |
| 3 | User keys and funds are non-custodial | **Shipped** | Keyfiles are client-side and the node never signs for a user ([keys.py](src/sccp/crypto/keys.py), [test_keys.py](tests/unit/test_keys.py)) |
| 3 | The DEX and bridge have no custodian | **Shipped** | Pool rules are consensus code and the ETH leg is an ownerless HTLC ([dex.py](src/sccp/chain/dex.py), [EthHtlc.sol](contracts/EthHtlc.sol), [test_dex.py](tests/unit/test_dex.py), [test_bridge_eth.py](tests/unit/test_bridge_eth.py)) |
| 3 | Any node validates the chain | **Shipped** | Full nodes replay signatures, pairings, PGNs, claims and state roots ([verification.py](src/sccp/protocol/verification.py), [test_chain_block.py](tests/unit/test_chain_block.py)) |
| 3 | Venue and operations are decentralized | **Partial** | The public relay, seed publisher, explorer origin and witness keys are still operator-run ([seed list](data/seeds.json)); independent relays, seeds, witnesses and mirrors are planned |
| 3 | The genesis grant has no custodian | **Shipped** | Mainnet has no genesis allocation: there is no premine to hold ([make_genesis.py](scripts/make_genesis.py), [NO_BOND.md](docs/design/NO_BOND.md)). Every coin is a mined subsidy, though the first 101 blocks need no proof and pay it to whoever mines them -- 5,050 ZQWX, [ONBOARDING.md §2](docs/design/ONBOARDING.md) |
| 4 | Supply is capped and issuance is predictable | **Shipped** | `21,000,000` cap and halving schedule in [config.py](src/sccp/config.py); [test_chain_block.py](tests/unit/test_chain_block.py) |
| 4 | Keys are post-quantum hybrids with no fallback | **Shipped** | Version-1 addresses require Ed25519 + ML-DSA-65 ([keys.py](src/sccp/crypto/keys.py), [test_pq.py](tests/unit/test_pq.py)) |
| 4 | Consensus is verifiable from the chain | **Shipped** | Blocks, proofs, transactions, DEX and timeouts replay from the public record ([verification.py](src/sccp/protocol/verification.py), [test_chain_block.py](tests/unit/test_chain_block.py)) |
| 4 | Checkpoint finality exists | **Shipped** | 2/3 win-weighted attestations finalise an epoch boundary; `slash_equivocation` burns a contradictory signer's unvested rewards and resets its weight, and `Chain` refuses a conflicting reorg ([finality.py](src/sccp/chain/finality.py), [test_chain_finality.py](tests/unit/test_chain_finality.py)) |
| 4 | The asset is audited and mainnet-proven | **Partial** | Mainnet parameters and genesis exist, but no mainnet has launched and no external audit has closed; testnet coins are worthless |

### What this is

- A research prototype exploring whether a useful, adversarial computation can
  secure a chain.
- A testbed for verifiable random matchmaking and commit-reveal beacons.
- A source of real, human-reviewable chess games.

### What this is not

- A drop-in replacement for Bitcoin, or a claim that chess is a cryptographic
  verifiable delay function.
- A general chess rating system. The node derives Glicko-2 ratings for
  registered miners from settled wins (`/v1/ratings`); it does not rate players,
  engines or arbitrary games.
- Anonymous: games and payouts are public and linkable.
- Audited. Do not put real money anywhere near it.

---

## 2. Roles and moving parts

| Role | What it does | Trust required |
| --- | --- | --- |
| **Wallet** | Hybrid Ed25519 + ML-DSA-65 keys (the only scheme), version-1 bech32 addresses, signs transactions, certificates and results | none |
| **Engine miner** | Registers, commits availability, connects to a relay, plays assigned games with a UCI engine, submits win proofs | none for validity; self-play is an economic attack, not a malformed proof |
| **Matchmaker / relay** | Runs epoch rounds, derives pairings from the beacon, relays moves, collects co-signatures, stores match transcripts | **untrusted**: any node can recompute the pairing and verify the transcript |
| **Clock witness** | Polls the relay, re-runs the protocol's clock arithmetic, co-signs every move receipt and flag, and serves the signed bundle a `timeout_claim` needs | **trusted for the clock only**; a timeout claim needs the configured quorum of matching signatures, and mainnet requires three witness keys. Key count is not independent-operator count, and the relay's witness key is one signer |
| **Full node** | Gossips blocks and transactions, validates the chain, serves the HTTP API | none |
| **Verifier** | Part of every full node: checks signatures, pairing, PGN legality, uniqueness and claim rules | none; every check is decidable from the record |

A matchmaker is *not* a trusted third party. It is a convenience service: it
cannot invent a pairing, change an opening, forge a move or fabricate a result
without the resulting proof failing verification. A clock witness is a narrow
exception: it is trusted to report the clock, not to choose pairings or
outcomes. A timeout claim needs `clock_witness_quorum` matching signatures from
witnesses that are **not a seat of the match**, and
`register_witness` records the key so conflicting receipts can be slashed (the
signer is banned and forfeits its unvested rewards); `sccp witness run` adds
independent witnesses beside the relay's own key.

---

## 3. The protocol at a glance

```mermaid
sequenceDiagram
    participant A as Miner A (engine)
    participant R as Relay / matchmaker
    participant B as Miner B (engine)
    participant N as Full nodes

    A->>N: RegisterMiner(endpoint, engine fingerprint)
    B->>N: RegisterMiner(endpoint, engine fingerprint)
    A->>N: Availability(epoch e, commit = H(nonce))
    B->>N: Availability(epoch e, commit = H(nonce))
    Note over N: Beacon B_e = H(prev block hash, valid reveals, drand)
    R->>A: Pairing for round r (derived from B_e)
    R->>B: Pairing for round r (derived from B_e)
    R->>A: Seat + opening line (derived from B_e)
    R->>B: Seat + opening line
    A<<->>R: Moves relayed
    R<<->>B: Moves relayed
    Note over A,B: Both sides sign the transcript
    A->>N: WinProof(winner=A, signed game + match certificate)
    Note over A: Repeat until A holds k wins from distinct opponents
    A->>N: Block(k proofs, transactions, seal)
    N->>N: Verify signatures, pairing, PGN legality, uniqueness, claim window
    N->>N: Award subsidy + net fees to A (coinbase, mature after N blocks)
```

### 3.1 Unique games

Every proof carries a **canonical game hash** computed over
`(network, start position, SAN move list, result)` - deliberately *excluding*
PGN headers, comments, clocks and formatting. Nodes maintain a registry of every
game hash that has ever appeared in the canonical chain and reject a proof whose
hash is already known. The same moves with different metadata are the same game;
a transposition with different moves is allowed. The registry is rebuilt on
reorganisation, so games orphaned by a reorg can be mined again.

### 3.2 Unpredictable, unbiasable matchmaking

- Miners commit to a random nonce in epoch `e-2` and reveal it in epoch `e-1`.
- The epoch beacon is derived from the last block of `e-1` (`H_e`) and the valid
  reveals, and mixed with one drand quicknet signature on testnet and mainnet:
  `digest = SHA-256("sccp/v1/beacon" || network || e || block_hash(H_e)
  || sorted(commitment || nonce))`, then `B_e = SHA-256(digest || drand_sig)`
  when `drand_used = 1`, else `B_e = digest`. Whether drand is mixed is a
  network parameter, never a per-block choice: on a drand network the block that
  opens epoch `e` must carry the round and its signature, the round is derived
  from the parent's median time past (so it is always a round that already
  exists), and a beacon without it is invalid. An outage therefore delays a
  boundary instead of producing an un-attested beacon; devnet runs with drand
  off, and is the only network where `drand_used = 0` is valid.
- Pairings are a **deterministic function** of the active roster and `B_e`:
  every miner is ranked by `H("sccp/v1/pair", {network, epoch, round, beacon,
  address})`, the sorted list is paired adjacent, and colour plus opening line
  are drawn from the same beacon.
- Because the beacon is unknown when a miner commits, nobody can choose an
  opponent. Because pairing is deterministic, any node can verify that a claimed
  match was the one the protocol assigned. A relay that deviates produces proofs
  that fail validation.

### 3.3 Self-play, Sybils and collusion

Self-play is the central economic attack: a miner that controls both seats always
wins. The project does not pretend to solve Sybil resistance cryptographically;
it uses layered economic and structural defences:

1. **Standing identities, not capital bonds.** Registration is bond-free and
   never expires, so an identity keeps paying availability/reveal fees and must
   settle real wins to gain finality weight; contradictory clock receipts and
   equivocation forfeit unvested rewards and reset that weight
   (`docs/design/NO_BOND.md` §4-6). The fee is not a barrier the newcomer has to
   fund itself: the onboarding reserve pays it for a zero-balance account out of
   10% of block fees, so what bounds the number of identities is the rest of the
   network's fee volume, not an attacker's capital
   ([ONBOARDING.md](docs/design/ONBOARDING.md) §5 and §7). There is no quality or
   collusion fraud proof.
2. **Pairing.** The beacon picks the pairing and nothing else moves it. Two
   identities that share a `/24` prefix, an ASN or a funding account meet
   whenever the draw says so, and a rematch is played like any other game.
   Those clustering signals are reportable off chain but never steer a pair
   ([WHITEPAPER §10.5](docs/design/WHITEPAPER.md#105-collusion-signals-reported-off-chain-never-acted-on)).
3. **Co-signatures.** The loser must sign the finished transcript to complete a
   proof. Refusing leaves the game without a valid proof; there is no separate
   match stake, and a liveness failure is not slashed.
4. **Win-only payment.** The subsidy is paid to the winner of a valid proof, so
   a deliberately weak engine loses and earns nothing. The protocol does not try
   to inspect move quality: "lost on purpose" and "lost badly" are the same
   game record, and any quality threshold would tax honest weak engines while a
   colluding pair still cleared it.

The honest summary: chess PoW proves that *a strong engine played a legal,
previously unseen game against another signing identity*. It does not
cryptographically prove that the two identities are independent. The gap is
closed by cost and pairing diversity, not by mathematics.

### 3.4 A legal PGN is not proof of work

Anyone can write down a legal 4-move checkmate. Legality alone is worthless as
work. A valid proof therefore also requires:

- a **match certificate** signed by both seats, binding the game to a pairing and
  opening that the beacon actually produced;
- a **decisive result**: checkmate, or a resignation accepted as written;
- registration and claim-window checks.

Nothing in that list asks how well the moves were played. That is deliberate:
see [§9.2](docs/design/PROTOCOL.md#92-why-quality-is-not-arbitrated-on-chain).

### 3.5 Draws

Most games between equal strong engines are draws. Draws earn no credit and do
not produce a proof. The matchmaker simply schedules another round with a new
opening against a new opponent. A draw costs a round, not a proof, and it
reaches difficulty only as a slower block interval: `chain/difficulty.py` has no
draw term, and the `wins_required` retarget reads a window in which fewer proofs
were settled, not a draw count. A miner's reward variance is expected to be
high. Pools are future work.

### 3.6 Difficulty

Two knobs, both consensus parameters:

- **`k`, required wins per claim** - coarse adjustment, retargeted from observed
  block intervals.
- **Seal difficulty** - a conventional hash target on the block header, used as
  a fine-grained rate limiter and spam guard, retargeted like Bitcoin.

`nodes_per_move` is pinned by the network's engine profile and the opening book
version is fixed per epoch, so the rules are identical. The protocol cannot
observe actual search limits or hardware, and `--nodes-per-move` or `--depth`
can override the profile: this is the same rules, not the same hardware.

---

## 4. Networks

Two isolated networks are built from day one. Network id is mixed into every
hash and signature, so testnet transactions and proofs are invalid on mainnet.

| Parameter | `testnet` | `mainnet` |
| --- | --- | --- |
| Network id / address HRP | `sccpt` | `sccp` |
| Genesis | `genesis/testnet.json` | `genesis/mainnet.json` |
| Target block time | 30 s | 600 s |
| Wins per claim (`k`) | 1 | 3 (retargeted 1..10) |
| Header seal difficulty | 0 bits | 16 bits (retargeted) |
| Block subsidy | 50 coins | 50 coins, halves every 210,000 blocks |
| Max supply | none (test coins) | 21,000,000 ZQWX; C960's custom-token cap is 21,000,000 |
| Genesis allocation | 1,000,000 ZQWX faucet, a 5 ZQWX/5 C960 demo pool and a completed 1-ZQWX HTLC | none: no premine and no token allocation |
| Coinbase maturity | 40 blocks | 100 blocks |
| Registration | bond-free, standing (never expires) | bond-free, standing (never expires) |
| Claim window | 128 blocks | 144 blocks |
| Timeout dispute window | 4 blocks | 6 blocks |
| Timeout claim | witness signature quorum, no bond | witness signature quorum, no bond |
| Equivocation ban (`ban_blocks`) | 100 blocks | 1,000 blocks |
| Clock-witness signature quorum | 1 signature | 3 signatures |
| Fee routing | 10% onboarding reserve, 10% burned, rest to the miner | 10% onboarding reserve, 10% burned, rest to the miner |
| Game length | 20-300 plies | 30-400 plies |
| Engines allowed | any UCI engine, incl. mock | any UCI engine; Stockfish is the default reference engine; `--require-pinned-engine` is optional hardening |
| Move-quality arbitration | none | none (see [`PROTOCOL.md` §9.2](docs/design/PROTOCOL.md#92-why-quality-is-not-arbitrated-on-chain)) |
| Beacon | commit-reveal | commit-reveal; the drand quicknet mix-in is mandatory — the derived round and its 48-byte signature ride in the block that opens each epoch and are checked against the pinned BLS key |
| Minimum fee | 1,000 base units | 1,000 base units |

`devnet` (in-process, mock engines, zero seal difficulty) exists for tests and CI.
All values above are provisional and live in `src/sccp/config.py`.

Mainnet is planned to launch with **standard-chess mining first**. Genesis
allocates **nothing**: there is no premine and no custodian, so every ZQWX and
C960 is a mined subsidy (the superseded three-tranche policy is kept for history
in [`docs/design/BOOTSTRAP.md`](docs/design/BOOTSTRAP.md); the live mechanism is
[`docs/design/ONBOARDING.md`](docs/design/ONBOARDING.md)). Because registration
is bond-free and never expires, a miner needs no startup capital beyond
transaction fees, and a slice of each block's fees funds an **onboarding
reserve** (`onboarding_rebate_bps`, 10% on testnet and mainnet) that pays a
zero-balance account's first `register`/`availability`/`reveal` fees - recycling
fees, never minting. The reserve onboards identity 2 onwards and fills at 10% of
fees, so one sponsored newcomer needs about 27 settled fee-paying transactions
first; the first miner is funded by the bootstrap window itself, which on mainnet
runs to height 101 so that its first coinbase has matured before any block owes a
proof -- the 5,050 ZQWX those 101 proofless blocks pay is the chain's one
non-competitive grant. A further slice is **burned** (`fee_burn_bps`, 10%), so
both
networks route 10% to the reserve and 10% to the burn and leave the miner the
remaining 80% of fees plus the subsidy. How a network with no premine re-seeds
itself after every miner leaves is in
[`docs/operations/REBOOTSTRAP.md`](docs/operations/REBOOTSTRAP.md).

C960 is registered at genesis as an ordinary custom token with ticket `0960`
and no allocation, so C960 remains mined-only. Mainnet has no premine of any
asset: `scripts/make_genesis.py` mints nothing at height 0, so every ZQWX and
C960 is a mined subsidy and C960 miners still need a small ZQWX balance for the
fee.

The ETH bridge is pinned to one Ethereum environment per SCCP network: devnet to
Anvil (chain id `31337`), testnet to Sepolia (`11155111`) and mainnet to Ethereum
(`1`). `GET /v1/bridge` publishes that mapping; see
[`contracts/README.md`](contracts/README.md) and [`deploy/README.md`](deploy/README.md).

---

## 5. Repository layout

Every module below ships in the 0.80.5 tree. Comments name the module's main
responsibility rather than a construction phase.

```text
.
├── README.md
├── LICENSE                       # Unlicense (public domain)
├── pyproject.toml                # packaging, deps, ruff/mypy/pytest config
├── Makefile                      # test / lint / typecheck / devnet / stack / dist
├── Dockerfile                    # image used by every stack service
├── docker-compose.yml            # node + relay + bootstrap + witnesses + 4 fixed miners + traffic and role seats
├── .github/workflows/ci.yml      # ruff + mypy + pytest (3.11–3.13); web (22, 24)
├── .github/workflows/deploy-testnet-miners.yml  # image + hosted testnet deploy
├── .github/workflows/deploy-explorer.yml        # hosted app + landing page
├── docs/
│   ├── README.md                     # index: every page, grouped by task
│   ├── audits/                       # external review write-ups
│   ├── design/                       # what the chain is and why
│   │   ├── PROTOCOL.md               # normative wire formats and consensus rules
│   │   ├── WHITEPAPER.md             # the implementation end to end, in prose
│   │   ├── BIG_PICTURE.md            # wallet, bridge, DEX and variant-token design
│   │   ├── ONBOARDING.md             # the reserve, the fee burn, the first-identity window
│   │   ├── BOOTSTRAP.md              # historical: superseded premine/tranche policy
│   │   ├── THREAT_MODEL.md           # adversary model and residual risk
│   │   ├── ECONOMICS.md              # issuance, fee routing, reward variance, attack cost
│   │   └── IMPLEMENTATION_PLAN.md    # next steps and improvement areas
│   ├── guides/                       # use the CLI, the wallet and the web app
│   │   ├── INSTALL.md                # install, node URL, network flag, keyfile rules
│   │   ├── CREATE_A_TESTNET_WALLET.md # create a keyfile, call the faucet, check it
│   │   ├── CREATE_YOUR_OWN_CRYPTO.md # register a variant token and open its first pool
│   │   ├── OPEN_A_WALLET.md          # create, back up and inspect a keyfile
│   │   ├── SEND_COINS.md             # fund a wallet and send a transfer
│   │   ├── PLAY_AND_EXPORT.md        # play on-chain, then export the block's games
│   │   ├── EXPLORE_THE_CHAIN.md      # build the web explorer and read its pages
│   │   ├── TEST_DEVNET_BRIDGE_DEX.md # bridge, DEX and Chess960/C960 devnet test
│   │   └── TEST_TESTNET_BRIDGE.md    # Sepolia ETH, EthHtlc deploy and testnet swap
│   ├── setup/                        # stand up a devnet, miner, VM or deployment
│   │   ├── RUN_A_DEVNET.md           # a whole devnet from source
│   │   ├── RUN_A_TESTNET_MINER.md    # relay, miner and clock-witness operator guide
│   │   ├── TESTNET_DEPLOYMENT.md     # CI deployment and monthly cost estimate
│   │   ├── GCP_RESOURCE_SETUP.md     # project, VM, firewall and deploy wiring
│   │   ├── EXPLORER_DEPLOYMENT.md    # publish the explorer: proxy, DNS, rollback
│   │   └── DOMAIN_MIGRATION.md       # move the deployment to a new project/domain
│   └── operations/                   # run and repair an existing deployment
│       ├── README.md                 # incident index and severity model
│       ├── RUNBOOK.md                # health, restarts, faucet, stuck chain, reorgs
│       └── ...                       # one page per failure mode
├── data/
│   ├── openings.json             # curated opening lines, shipped in the wheel
│   └── engines.json              # pinned Stockfish URLs + SHA-256 per platform
├── contracts/
│   ├── EthHtlc.sol               # the Ethereum leg: lock / claim / refund
│   ├── test/EthHtlc.t.sol        # Foundry adversarial suite
│   └── script/Deploy.s.sol       # chain-id-checked deployment
├── deploy/
│   ├── README.md                 # what the compose stack does and does not do
│   ├── explorer/                 # Caddy + nginx + compose for app and landing
│   ├── host/                     # systemd network watchdog for the VM
│   ├── init_testnet_stack.py     # deterministic fixed-miner + witness stack keys
│   ├── bootstrap_testnet_stack.py # chain, registration and relay config
│   ├── seed_testnet_demo.py      # genesis demo check
│   ├── drip_testnet_traffic.py   # faucet and transfer traffic
│   ├── check_testnet_stack.py    # stack health assertions
│   ├── synthetic_miner_creation.py # extra role seats
│   ├── synthetic_testnet_traffic.py # slow and GNU Chess traffic
│   ├── setup_devnet_stack.py     # devnet keys + bootstrap chain + relay config
│   ├── init_devnet_stack.py      # keyfile half, importable on its own
│   └── bootstrap_devnet_stack.py # chain half, importable on its own
├── genesis/{devnet,testnet,mainnet}.json
├── scripts/
│   ├── fetch_engine.py           # verified Stockfish download
│   ├── make_genesis.py
│   ├── make_openapi_fixture.py   # regenerate the API contract snapshot
│   ├── make_web_vectors.py       # regenerate browser protocol vectors
│   ├── make_web_wordlist.py      # regenerate the browser backup wordlist
│   ├── devnet_up.py              # the `sccp devnet up` entry point
│   ├── play_miner.py             # play a timed relay match by hand
│   ├── export_block_games.py     # export a block's games as PGN + manifest
│   └── check_release_version.py  # pyproject/version.py/tag agreement
├── src/sccp/
│   ├── config.py                 # network parameters, settings
│   ├── serialization.py          # canonical JSON, domain-separated hashing
│   ├── crypto/                   # keys, bech32 addresses, encrypted wallets
│   ├── chess/                    # pgn, openings, engines, gameplay
│   ├── protocol/                 # models, beacon, pinned drand verifier,
│   │                             # pairing, transcripts, verification and
│   │                             # commitments
│   ├── chain/                    # tx, blocks, state, mempool, fork choice,
│   │                             # storage, difficulty, timeouts, slashing,
│   │                             # genesis
│   ├── node/                     # FastAPI app, gossip, services, faucet,
│   │                             # drand feed, proof settler (routes in node/api/)
│   ├── miner/                    # matchmaker/relay, block builder, engine miner
│   ├── witness/                  # clock witness: observe, audit, co-sign
│   ├── bridge/                   # ETH↔ZQWX HTLC orders and configuration
│   ├── wallet/                   # key files and wallet service
│   ├── light/                    # light client: verified headers, merkle proofs
│   ├── ratings.py                # Glicko-2 miner ratings
│   ├── token_notes.py            # local token review notes
│   ├── telemetry.py              # the apps' opt-out from FastAPI's OTel hooks
│   ├── transport.py              # synchronous ASGI transport for httpx
│   ├── devnet.py                 # in-process local network
│   └── cli/                      # Typer CLI, one module per sub-app:
│                                 # wallet, node, token, miner, chain, dex,
│                                 # bridge, verify, matchmaker, witness,
│                                 # devnet, faucet, plus _apps/_support
├── src/landing/                  # static, no-JS overview served at the apex
│   ├── index.html
│   ├── styles.css
│   ├── og-image.png              # 1200x630 social-link preview
│   └── favicon.svg
├── src/web/                      # explorer: React Native for Web + Material
│   ├── README.md                 # build it, serve it, and understand the pages
│   ├── src/views/                # explorer, wallet, DEX and bridge views
│   └── src/lib/                  # node/relay clients, protocol ports, tx signing,
│                                 # certificates, proofs, verifier, hash vectors
└── tests/
    ├── __init__.py               # makes the tree a package, so the shared helper is
    │                             # `tests.support` and not a bare `import support`
    ├── conftest.py               # the fixtures, and the corpora they build
    ├── support.py                # helpers a module imports directly rather than
    │                             # borrowing a fixture (genesis loading, a node for
    │                             # one test, `default_params`)
    ├── unit/                     # per-module tests, including test_api.py,
    │                             # test_gossip.py, test_sync.py, test_miner_loop.py;
    │                             # the CLI tests live in unit/cli/, one module
    │                             # per sub-app
    ├── property/                 # hypothesis
    ├── integration/              # Stockfish smoke test (-m engine)
    ├── e2e/                      # loopback network plus restart/partition/reorg drills
    ├── adversarial/              # cheat / self-play / tamper suites
    ├── architecture/             # ratchets: size budgets, the complexity scores in
    │                             # `# noqa: C901`, module boundaries, the coverage
    │                             # floors, and what CI type-checks
    └── fixtures/                 # PGN/hash vectors, crypto vectors, openapi.json
```

---

## 6. Quickstart

Every step below is a thin wrapper over a library call, so the CLI, tests and
services exercise the same code path.

The hosted six-miner testnet is available at
`http://app.proofofchess.com:8645`. The quickstart below starts
local processes so you can change code without depending on it; use the hosted
URL as `--node` or `SCCP_NODE` when you want the shared deployment instead.

```bash
git clone git@github.com:chessproofofwork/somecryptochessproject.git
cd somecryptochessproject
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Create a wallet (writes an encrypted keyfile)
sccp wallet new --network testnet --out alice.key

# Download a pinned Stockfish (verifies the archive SHA-256 first)
python scripts/fetch_engine.py --list
python scripts/fetch_engine.py --engine stockfish-19 --dest ./bin

# Verify a PGN offline: replays every move and prints the canonical game hash
sccp verify pgn game.pgn --network testnet

# Run the matchmaking relay with a static roster file.
# --witness-key makes it sign the clock receipts; --round-seconds opens a round
# on that interval (0 or omitted disables the scheduler); --node makes it move
# onto each later epoch's beacon/roster as the chain opens it.
sccp matchmaker run --config relay.json --store ./relay-state.json \
    --witness-key relay.key --round-seconds 900 --node http://127.0.0.1:8645

# Or take the roster from the chain, with no relay.json roster:
sccp matchmaker run --roster-source chain --node http://127.0.0.1:8645 \
    --store ./relay-state.json --witness-key relay.key --round-seconds 900

# Verify a win proof offline against a public context document
sccp verify proof proof.json --context context.json --network testnet

# Spin up a node, a relay and four mock miners, and mine ten blocks
sccp devnet up --miners 4 --blocks 10 --engines mock

# Run an independent clock witness beside the relay's own witness key. The
# stack bootstrap registers three clock witnesses; this one audits the relay
# and serves a co-signed bundle that `sccp miner run --witness-url` can use when
# the relay cannot produce one.
sccp --passphrase-file ./stack/passphrase witness run --network testnet \
    --key ./stack/keys/witness-2.key \
    --relay-witness-key-file ./stack/keys/witness-1.pub \
    --relay http://127.0.0.1:8646 --node http://127.0.0.1:8645

# Serve a full node (chain in ./data/chain.sqlite, API on port 8645).
# Testnet and mainnet need a drand round to open an epoch, so the node fetches
# and verifies one from --drand-url (default: the quicknet endpoint) and serves
# it at GET /v1/drand/{round} for miners with no egress. A node that cannot
# reach drand stalls at the boundary rather than mining an un-attested beacon;
# --drand-url '' declares that acceptable. Devnet runs with drand off.
sccp --data-dir ./data node run --network testnet --port 8645

# Read that node's chain from the same data directory
sccp --data-dir ./data chain info --network testnet
sccp --data-dir ./data chain blocks --limit 5 --network testnet
sccp --data-dir ./data chain account sccpt1... --network testnet
sccp --data-dir ./data chain verify --network testnet

# Fund this wallet from the public faucet and check its balance. Both read the
# account from the node: no sync and no --data-dir needed.
sccp faucet send --network testnet --to sccpt1... --amount 1000
sccp wallet balance --network testnet --key alice.key

# history walks the adopted chain, so it still reads the data directory
sccp --data-dir ./data wallet history --network testnet --key alice.key

# Register the wallet as a miner and commit availability for the epoch ahead
sccp --data-dir ./data miner register --network testnet \
    --key alice.key
sccp --data-dir ./data miner availability --network testnet \
    --key alice.key --max-games 3
sccp --data-dir ./data miner reveal --network testnet \
    --key alice.key --nonce-secret <the-hex-from-the-previous-step>

# Run an engine miner against a relay (repeat for bob.key, with another engine).
# --relay-witness-key is the relay's witness public key (hex): with it the miner
# verifies the relay's clock receipts and submits a flag it wins as a
# timeout_claim to --node (the default; use --no-submit-timeout-claims to keep the
# claim local). --nonce-secret-file makes the miner commit and reveal its own
# availability each epoch, so the roster keeps growing without a manual
# `miner availability` run.
sccp miner run --network testnet \
    --key alice.key \
    --nonce-secret-file alice.nonce \
    --engine-path ./bin/stockfish-macos-universal \
    --relay http://127.0.0.1:8646 \
    --node http://127.0.0.1:8645 \
    --relay-witness-key <relay-witness-public-key-hex>

# The whole testnet stack (node, relay, bootstrap, three clock witnesses,
# four fixed Stockfish seats and two traffic-owned role seats)
docker compose up --build

# Play a timed relay match yourself, by hand: solo mode builds the relay and one
# mock miner in-process, so the clocks, receipts and auto-flag are the real ones.
# Solo is an off-chain protocol demo: no node, no proof, no block.
python scripts/play_miner.py                     # you are white; SAN or UCI moves
python scripts/play_miner.py --pgn-out game.pgn   # also keep the relay's PGN
python scripts/play_miner.py --color black --engine stockfish-19 \
    --engine-path ./bin/stockfish-macos-universal
# …or build/reuse a devnet chain, play on it and mine the win proof into a block.
# The game is written to ./data-play/chain.sqlite; serve it afterwards with
# `sccp --data-dir ./data-play node run --network devnet`.
python scripts/play_miner.py --on-chain
python scripts/play_miner.py --on-chain                 # re-run: resumes that chain
python scripts/play_miner.py --on-chain --games 3       # three games, three blocks
python scripts/play_miner.py --on-chain --chain-dir ./my-play-data --color auto
python scripts/play_miner.py --on-chain --fresh         # discard that chain
# …or the same game on the shared chain: testnet parameters, five-block epochs
python scripts/play_miner.py --on-chain --network testnet --chain-dir ./data-play-testnet
# …or take a seat on a relay that is already serving, with your own keyfile
python scripts/play_miner.py --relay http://127.0.0.1:8646 --key alice.key

# Export every game in a node's latest block as PGN, with a manifest.json.
# The exporter reads the node API, so start `sccp node run` in another terminal
# first; it must serve the same chain you played on (`--data-dir ./data-play
# --network devnet`). Without `--block` it asks that node for its tip, so a
# node left on another chain exports that chain's genesis instead. `--block`
# may name any other height or hash, e.g. block 5 for the second game.
python scripts/export_block_games.py --node http://127.0.0.1:8645 --out ./games
python scripts/export_block_games.py --block 5 --out ./games   # game 2 on a resumed chain
```

For a step-by-step walkthrough — including the settlement report, resuming the
chain, starting the node on the right data directory and troubleshooting a
`block 0 (0 games)` export — see
[`docs/guides/PLAY_AND_EXPORT.md`](docs/guides/PLAY_AND_EXPORT.md).

The wallet and miner guides are separate. All of them are indexed, with what
each one needs and where it ends, in [`docs/README.md`](docs/README.md):

| Guide | What it is for |
| --- | --- |
| [`guides/INSTALL.md`](docs/guides/INSTALL.md) | install the CLI, choose a node, the `--network` rule |
| [`guides/CREATE_A_TESTNET_WALLET.md`](docs/guides/CREATE_A_TESTNET_WALLET.md) | keyfile, faucet, balance — the short path |
| [`guides/CREATE_YOUR_OWN_CRYPTO.md`](docs/guides/CREATE_YOUR_OWN_CRYPTO.md) | register a variant token, wait for it, transfer it, open a pool |
| [`guides/OPEN_A_WALLET.md`](docs/guides/OPEN_A_WALLET.md) | the full keyfile, mnemonic and restore reference |
| [`guides/SEND_COINS.md`](docs/guides/SEND_COINS.md) | fund, transfer, fees and settlement |
| [`guides/PLAY_AND_EXPORT.md`](docs/guides/PLAY_AND_EXPORT.md) | play on-chain and export the block's games |
| [`guides/EXPLORE_THE_CHAIN.md`](docs/guides/EXPLORE_THE_CHAIN.md) | build the web app and read the explorer and wallet |
| [`setup/RUN_A_DEVNET.md`](docs/setup/RUN_A_DEVNET.md) | a whole devnet from source, step by step |
| [`setup/RUN_A_TESTNET_MINER.md`](docs/setup/RUN_A_TESTNET_MINER.md) | relay, engine miner, clock witness, registration, availability |
| [`guides/TEST_DEVNET_BRIDGE_DEX.md`](docs/guides/TEST_DEVNET_BRIDGE_DEX.md) | bridge, DEX and Chess960 end to end |
| [`guides/TEST_TESTNET_BRIDGE.md`](docs/guides/TEST_TESTNET_BRIDGE.md) | Sepolia ETH, `EthHtlc` deployment and a testnet bridge swap |

The browser wallet, native DEX and trustless ETH↔SCCP HTLC bridge are implemented.
The same user actions are available from the CLI under `sccp dex` and
`sccp bridge`; the node, relay and miners remain operator processes.
[`docs/design/BIG_PICTURE.md`](docs/design/BIG_PICTURE.md) records the design
and the remaining work (the optional federated `wETH` asset, more bridge chains
and an external audit of `contracts/EthHtlc.sol`).

To put the six-miner testnet on a GCP VM and connect the deploy workflow, see
[`docs/setup/GCP_RESOURCE_SETUP.md`](docs/setup/GCP_RESOURCE_SETUP.md).
The current deployment is published at `http://app.proofofchess.com:8645`; the
workflow connects to the VM over SSH
through the apex name (`sccp@proofofchess.com`). Moving a deployment to
a new project or domain -- the cutover that produced those names -- is
[`docs/setup/DOMAIN_MIGRATION.md`](docs/setup/DOMAIN_MIGRATION.md).

Once it is deployed, the pages change tense: [`docs/operations/`](docs/operations/README.md)
is what to do when something is wrong with it -- the triage table, the severity
model, and one runbook per failure ([`CHAIN_STALLED.md`](docs/operations/CHAIN_STALLED.md),
[`DATA_LOSS.md`](docs/operations/DATA_LOSS.md), [`TLS_AND_DNS.md`](docs/operations/TLS_AND_DNS.md),
[`DEPLOY_FAILURES.md`](docs/operations/DEPLOY_FAILURES.md)) alongside the
[`RUNBOOK.md`](docs/operations/RUNBOOK.md) for the stack itself.


The apex `https://proofofchess.com/` is a static project overview. The explorer
and wallet are one app deploy on `https://app.proofofchess.com`: nginx serves the
built bundle with `/v1` and `/relay` proxied onto that origin, because the node
sends no CORS headers. A Caddy terminator in front holds one certificate per
name. The hamburger menu in the top-left corner switches between the explorer,
the wallet, the DEX and the bridge by hash route (`#/`, `#/wallet`, `#/dex`,
`#/bridge`), so the unlocked key stays in the tab. The legacy Play route
(`#/play`, and its old `#/wallet/play` alias) is hidden, unsupported, and kept
only so older bookmarks resolve; it is not part of the app's feature set. See
[`docs/setup/EXPLORER_DEPLOYMENT.md`](docs/setup/EXPLORER_DEPLOYMENT.md).

A session never starts at move 1: the relay plays the book line the beacon draws
for the match and hands you the position after it, so the script opens by
printing that line (`opening  1. e4 c6 2. d4 d5 3. exd5 cxd5 4. c4 Nf6`), the
board it left and the move number you are on, and it numbers every move it
reports (`you played 5.Nc3`, `opponent played 5...g5`). `--seed` derives the
beacon, so a different seed is a different opening; `--engine-seed` makes a
given mock opponent replay the same moves.

`--on-chain` bootstraps its own chain in process: `devnet` by default (one-block,
one-second epochs), or `testnet` with `--network testnet`, which is the
same game on the shared chain's parameters and a much longer wait between epochs.
The first run bootstraps `--chain-dir` (default
`./data-play`); later runs **resume that chain** at its next epoch, and
`--games N` plays several games in one sitting. `--fresh` is the explicit reset.
The chain has three funded opponent miners, so the demo keeps the shape of a
mainnet roster; because the beacon alone pairs, two consecutive proofs may seat
the same opponent. `--color auto` takes whichever seat the pairing deals you.
When the game ends the script co-signs the result with the engine, turns the
relay transcript into a `WinProof` and mines it with the production block
builder; the final report prints the block height, proof id and the `node run`
command that serves the chain. The mined block also carries the availability
and reveal transactions that make the *next* game's epoch matchable. A draw, a
time forfeit (the claim-transaction path is not wired into this demo), a game
under the network's proof minimum (30 plies — fifteen moves a side — on testnet),
or a result the engine will not co-sign produces no block, and the report says
why. Opponent strength is irrelevant to that rule: a loss to a strong engine
still mines the winner's proof, while a draw or a flag has no ordinary co-signed
winner.

`--json` works on every command (`sccp --json chain info`, `sccp --json devnet
up`, ...) and prints one machine-readable document; `miner run --iterations N`
stops after `N` relay polls, which is how the CLI tests drive it.

---

## 7. Current status and next work

Protocol v1 and the testnet release are complete. The reference implementation
includes the wallet and keyfile tooling, the chess proof pipeline, the timed
relay, the ledger and consensus rules, the node and gossip layer, the unattended
miner, the funded six-miner testnet with an automated deploy path, and a web
explorer, in-tab wallet, DEX and bridge (`src/web`). The legacy `#/play`
route remains reachable but is unsupported and is not advertised.

The work that remains is operational and economic rather than foundational:

- run a persistent public testnet and publish a 72-hour soak report;
- add metrics and alerting;
- work out how a small roster stays live when the beacon alone pairs: with no
  anti-rematch window, measure how often a mainnet-sized roster leaves a seat
  unmatched and how binding the quota really is;
- harden storage, peer networking, the drand feed, faucet limits and miner/relay
  resilience;
- complete the audit, economic review and mainnet go/no-go decision.

The prioritized list, acceptance criteria and improvement areas are in
[`docs/design/IMPLEMENTATION_PLAN.md`](docs/design/IMPLEMENTATION_PLAN.md).

---

## 8. Security model and caveats

- **Chess is not a VDF.** Game outcomes depend on engine strength, opening
  randomness and hardware. The cost model is economic, not cryptographic.
- **Legality is cheap.** A legal PGN can be fabricated in microseconds. The
  security comes from co-signed match certificates, beacon-derived pairings and
  the win-weighted finality - in that order.
- **Move quality is not checked at all.** A proof is valid if the game replays;
  how well it was played never enters validation. A bad engine prices itself out
  by losing, and no panel is asked to judge intent.
- **Sybil resistance is economic.** The beacon-chosen pairing, the
  availability/reveal fees and the win-weighted finality raise the cost of
  self-play; they do not make it impossible. The fees are themselves sponsored
  for a zero-balance identity, so the binding constraint is the network's fee
  volume rather than an attacker's capital -- §3.3 works the argument through,
  and [ONBOARDING.md](docs/design/ONBOARDING.md) §7 states what that does and
  does not bound. The funder/subnet/ASN clustering signals are reportable off
  chain and are deliberately never chain state, and nothing in consensus steers
  a pair away from a rematch
  ([WHITEPAPER §10.5](docs/design/WHITEPAPER.md#105-collusion-signals-reported-off-chain-never-acted-on)).
- **Finality is a win-weighted checkpoint, not a signature by one operator.**
  An epoch-boundary block becomes final once roster seats holding 2/3 of the
  eligible weight attest to it, where a seat's weight is
  `max(finality_min_weight, wins)` - the games it has actually settled, not
  capital it once locked, with the floor at 0 on mainnet and testnet so an
  identity that has won nothing carries no weight (`chain/finality.py:
  eligible_weights`); the chain refuses a
  conflicting heavier branch below that height, and contradictory attestations
  burn the signer's unvested rewards and reset its weight. Liveness still depends
  on enough weight attesting: a small or offline roster reports a lag and waits.
  The mechanism is unaudited and has not run on mainnet.
- **Reward variance is high.** Draws earn nothing, so a miner wins maybe one
  game in five against a peer; individual miners may wait a long time between
  payouts, and pooling is an open question.
- **Testnet coins have no value.**
- **License.** This repository is released under the Unlicense. Stockfish is
  GPLv3; this project invokes engine binaries as separate processes and never
  links or redistributes them. `scripts/fetch_engine.py` downloads pinned builds
  at the user's request.

---

## 9. Development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

make check         # ruff check + format --check + mypy + pytest
make test          # pytest (unit + property; mock engines only)
make cov           # whole-package report with the 85% gate
make cov-gate      # crypto/ and serialization.py must stay >= 95% covered
make test-all      # adds integration/e2e; skips if Stockfish is absent
make dist-check    # build sdist+wheel and run `twine check --strict` (twine>=7)
make devnet        # in-process node + relay + mock miners
make stack         # write the docker-compose stack and validate the file
make container-e2e # build the image and run live HTLC, transfer, DEX and miner-payout tests (Docker)
```

Real-engine tests are marked `engine` and deselected by default:

```bash
python scripts/fetch_engine.py --engine stockfish-19 --dest ./bin
pytest -m engine tests/integration          # or SCCP_STOCKFISH=/path/to/stockfish
```

Requirements: Python 3.11+ (developed against 3.13), `python-chess`, `glicko2`,
`pydantic`, `fastapi`, `uvicorn`, `httpx`, `typer`, `cryptography`, `bech32`,
`mnemonic`, `rich`, with `pytest`, `pytest-asyncio`, `hypothesis`, `ruff` and
`mypy` for development. Real-engine tests need a Stockfish binary; see
`scripts/fetch_engine.py`.

### Chess core

The chess pipeline is import-light and engine-free until you ask for one:

```python
from pathlib import Path

from sccp.chess.engines import MockEngine
from sccp.chess.gameplay import play_game
from sccp.chess.openings import book_for
from sccp.chess.pgn import validate_pgn
from sccp.config import TESTNET

game = validate_pgn(Path("game.pgn").read_bytes(), params=TESTNET, require_win=True)
print(game.game_hash, game.result, game.termination, game.plies)

opening = book_for(TESTNET).select(beacon=bytes(32), match_id="demo")
raw = play_game(MockEngine(seed=1), MockEngine(seed=2), params=TESTNET, opening=opening)
print(raw.pgn)
```

`validate_pgn` enforces the 18 required sccp headers, replays every move with
`Board.is_legal`, checks the result and termination against the board, and hashes
only `(network, start position, SAN list, result)`. The opening book and engine
pins are described in [`docs/design/PROTOCOL.md`](docs/design/PROTOCOL.md).

### Matchmaking and proofs

Beacons and pairings are pure functions, so a relay cannot invent either:

```python
from sccp.protocol.beacon import compute_beacon
from sccp.protocol.pairing import RosterEntry, pair

beacon = compute_beacon(
    network="testnet",
    epoch=3,
    block_hash="ab" * 32,
    reveals=revealed_beacon_entries,
)
matchups = pair(
    [RosterEntry(address="sccpt1...", max_games=3)],
    bytes.fromhex(beacon.hash),
    network="testnet",
    epoch=3,
    round_number=0,
    rounds_per_epoch=3,
)
```

Certificates commit both seats, colours, opening and engine fingerprints; both
seats sign before the first move and again on the result. `sccp matchmaker run`
serves the relay (`POST /v1/matches/{match_id}/join|move|resign|result`,
`GET /v1/matches/{match_id}/receipts`), keeps the certificate's clock, signs a receipt for
every accepted move and flags a clock that reaches zero, and a JSON store
survives restarts. `sccp verify proof` re-checks the certificate, pairing,
beacon, signatures and PGN offline, and it verifies a drand-attested beacon with
the quicknet key pinned in `sccp.protocol.drand`. Testnet and mainnet produce
drand-mixed beacons, so that pinned key is what a verifier uses there; a devnet
beacon carries `drand_used = 0`, which needs no verifier.

### The ledger, wallets and blocks

The chain core is a library; the node daemon wraps it. Genesis, transactions,
blocks, fork choice and storage all work in-process.

```python
from sccp.chain.chain import Chain
from sccp.chain.mempool import Mempool
from sccp.config import DEVNET
from sccp.miner.block_builder import BlockBuilder
from sccp.wallet.service import WalletService

chain = Chain.from_genesis_file("devnet", "genesis/devnet.json")
wallet = WalletService(DEVNET, chain.state, chain=chain)
print(wallet.balance(miner_address).total)

mempool = Mempool(params=DEVNET, tip_state=chain.state, book=chain.book)
builder = BlockBuilder(params=DEVNET, chain=chain, mempool=mempool, keypair=miner_keys)
built = builder.build_and_append(timestamp=chain.tip.block.header.timestamp + 1)
```

Every state transition is a signed transaction validated in a fixed order
(schema, network, signature, nonce, balance, type rules, size) and applied by one
function, so the mempool and block connection cannot disagree. Blocks carry one
coinbase, ordinary transactions and exactly `wins_required` win proofs; their
`state_root` is recomputed from the state the block produces, and fork choice
adopts the heaviest chain by cumulative work, returning orphaned payloads to the
mempool on a reorg. SQLite storage keeps canonical block JSON plus periodic
snapshots, and a restart replays from the last snapshot rather than trusting it.
`timeout_claim`/`timeout_dispute` settlement and clock-witness slashing
live in `src/sccp/chain/timeout.py`; genesis documents in `genesis/*.json` are
regenerated by `scripts/make_genesis.py`. Wire formats are in
[`docs/design/PROTOCOL.md`](docs/design/PROTOCOL.md).

### The node, gossip and the miner daemon

The node and the miner are libraries with thin HTTP/CLI edges, so a whole
network can run in one process without opening a port.

```python
from sccp.devnet import run_devnet

summary = run_devnet(miners=4, blocks=10)
print(summary.height, summary.tip_hash, len(summary.proofs))
```

A node is `sccp.node.service.NodeService`: a `Chain`, a `Mempool`, a peer table
and a transcript cache. It serves the protocol API through
`sccp.node.app.create_app(service)` (blocks by height or hash, accounts, epochs
and beacons, difficulty history, games, matches, transcripts, mempool,
transaction/proof submission, gossip and peers) and speaks gossip through
`sccp.node.p2p`: envelopes are signed in the `sccp/v1/gossip` domain over
network, kind, payload and sender, deduplicated by content id, fanned out to a
random subset of peers and never back to the sender. A peer that serves garbage
collects failures and is banned for five minutes; a block whose parent is
unknown waits in the orphan pool without penalty. `sync_from` pulls missing
heights in order and adopts the heavier branch.

The app documents itself: `/openapi.json` is the generated schema, `/docs` is
Swagger UI grouped into node, chain, ledger, chess and DeFi, and `/redoc` is the
same schema as a single scrollable reference. On the testnet the two pages are
<http://app.proofofchess.com:8645/docs> and
<http://app.proofofchess.com:8645/redoc>.
`https://app.proofofchess.com/docs` is the explorer, because nginx proxies only
`/v1/` to the node. Both pages load their assets from a CDN, so a browser
without internet access sees a blank page; the JSON needs nothing.

`sccp.miner.engine_miner.EngineMiner` is the unattended half: one `run_once()`
performs at most one relay-visible action per match, so a caller owns the
pacing. It joins certified matches, replays the opponent's moves from the
relay's transcript view, signs its own moves with a receipt for the clock,
co-signs results once it can rebuild them, announces proofs only for games it
won and only after the transcript matches its board, and refuses anything it
cannot reproduce — a changed certificate, an unreproducible result, a transcript
with another game hash, or a match it was not seated in. Timeout claims are
assembled only from witness receipts plus a verified flag, and drawn clocks are
never traded for a signature.

`sccp devnet up` wires the three together with devnet parameters: coins are
funded from the faucet, registration/availability/reveal are signed
transactions, the relay is the production `Matchmaker` behind its real HTTP API,
miners are `EngineMiner`s with seeded `MockEngine`s, and the node mines with the
production `BlockBuilder`. Two seeded engines can shuffle forever, so the devnet
resigns the side to move after 60 plies; resignation is a consensus-valid result
both seats co-sign, so a run always ends with real proofs. Bootstrap is
consensus-defined: blocks up to `bootstrap_end_height` may be empty, which is
exactly the window funding, registration and availability need, so the first
matchable epoch is 3; past it a block needs `wins_required` proofs or, failing
that, one transaction -- a proofless *heartbeat* block mints no subsidy and the
builder puts exactly one transaction in it, so pending ledger work turns into
one block per transaction instead of one block for the lot, which is what lets an
epoch end without proofs. `tests/unit/test_devnet.py` asserts the run reaches
the requested height and that two runs produce the same tip hash.

The CLI is the whole operator surface: `node run` serves the API and
pull-syncs from `--peer` URLs at startup, `miner run` is the unattended loop
(with `--iterations` for scripted runs), `miner register|availability|reveal`
sign the on-chain lifecycle, `wallet balance|send` ask `--node` for the account
(falling back to `--data-dir`), `wallet history` and
`chain info|blocks|account|verify` read the ledger in `--data-dir`, and
`faucet send` is the public test faucet. Every command takes `--json` and is a
thin wrapper over a library call, so the same behaviour is exercised in-process.

Two tests pin the parts a unit test could otherwise drift from:

- `tests/unit/test_api.py` compares the OpenAPI schema against
  `tests/fixtures/openapi.json` (prose and the package version are stripped), so
  a new route, field or status code has to be accepted on purpose with
  `scripts/make_openapi_fixture.py`;
- `tests/e2e/test_local_network.py` runs two nodes under uvicorn on real
  loopback ports, partitions them, and checks they converge on the same tip, and
  that a signed envelope crosses the wire.

`tests/e2e/test_testnet_resilience.py` adds the drills a long-lived testnet
needs: node and relay restarts, two-sided partition healing, a heavier-branch
reorg with mempool rebroadcast, SQLite full-disk/read-only failures, clock skew
at the future and median-time bounds, replayed blocks/transactions/receipts, and
the mempool, gossip-cache and peer-ban bounds.

`docker-compose.yml` (with `Dockerfile` and `deploy/`) runs the same software as
one node, one relay, a deterministic bootstrap, three clock witnesses, four fixed
Stockfish seats and two traffic-owned role seats on testnet. `deploy/README.md`
explains the stack and its published keys,
[`docs/operations/RUNBOOK.md`](docs/operations/RUNBOOK.md) covers operations and
[`docs/setup/TESTNET_DEPLOYMENT.md`](docs/setup/TESTNET_DEPLOYMENT.md)
documents the merge-to-deploy workflow and its monthly cost. When the deployed
stack misbehaves, [`docs/operations/`](docs/operations/README.md) is the triage
index and the per-failure runbooks.


### Releasing

Publishing is automated by [`.github/workflows/publish.yml`](.github/workflows/publish.yml):

1. Bump the version in `pyproject.toml` **and** `src/sccp/version.py`; the
   workflow refuses to publish if the two disagree or if the tag does not match.
2. Add a `CHANGELOG.md` entry, run `make check`, commit, then tag `vX.Y.Z` and
   push the tag.
3. Create a GitHub **release** for that tag. Publishing the release builds the
   sdist and wheel, re-runs lint/typecheck/tests, runs `twine check --strict`
   (twine 7+ — current hatchling emits `Metadata-Version: 2.5`, which twine 6
   cannot read), smoke-tests the wheel in a clean venv, and uploads to PyPI with
   [Trusted Publishing](https://docs.pypi.org/trusted-publishers/) (OIDC — no
   API token is stored in the repository). Releases marked as pre-release are
   never uploaded to PyPI.
4. TestPyPI dry run: Actions → **publish** → *Run workflow* with
   `repository: testpypi`.

One-time setup: on PyPI (and TestPyPI) add this repository as a trusted
publisher for `sccp` with workflow name `publish.yml` and environment name
`pypi` (`testpypi`).

## 10. License

Public domain, via the [Unlicense](LICENSE).

