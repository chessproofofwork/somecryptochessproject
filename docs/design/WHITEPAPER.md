# somecryptochessproject

## Chess as proof of work

**Whitepaper for protocol v1 · reference implementation 0.80.13 · December 2026**

> **Scope.** This document explains how the current reference implementation
> works end to end: identity, chess proofs, matchmaking, the ledger, consensus,
> networking, storage and operation. It is descriptive, not normative. The
> wire formats and consensus rules are specified in
> [`PROTOCOL.md`](PROTOCOL.md); next steps and improvement areas are in
> [`IMPLEMENTATION_PLAN.md`](IMPLEMENTATION_PLAN.md). If this whitepaper and
> `PROTOCOL.md` disagree, `PROTOCOL.md` wins.
>
> **Status.** Protocol v1, the timed relay and the four-miner testnet (two
> standard seats, two Chess960) are implemented. So are the variant
> assets (Chess960/C960), the constant-product
> DEX and the ETH↔ZQWX hash-lock bridge, which are exercised on devnet and
> testnet. Mainnet parameters exist, but no
> mainnet has been launched or audited. Testnet and devnet coins have no value.

---

**Contents**

1. [Abstract](#1-abstract)
2. [The problem and the thesis](#2-the-problem-and-the-thesis)
3. [Design goals and non-goals](#3-design-goals-and-non-goals)
4. [System model](#4-system-model)
5. [The life of a block](#5-the-life-of-a-block)
6. [Identity, addresses and wallets](#6-identity-addresses-and-wallets)
7. [Canonical encoding and hashing](#7-canonical-encoding-and-hashing)
8. [The chess proof layer](#8-the-chess-proof-layer)
9. [Epochs, availability and the beacon](#9-epochs-availability-and-the-beacon)
10. [Pairing and the opening](#10-pairing-and-the-opening)
11. [The match protocol and clocks](#11-the-match-protocol-and-clocks)
12. [Win proofs and verification](#12-win-proofs-and-verification)
13. [The ledger: accounts, assets and transactions](#13-the-ledger-accounts-assets-and-transactions)
14. [Blocks, difficulty and fork choice](#14-blocks-difficulty-and-fork-choice)
15. [Node, gossip, sync and storage](#15-node-gossip-sync-and-storage)
16. [Economics, security and residual risk](#16-economics-security-and-residual-risk)
17. [Current status and roadmap](#17-current-status-and-roadmap)
18. [Operating the reference implementation](#18-operating-the-reference-implementation)
19. [Glossary](#19-glossary)
20. [References](#20-references)

---

## 1. Abstract

`somecryptochessproject` is a cryptocurrency prototype in which the scarce
resource behind block production is **winning chess games against another
miner**, not evaluating SHA-256 repeatedly. Miners run ordinary UCI chess
engines. A public commit/reveal beacon fixes the epoch's roster and determines
who plays whom, with which colour, from which opening. The two seats sign a
match certificate, play a real clocked game, and co-sign the result. The winner
turns that transcript into a `WinProof`. A block is valid only when its miner
presents the required number of valid, unique, non-duplicated wins from earlier
epochs (zero during the bootstrap window), together with a normal signed
transaction body and a correct state commitment.

The design separates three kinds of work:

- **Chess work** is the expensive, adversarial part. It produces a winner and a
  replayable PGN.
- **Ledger work** is cheap and deterministic: signatures, nonce ordering,
  balance arithmetic, Merkle roots and hash targets.
- **Quality work** is not part of the protocol at all. Reference-engine analysis
  was once sampled and adjudicated on chain; that layer was removed because a
  chain cannot tell a deliberately lost game from a badly played one. What a
  proof carries is the game itself — PGN, signatures, commitments, clock
  evidence — so anyone can replay it and form their own view. See
  [`PROTOCOL.md` §9.2](PROTOCOL.md#92-why-quality-is-not-arbitrated-on-chain).

The result is a complete, testable prototype of a different proof-of-work
economy, not a claim that chess is a verifiable delay function or that the
system is mainnet-ready. Chess strength, opening choice and hardware make the
cost model economic rather than cryptographic. Sybil resistance comes from
fee-only registration, pairing constraints, uniqueness rules and the cost of
running two strong engines, not from a mathematical proof that two identities
are independent.

---

## 2. The problem and the thesis

### 2.1 The waste in hash-based proof of work

Hash-based proof of work is a lottery. Miners buy hardware, consume electricity
and race to find a nonce whose hash falls below a target. The winning hash has
no use outside securing the ledger. The security budget is real, but the
computation is otherwise discarded.

The thesis of this project is that the lottery ticket can be a **game of
skill**. If a block requires verified wins against independent opponents, then
the work spent producing a block is chess search: a computation that is
adversarial, reproducible as a record, and interesting in its own right.

### 2.2 What makes the substitution hard

A legal PGN is nearly free to fabricate. Anyone can write down a four-move
checkmate or copy a famous game. Legality alone is therefore worthless as work.
The protocol must also establish:

1. **Who played.** The two seats are registered identities with Ed25519 keys.
2. **That the game was assigned.** The pairing, colours and opening must be the
   deterministic output of public epoch data, not a private arrangement.
3. **That both sides participated.** A certificate is signed by both seats, and
   a result normally carries both result signatures.
4. **That the game is new.** The canonical game hash must not already be on the
   chain, and the proof id must be unique.
5. **That the winner is entitled to claim.** The proof must name the block
   miner as winner, come from an ended epoch's roster, respect the claim window,
   and carry the right evidence for its termination.
6. **That the game was not trivial.** A minimum ply count is enforced, so a
   one-move claim cannot pass for a game.

The first six are implemented as consensus rules. Move quality is deliberately
not among them: a game record cannot distinguish "lost on purpose" from "lost
badly", and any rule that tried would price honest weak engines out of the roster
while a colluding pair, holding both seats, still produced a decisive game. The
protocol therefore pays the winner of a valid proof and lets the scoreboard rank
engines; [`PROTOCOL.md` §9.2](PROTOCOL.md#92-why-quality-is-not-arbitrated-on-chain)
records the analysis.

### 2.3 The honest security statement

A valid proof says:

> A registered keypair, paired by public randomness with another registered
> keypair, signed a certificate for a legal game, played the moves in the PGN,
> and the recorded winner can be reproduced from those moves and signatures.

It does **not**, by itself, prove that the two keypairs are controlled by
different people, that both engines played honestly, or that the moves were
strong. Self-play remains the central economic attack. The project raises its
cost with beacon-chosen pairing, per-identity uniqueness, co-signatures, the
requirement to run two strong engines and the wins a seat needs before it carries
finality weight -- not with a bond, since identity creation is sponsored
(`docs/design/ONBOARDING.md` §7); it does not claim to eliminate the attack.

---


## 3. Design goals and non-goals

### 3.1 Goals

- **Use real chess.** Board state, move generation, legality, SAN, PGN and UCI
  control come from `python-chess`; the project writes no chess rules.
- **Make verification deterministic.** Serialization, hashing, addresses,
  beacon derivation, pairing, opening selection, transaction application and
  block validation are exact functions of public data.
- **Check cheap things first.** Signatures, hashes, replay and uniqueness are
  consensus checks. Expensive engine analysis is not.
- **Do not trust the relay.** The relay is a courier and clock observer. Any
  node can recompute the pairing from the beacon and roster, and every signed
  object is verified against registered keys.
- **Settle stalls without the loser's cooperation.** A 10+0 clock, witness-
  signed move receipts and a timeout claim let a winner prove a flag.
- **Keep the ledger conventional.** An account model, Ed25519 signatures,
  integer amounts, nonce ordering, Merkle commitments, a mempool, SQLite
  persistence and cumulative-work fork choice.
- **Ship testnet and devnet first.** Network ids and address prefixes isolate
  chains, and devnet is fully deterministic for tests.

### 3.2 Non-goals for v1

- A GUI, chess engine or analysis product.
- Anonymity, privacy or confidential transactions.
- Smart contracts, NFTs or a general virtual machine. The DEX and the bridge are
  fixed consensus transaction types (sections 13.7 and 13.8), not deployed code,
  and nothing on the chain executes a program supplied by a user.
- Light clients and SPV proofs (header/state roots are reserved for later).
- Mining pools, delegated mining or reward sharing.
- A production P2P stack with NAT traversal; v1 uses HTTP gossip and pull-sync.
- A cryptographic Sybil-resistance proof.
- Audited security or a launched mainnet.

### 3.3 Design principles

1. **Do not reinvent chess.**
2. **Deterministic where it matters.**
3. **Cheap checks before expensive checks.**
4. **No trusted matchmaker.**
5. **Testnet first, protocol changes are versioned.**

---

## 4. System model

### 4.1 Components

```text
                         signed certificate / moves
  +-------------+  HTTP   +-------------+  HTTP   +-------------+
  | engine      | <-----> | matchmaker  | <-----> | other miner |
  | miner       |         | / relay     |         | engine      |
  +------+------+         +------+------+         +-------------+
         |                       |
         | signed tx / proof     | signed transcript, receipts
         v                       v
  +-------------+   gossip   +-------------+   pull-sync   +-------------+
  | full node   | <--------> | peer node   | <-----------> | peer node   |
  | chain+pool  |            | chain+pool  |               | chain+pool  |
  +------+------+            +-------------+               +-------------+
         |
         | SQLite
         v
  +-------------+
  | chain store |
  +-------------+
```

| Component | Responsibility | Trust boundary |
| --- | --- | --- |
| Wallet | Holds an encrypted Ed25519 or hybrid Ed25519 + ML-DSA-65 key, derives an address, builds and signs transactions | The user trusts their own keyfile and passphrase |
| Miner | Registers, commits availability, plays engine moves, co-signs results, builds proofs and blocks | Other nodes verify every claim; an invalid miner only wastes its own work |
| Matchmaker / relay | Derives matchup sessions, relays signed moves, runs the clock, stores transcripts and witness receipts | Not trusted for pairings, results or time; its output is recomputable or signed |
| Clock witness | Signs move and flag receipts with a registered key | Consensus checks a quorum and bans equivocation; testnet uses one witness |
| Full node | Validates and stores blocks, maintains mempool and peer state, serves the API | Peers revalidate everything; a bad node cannot make an invalid block valid |
| Peer | Gossips transactions, proofs and blocks; serves blocks for pull-sync | Content-addressed ids and full validation; failures affect only peer score |
| Faucet | Sends testnet/devnet coins from a published deterministic key | Test networks only; mainnet has no faucet |
| Ethereum bridge | Two hash-locked legs: the SCCP one is consensus, the other is an `EthHtlc` contract on the one chain its network may bridge to | Every node validates the SCCP leg; the ETH leg is a deployment fact published by `GET /v1/bridge`, and no node trusts a third-party RPC |

### 4.2 Trust assumptions

- **Keys are private.** A stolen wallet key is a stolen identity. There is no
  key recovery beyond the mnemonic backup.
- **Genesis is pinned.** Network parameters contain a genesis hash. A node
  refuses a genesis document that does not hash to it.
- **Chess rules are the library's.** Protocol v1 pins the `python-chess` 1.11
  behaviour line. Changing that library's PGN semantics is a consensus change.
- **Clocks are observed, not derived.** The chain cannot see wall-clock time at
  sub-second resolution. It relies on registered witnesses for flags and verifies
  their arithmetic and signatures offline.
- **Move quality is not part of the proof.** A structural proof is not a claim
  about how well the chess was played, and the chain does not attempt to judge
  it. See [section 16](#16-economics-security-and-residual-risk).

### 4.3 Network isolation

There are three parameter sets:

| Network | Purpose | Address prefix | Genesis |
| --- | --- | --- | --- |
| `testnet` | Public, valueless integration network | `sccpt1...` | Pinned testnet genesis with a faucet allocation, a seeded ZQWX/C960 pool and a completed SCCP HTLC |
| `mainnet` | Reserved production parameters | `sccp1...` | Pinned mainnet genesis with no premine: every coin is a mined subsidy |
| `devnet` | Deterministic in-process tests and demos | `sccpt1...` | Pinned deterministic genesis with a faucet allocation |

The network id is inside transaction hashes, game hashes, certificates,
gossip signatures and block headers. A testnet object cannot be replayed on
mainnet merely by changing a URL.

---


## 5. The life of a block

### 5.1 Heights and epochs

Heights are zero-based and every block is in exactly one epoch:

```text
epoch(e)        = floor(height / epoch_length)
epoch_start(e)  = e * epoch_length
epoch_end(e)    = (e + 1) * epoch_length - 1
```

Genesis is height 0. Testnet uses five-block epochs, mainnet uses twenty and
devnet uses one. Epoch arithmetic is pure integer arithmetic; no block times
enter it.

### 5.2 The bootstrap window

A fresh chain cannot immediately contain a win proof. Availability for a match
must be committed `availability_lead` epochs before the match, a reveal must
follow, the epoch must end, and only then can a proof be mined. Both testnet and
mainnet use `availability_lead = 2`. Epoch 2 is the first *nominal* matchable
epoch, but the bootstrap rule reserves one more epoch before demanding proofs:
the first realizable roster epoch is treated as epoch 3, and the first
proof-bearing block is in epoch 4.

The chain encodes that fact as:

```text
bootstrap_end_height = max(epoch_end(first_matchable_epoch + 1),
                           coinbase_maturity + 1)   if bootstrap_covers_maturity
required_proofs(h)   = 0                      if h <= bootstrap_end_height
                       wins_required          otherwise
```

The boundary is a pure function of network parameters and height. It cannot be
extended by a miner, and every node computes the same value. During bootstrap,
miners do normal hash sealing and may include transactions, but no chess proof
is required. This lets the faucet, registrations, availability commits and
reveals enter the ledger before the first match can be claimed.

The second term of the maximum is the one that matters on a chain with no
premine. A roster is built from `register`, `availability` and `reveal`
transactions; every transaction pays a fee; and the only balance such a chain can
pay one with is a coinbase older than `coinbase_maturity`. The first coinbase is
credited at height 1 and is spendable at `1 + coinbase_maturity`, so on mainnet
the first spendable ZQWX appears at height 101 while the epoch schedule alone
would stop the exemption at 79: 21 blocks that owe three proofs, at a height
where nobody on the chain can afford the transactions that produce one. Mainnet
therefore runs a 101-block window and mints 5,050 ZQWX prooflessly rather than
3,950. Testnet and devnet allocate a faucet at genesis, so a fee is payable from
height 0 and they keep the epoch bound (19 and 3); `bootstrap_covers_maturity` is
the parameter that records which of the two a network is.

Past the boundary a block owes `wins_required` proofs, with one strictly
unprofitable exception: a block may carry **zero** proofs if it carries
**exactly one** transaction, and such a *heartbeat* block mints no subsidy (it
still collects its transaction's fee). Without it a chain can deadlock: settled
proofs are spent once, a two-miner roster plays fewer games than an epoch has
blocks, and if no block may be added then the availability and reveal
transactions that rebuild the roster can never be mined, so no proof can ever
exist again. Skipping proofs never pays, so the exemption cannot be farmed; it
only lets a chain leave a state it could not otherwise leave. A heartbeat also
earns only its seal work in fork choice, never the `k * 65536` chess term
(section 14.6), so a chain of them cannot outrun a chain that carries proofs.

Exactly one transaction is a consensus rule, not a builder policy, and it
matters. Blocks are the chain's clock, so an epoch of `epoch_length` blocks can
only end if the ledger can supply `epoch_length` blocks' worth of work. Packing
the whole mempool into a single proofless block spends the same work while
producing one block, which is how a proofless epoch stalls one block short of
its end until another transaction arrives; the validator rejects it.

The same arithmetic bounds a *proof* block. It already is one of the epoch's
blocks, so the reference builder keeps one pending transaction in reserve for
each block the epoch has left and adds only the surplus (the epoch's last block
flushes the rest, and `max_block_bytes` still caps the body). Packing the pool
into proof blocks spends the epoch's work without buying the epoch's blocks: a
run with four transactions and three proofs per epoch can then run dry before
the boundary whose blocks make the next epoch's proofs settleable, and the chain
cannot advance past that boundary until another transaction arrives. During the
bootstrap window, where no proofs are owed, the builder carries the whole pool
instead, because the deploy scripts seed those blocks offline one scripted height
at a time.

### 5.3 The epoch cycle

For a typical epoch `e`:

| Phase | When | What happens |
| --- | --- | --- |
| Availability commit | Epoch `e - 2` | A registered miner signs `available` for epoch `e` with a nonce commitment and game quota |
| Reveal | Epoch `e - 1` | The miner reveals the nonce from the commit; the pair is stored in state |
| Beacon | First block of epoch `e` | Header carries `beacon_hash`, derived from the parent hash and every valid commitment/reveal pair for `e` |
| Matchmaking | During epoch `e` | Any party deterministically pairs active roster members and derives colour and opening from the beacon |
| Play | During or after epoch `e` | Seats exchange signed certificate and moves; the relay records clock receipts |
| Proof eligibility | Epoch `e + 1` and later | A winner may put the game's proof in a block until the claim window closes |

Availability and reveal are separate transactions, not header fields. State
stores the commitment and quota per `(miner, epoch)`, the revealed nonce per
`(miner, epoch)`, and the engine fingerprint on the account. A commitment
without a reveal contributes nothing to the beacon and does not make the miner
matchable.

### 5.4 End-to-end timeline

```text
height 0            bootstrap: faucet, registrations, first commitments
epoch e-2           availability for e is posted on-chain
epoch e-1           reveal for e is posted on-chain
first block of e    beacon(e) = H(network, epoch, parent_hash, valid e reveals)
                    pairing = f(beacon, roster, match_id)
epoch e             certificate, 10+0 game, signed moves, result, receipts
epoch e+1           winner builds WinProof and includes it in a candidate block
                    nodes verify proof, transactions and state root
                    cumulative work selects the branch
```

The miner is not obliged to include a proof in the first eligible block. It can
hold a proof until the claim window closes, which allows batch mining, recovery
from an offline node, or waiting for a better chain tip.

### 5.5 One block, step by step

From the miner's point of view, producing a block at height `h` looks like
this:

1. **Read the parent state.** Confirm the network, height and parent hash, and
   select the difficulty schedule for `h`.
2. **Select proofs.** Gather locally held `WinProof`s that are still inside the
   claim window, unique, not already spent, and from a valid ended epoch.
3. **Select transactions.** Pull fee-paying transactions from the mempool in a
   deterministic order, including `coinbase` accounting and the miner's own
   operations.
4. **Apply.** Execute each transaction against a copy of the parent state,
   checking nonces, balances, bonds and type-specific rules. Add the coinbase
   reward and maturity.
5. **Commit.** Build the body Merkle root over the coinbase txid, transaction
   txids and proof ids, then compute the post-state account root.
6. **Seal.** Search a 64-bit `seal_nonce` such that the header hash has at least
   the scheduled number of leading zero bits. The seal is separate from the
   chess work; on devnet and testnet the initial seal difficulty is zero.
7. **Publish.** Wrap the block in a signed gossip envelope and announce it. The
   node may also receive it through `POST /v1/blocks`.

Every node that receives the block repeats steps 1, 3, 4 and 5 and checks step
6. No node trusts the miner's claimed state root or work.

Step 3 is a policy, not a rule -- a block body that passes step 4 is valid
whatever its order -- and in a proofless epoch it decides whether the network
can play at all. Such a block carries one transaction, and a seat needs two
blocks (an availability, then its reveal) to reach the next roster, so the
reference builder ranks work whose window closes first, then the roster pair of
one variant (its two seats' availability and reveal), then the weighed variant's
seats -- standard chess, the only variant whose wins fill a block's quota -- then
any other variant's roster work, then ordinary traffic; a sender is ranked by its
queue head, so the order a miner signs a seat's transactions in is the order a
builder sees them. Which variant holds the pair is read from the chain and not
from the pool: the turn goes to the variant that has waited longest since it last
held a seat, and it stays with standard chess while standard's roster is short of
the seats a proof-carrying epoch needs, so a crowd of token variants cannot move
it. A variant holds the turn for one commitment round trip, and the rotation is
what lets a variant that has fallen off the roster come back, since a rule that
gave the focus to whoever is ahead would hand it to the same variant for ever.
Admission protects the same work: at the pool's byte cap a queue of ordinary
traffic is evicted before any queue that holds a seat's availability or reveal.

---


## 6. Identity, addresses and wallets

### 6.1 One key, one identity

Every participant is a keypair. The public key is 32 bytes and private
operations use the 32-byte seed. A participant may instead hold a *hybrid*
Ed25519 + ML-DSA-65 key (1985 bytes, scheme byte `0x01` prepended) whose address
is a version-1 program (6.5). There is no account registry keyed by email,
username or validator slot. An address is derived from the public key and a
network id:

```text
address_program = 0x00 || first20(H("sccp/v1/address", {
    "network": <network_id>,
    "public_key": <32-byte key as lowercase hex>
}))
address = bech32(<hrp>, address_program)
```

Version byte `0` means Ed25519. The hash covers the network, so the same key has
different addresses on mainnet and testnet. The human-readable prefixes are
`sccp1...` and `sccpt1...` respectively. Addresses are 21-byte (Ed25519) or
33-byte (hybrid) bech32 programs, not SegWit witness programs.

The first transaction from an address reveals its full public key. Subsequent
transactions may omit it; `resolve_public_key` accepts the key from state or
from the transaction, and `check_sender_key` makes sure both agree. This keeps
addresses short without losing self-authentication.

### 6.2 Keyfiles

`sccp wallet new` writes a JSON keyfile containing the version, scheme, network,
address, public key, KDF parameters, cipher parameters, nonce and ciphertext. The
master seed is encrypted with AES-256-GCM under a key derived by scrypt (default
`N = 2^17`, `r = 8`, `p = 1`). The header is authenticated as associated data, so
editing the address, network or KDF fields breaks decryption. The file stores no
plaintext seed and the CLI never prints it.

There is one keyfile version: `version: 2` with `"scheme": "ed25519-mldsa65"`.
It holds the hybrid public key blob and one 32-byte master seed that derives both
halves through HMAC-SHA-256 labels, so a mnemonic restores both. The passphrase
minimum is 12 characters because one passphrase protects two schemes. A version-1
(Ed25519-only) document, or a different `scheme`, is refused rather than upgraded
in place.

A 24-word English BIP-39 mnemonic is a lossless backup of the 32-byte seed:

```text
sccp wallet export-mnemonic --key alice.key
sccp wallet import-mnemonic --out alice-restored.key
```

The mnemonic is not an HD wallet. It restores exactly one keypair, not a tree of
derived accounts. Passphrases are read from an interactive prompt, from
`--passphrase-file` (mode 0600, first line used), or from
`SCCP_WALLET_PASSPHRASE`; they are not accepted as a plain command-line
argument.

### 6.3 Amounts and nonces

Amounts are integer base units, never floating point. One coin is
`100_000_000` units. A transaction has a strictly increasing `nonce` per sender.
The chain requires the exact next nonce. The mempool validates against a
projected state, so a transaction may depend on an earlier pending transaction
from the same sender, but two transactions cannot occupy the same
`(sender, nonce)`. Replays and double spends are rejected. A transfer specifies
`to`, `amount`, `fee`, and optionally the sender's public key. The fee is paid
to the miner through the coinbase transaction. There is no floating fee market:
the protocol enforces a minimum and miners choose what to include.

### 6.4 Transaction signing

The signed payload is not the JSON document as sent. It is:

```text
body = {version, network, type, sender, nonce, payload, fee}
digest = H("sccp/v1/tx", body)
signature = Ed25519.sign(seed, digest)
txid = digest
```

The `public_key` and `signature` fields are outside the signed body. A verifier
resolves the sender's key, rebuilds the body, checks the signature and computes
the txid. Canonical serialization is what makes this safe: object key order,
integer encoding and byte escapes are fixed by the serializer, not by the JSON
producer.

A transaction signs the same `digest` with both halves (6.5). Its `signature` is
the 6748-hex blob `0x01 || ed25519_sig(64) || mldsa65_sig(3309)`, and the
transaction is valid only if both halves verify over the scheme-tagged digest.
There is no other signature shape on the ledger.

### 6.5 One post-quantum identity

Every account has a version-1 address over the complete 32-byte digest:

```text
address_program = 0x01 || H("sccp/v1/address", {
    "network": <network_id>,
    "algorithm": "ed25519-mldsa65",
    "public_key": <1985-byte blob as lowercase hex>
})
address = bech32(<hrp>, address_program)
```

The full digest (not the earlier 20-byte truncation) keeps 128-bit preimage
security under Grover's quadratic speedup, and the algorithm name inside the hash
means a future scheme is a new version rather than a guess. A transaction is
always signed by both halves, so a quantum attacker who forges the Ed25519 half
alone still has to break ML-DSA-65.

The high-volume streams stay on the cheap half. Moves, clock receipts and gossip
envelopes are Ed25519-signed, and every claim about them is anchored by a hybrid
signature over a commitment to the stream (6.6): `move_commitment` inside the
cross-signed result, and witness checkpoints inside refused-result evidence. That
is what makes a quantum attacker unable to forge a game result, not just a spend.

---

### 6.6 Stream commitments

A chess game is 300–400 plies. A 3374-byte signature per ply would make a game a
megabyte, and evidence out of that would not fit in a transaction. The protocol
signs the *stream* instead of every leaf:

```text
root_0     = 00 * 32
root_{i+1} = SHA-256("sccp/v1/commitment" || 0x00 || root_i || canonical_json(leaf_i))
leaf       = {network, match_id, seat, ply, san}
```

The fold is a single SHA-256 chain over canonical JSON, so any implementation with
`sha256` and a canonical encoder reproduces it — the web bundle ships it. Both
seats put the resulting `move_commitment` inside the result payload they hybrid
sign, so one signature covers every ply. When a seat refuses to sign, a registered
clock witness hybrid-signs a `StreamCheckpoint` over the same root, and that
checkpoint is the evidence; a per-ply Ed25519 signature is never presented as a
claim on its own.

Clock evidence uses the same construction over receipt leaves: a bundle carries at
most 64 consecutive receipts (a suffix ending at the flag, anchored by the first
receipt's absolute clock values) plus one witness checkpoint over the window and
the flag. That is what keeps the largest transaction near 55 KiB inside the
128 KiB cap, and it closes the old overflow that a 400-ply claim hit even with
Ed25519-only signatures.

## 7. Canonical encoding and hashing

### 7.1 Why canonical bytes matter

Two honest nodes must never disagree because one emitted `{"a":1,"b":2}` and
the other `{"b":2,"a":1}`. Every hash in the system is therefore taken over a
canonical representation with sorted object keys, no insignificant whitespace
and exact integer encoding. Hashes and keys travel as lowercase hex.

The implementation uses Pydantic models at the edges and canonical JSON for
committed bytes. Domain-separated hashing prevents a signature for one kind of
object from being replayed as another:

```text
H(domain, payload) = SHA-256(domain_utf8 || 0x00 || canonical_json(payload))
```

| Domain | Committed object |
| --- | --- |
| `sccp/v1/address` | Network and public key |
| `sccp/v1/beacon` | Epoch beacon |
| `sccp/v1/beacon-commit` | Availability commitment |
| `sccp/v1/block` | Reserved block-document namespace |
| `sccp/v1/certificate` | Match certificate |
| `sccp/v1/clock` | Clock receipts and evidence bundle |
| `sccp/v1/game` | Canonical game record |
| `sccp/v1/gossip` | Gossip envelope |
| `sccp/v1/header` | Block header |
| `sccp/v1/match` | Match id |
| `sccp/v1/move` | Match move |
| `sccp/v1/opening` | Opening reference |
| `sccp/v1/pair` | Pairing score |
| `sccp/v1/proof` | Proof identity |
| `sccp/v1/result` | Match result |
| `sccp/v1/tx` | Transaction body and txid |

The serializer rejects an unregistered domain, so a typo cannot silently create
a parallel hash namespace.

### 7.2 Merkle commitments

The block body commits to one ordered list: the coinbase txid, then each
transaction txid, then each proof id. This single root is `merkle_root` in the
header. The state root is a binary radix trie over `sha256(key)`: a leaf commits
to `tag 0x00 || key || 0x00 || canonical JSON`, a branch to
`tag 0x01 || depth || skipped-bit count || skipped bits || left || right`, and an
empty subtree to 32 zero bytes, so a leaf's position follows from its own key
and an update rewrites one path instead of the ledger. The roster root commits
to each matchable miner's public key and `max_games` as a sorted fold. Merkle
leaves use tag byte `0x00` and position key, internal nodes use tag byte `0x01`,
and an empty tree has a fixed root.

The header does not commit to a full block size or to the PGN bytes themselves;
it commits to the body ids and the post-state root. The full proof, including its
PGN, is carried in the block and validated on receipt. PGN text is retained by
the relay and miner, and the chain's proof record commits to its game hash.

### 7.3 Determinism boundaries

Deterministic: address derivation, txid, proof id, game hash, beacon, pairing,
opening choice, state transition, Merkle roots, difficulty schedule and fork
choice.

Not deterministic across implementations: wall-clock measurements, engine
search results beyond the chosen move, relay scheduling, peer discovery order
and the order in which independent nodes learn about equal-work branches. The
protocol never makes consensus depend on those.

---


## 8. The chess proof layer

### 8.1 The board is the source of truth

All game logic delegates to `python-chess`. A standard game starts from the
ordinary initial position, while a chain-registered token may pin a legal start
`FEN` at registration and every game of that token starts there. Moves are
replayed one at a time; every move must be legal on the live board, and SAN is
regenerated from that board rather than trusted from the submitted PGN. The
final board must agree with both the `Result` and `Termination` headers.

Accepted proof terminations are:

| Termination | Evidence expected |
| --- | --- |
| `checkmate` | Board is checkmate; result names the winner |
| `resignation` | Board has no terminal position; side to move resigned; result names the other side |
| `time_forfeit` | Clock evidence says the flagged seat reached zero and the claimant did not |
| `draw` | Valid for transcripts, but never for a `WinProof` |

`*`, `max-plies` and `unfinished` are not proof-grade. A clocked game that
reaches `max_plies` without a terminal result is a draw for the relay's
purposes and cannot be turned into a win proof.

### 8.2 Required PGN metadata

A proof-grade PGN must carry these tags:

```text
Event, Site, Date, Round, White, Black, Result, Termination,
MatchID, Epoch, RoundNumber, SeatWhite, SeatBlack,
EngineWhite, EngineBlack, OpeningID, OpeningHash,
TimeControl, Rules
```

`Rules` must match the variant the proof names: `chess` for a standard game, or
`chess960` for a Chess960 game, whose PGN also carries `SetUp "1"`, a
Shredder-FEN `FEN` and `Variant "Chess960"`. A token with a pinned start carries
`SetUp "1"` and its canonical `FEN` too. `TimeControl` is
`<initial>+<increment>` in seconds for a Fischer clock, `<initial>+<delay>d` for
a delay clock, or `<initial>+0` for sudden death. A token that omits a clock
defaults to `10+0`, and every registration fixes its own clock at registration.
The shipped C960 token carries the clock of the standard event it plays beside —
the sudden-death ten minutes every network plays, testnet's included — so
neither variant's seats flag below the proof floor the other is held to.
`MatchID`,
epoch, round, seats, engines, opening id, opening hash and time control are
checked against the match certificate, so a proof cannot silently describe a
different game. Variations are rejected when a certificate is supplied.

### 8.3 Canonical game identity

A game is identified by its moves and result, not by PGN formatting:

```text
game_hash = H("sccp/v1/game", {
    "network": <network_id>,
    "start_fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
    "san_list": [...],
    "result": "1-0" | "0-1" | "1/2-1/2"
})
```

A Chess960 game hashes the same way with its own `start_fen` (one of the 960
legal positions, in Shredder-FEN) and an added `"variant": "chess960"`, so a
shuffled game can never collide with the standard one that happens to reach the
same moves. A token with a pinned start uses that canonical FEN and its variant
name in the same payload, so two tokens that reach an identical move list from
different positions still have different game hashes.

Headers, comments, clock annotations and move-number formatting are excluded.
Two PGNs with the same canonical moves and result on the same network produce
the same game hash. This is what the chain stores and what the uniqueness rule
uses. Text that no hash covers is not carried either: a PGN is its transcript,
and the validator refuses comments, annotations and variations outright.

### 8.4 Minimum length

A proof must have at least the settled variant's `min_plies` half-moves. The
floor is a network parameter per variant: testnet plays a fifteen-move floor (30
plies) for both its standard variant and its Chess960 token, mainnet's ZQWX runs
the same 30, and mainnet's pinned Chess960 token keeps the 20 plies it was
generated with. A game that ends earlier gets `low_ply = True`, and
`validate_pgn` with `require_win=True` rejects it.

No termination is exempt. A flag below the floor used to be accepted as a proof
with `low_ply` set, on the reasoning that a clock can genuinely run out before
move 20; on testnet that made a stalled clock the cheapest win on the chain, and
the chain filled with 3- and 4-ply "wins". A short flag is now a no-show: the
relay abandons the game and counts it against the stalling seat rather than
awarding a win, and no chain can settle one, because the replay refuses the
proof. The block layer still requires that `low_ply` be truthful, so a short
game cannot masquerade as a normal checkmate win.

Minimum length is not a quality measure. It merely prevents a one-move
"game" from being used as a proof. A pair of colluding engines can still play a
long, weak game; v1 does not try to detect that, because a game record cannot
distinguish it from honest weakness. Only the win/loss column prices it.

### 8.5 Opening book

The shipped book lives in `data/openings.json` and is also packaged with the
wheel. Each packaged-book line has a stable index, a name and a legal SAN prefix
of at most 12 plies. A chain-registered token may pin a legal start `FEN` and/or
declare its own opening line of up to 40 plies (20 full moves), which is enough
to start from a chosen position and certify a middle-game prefix before the
engines take over. Token lines replay from the pinned FEN when present. The book
is replayed and validated when loaded; an illegal or malformed line is a startup
error, not a runtime surprise.

Selection is a pure function:

```text
index = int.from_bytes(SHA256(beacon || "opening" || match_id)[:8], "big")
        mod number_of_lines
opening_hash = H("sccp/v1/opening", {book_version, line_id, moves})
```

Both seats must follow the chosen line exactly until it ends, then play freely.
The certificate binds `opening_id` and `opening_hash`, and PGN validation checks
the prefix. Because the beacon is public and the match id is unique, neither
seat can choose a favourable opening after seeing the pairing.

### 8.6 Engines and fingerprints

An engine is anything that implements the small UCI subset used by the miner:
`uci`, `isready`, `ucinewgame`, `position`, `go`, and `bestmove`, plus optional
`setoption`. The reference implementation provides:

- **MockEngine** — deterministic move selection for devnet and unit tests.
- **ScriptedEngine** — plays a supplied script, used to construct exact
  transcripts.
- **External UCI** — the `UciEngine` wrapper spawns a real UCI binary, configures
  options, parses `bestmove`, and terminates the process cleanly.

Registration can carry an engine fingerprint: the SHA-256 of the engine binary
for a real engine, or a hash of its configuration for mock and scripted engines.
The fingerprint is metadata for operators and for rating a miner's history; v1
consensus does not require a particular engine, and "pinned Stockfish" is a
target policy rather than a currently enforced rule. An engine that returns an
illegal move loses the game by protocol, so lying about strength does not help a
miner.

### 8.7 What a transcript contains

A complete match transcript contains:

- the signed `MatchCertificate` (network, match id, epoch, round, seats,
  colours, engine fingerprints, opening id/hash/moves, time control);
- the ordered signed moves, each with seat and ply;
- the signed result record (`GameResult`) with game hash, plies, termination and
  one or two signatures as appropriate;
- clock evidence: witness-signed move receipts plus a final flag receipt for a
  time forfeit;
- optionally the original PGN text with the required headers.

The PGN is convenient for humans and for `sccp verify pgn`; the proof record's
authority comes from the hashes and signatures, not from the text formatting.

---


## 9. Epochs, availability and the beacon

### 9.1 Why commit and reveal

If miners simply announced "I am available for epoch e", a miner could wait for
everyone else's announcements and then choose whether to play, or manipulate a
matchmaker. Commit/reveal removes that option. The miner first posts a hash of a
random nonce, then reveals the nonce. The pair is fixed before the beacon is
known, and anyone can recompute the beacon from on-chain data.

### 9.2 Transactions

```text
availability_payload = {
    "epoch": e,
    "max_games": maximum games this miner accepts,
    "commitment": 32-byte hash,
    "public_key": optional full key
}
reveal_payload = {
    "epoch": e,
    "nonce": 32-byte value
}
```

The commitment is domain-separated and bound to the miner address and epoch;
because the address already commits to the network, it cannot be replayed on
another network. The reveal must open it. A commitment without a reveal is
ignored for roster and beacon purposes. A miner may update its engine fingerprint
without changing identity.

### 9.3 Matchable roster

At the first block of epoch `e`, the parent state defines the roster. A miner is
matchable when it:

1. has a standing, active registration;
2. posted a valid availability commitment for `e` within the lead window;
3. revealed the nonce during epoch `e - 1`;
4. is not banned at the epoch's opening height.

The roster is fixed when the epoch opens; quota exhaustion later in the epoch
affects pairing, not membership.

Each roster entry commits to the miner's public key and `max_games`. The roster
root is part of the header, although the header also carries the beacon, so a
light client could later reconstruct matchmaking from committed data.

### 9.4 Beacon derivation

For epoch `e`, the first block uses the parent block hash and the valid revealed
commitments for `e`:

```text
digest = SHA256(
    "sccp/v1/beacon" || 0x00 || network || 0x00 || u64(epoch)
    || parent_hash
    || concat(sorted(commitment || nonce for each valid reveal))
)
B_e = SHA256(digest || drand_signature)   if drand is used
B_e = digest                              otherwise
```

Entries are sorted as byte strings, so reveal order never matters. Every block
in epoch `e` must repeat the same `beacon_hash`; a different value is invalid.
Epochs before the first matchable epoch have no beacon at all and commit the
zero hash. A miner whose reveal is missing is withheld from the roster and
contributes nothing to `B_e`.

A miner cannot change a nonce after committing, but the last unrevealed identity
can see earlier reveals and the parent hash before deciding whether to reveal.
Withholding changes the set of entries that produce `B_e`, and an operator with
many identities has more selection power. This is bias by participation, not by
grinding an open nonce. drand closes that gap by mixing a value nobody on the
chain controls into every beacon: `drand_chain` is a network parameter, so
mainnet and testnet run quicknet and devnet runs without it to keep its fixtures
deterministic. On a drand network the block that opens an epoch carries
`drand_round` and a 48-byte `drand_signature`, the round is derived from the
parent's median time past (`(mtp - genesis_time) // 3 + 1` on quicknet), and a
node that sees a boundary without a signature the pinned key accepts rejects the
block. The verifier is in `protocol/drand.py` and `sccp verify proof` uses it, so
an attested beacon is checkable offline. A drand outage delays the next epoch
boundary; it never silently falls back to a drand-less beacon.

### 9.5 Beacon properties and limits

- **Public:** every node can recompute it from stored transactions.
- **Epoch-bound:** the same inputs cannot produce a different beacon at another
  height.
- **Post-commitment:** miners choose availability before they see the result.
- **Not unbiasable:** a last revealer can bias the entry set by revealing or
  withholding. The drand mix-in is what removes that lever, and mainnet and
  testnet require it.
- **Not a VDF:** the beacon is not proof of elapsed time, and it does not make
  chess search sequential.

---

## 10. Pairing and the opening

### 10.1 Pairing is a deterministic function

There is no server that chooses opponents. Given the epoch's roster and beacon,
anyone derives the same matchups. For round `r`, each active miner gets an
ordering key:

```text
score(miner) = SHA256(
    "sccp/v1/pair" || network || beacon || u64(round) || address
)
```

Miners are sorted by `(score, address)`. The algorithm walks the sorted list and
pairs neighbours while quotas remain. The hard constraints are distinct
addresses and remaining game quota; there is nothing else. An odd miner at the
end sits the round out.

Nothing else steers a pair, which is what keeps the pairing verifiable: a
verifier recomputes exactly what a relay produced from the same roster, beacon
and round. Earlier revisions swapped on a shared funder, subnet or ASN — facts
only a node could derive — and that turned a diversity nicety into a liveness
bug: the chain could not reproduce a pairing it never saw the reason for, so it
refused the proof, and two honest miners behind one host or one
funding wallet were enough to make a round unsettleable. Pairing is now the
beacon's alone (section 10.5).

Match ids are:

```text
match_id = H("sccp/v1/match", {
    "network": network,
    "epoch": epoch,
    "round": round,
    "seats": [sorted_address_a, sorted_address_b]
})
```

The opening is deliberately absent, because the match id is an input to opening
selection. The certificate later binds the chosen opening id and hash.

### 10.2 Colour

For a fixed match:

```text
digest = SHA256(beacon || "color" || match_id)
white = seat_a if int.from_bytes(digest[:8], "big") & 1 == 0 else seat_b
```

Both seats derive the same answer. Neither can choose colour or rename a game
after the pairing is known.

### 10.3 Opening selection

The opening is selected from the certified book using the beacon and match id,
as described in [section 8.5](#85-opening-book). Both seats must play the same
prefix, and the certificate commits to the book version, line id, move list and
opening hash. Because the line is selected from public randomness, a player
cannot pick an opening after learning the opponent. The cost is that both
engines may be out of book quickly; that is intentional, because the game
should become real chess, not a memorised draw.

### 10.4 Roster liveness and the honest limit

Pairing needs at least two active miners with compatible availability. If only
one is available, no match can be formed and no proof can be produced. The
protocol stalls rather than lowering its requirements. That is a liveness
property, not a safety failure: an empty or tiny network simply stops producing
proof-bearing blocks until enough miners participate. Testnet and devnet avoid
this during development by running several local miners.

The pairing rules reduce, but do not prove, independence. Two identities can
still pair with each other if the beacon selects them. The fee-paid registration
and the cost of operating two engines are economic friction, not cryptographic
separation.

### 10.5 Collusion signals: reported off chain, never acted on

The beacon stops anyone from choosing an opponent, but it cannot tell that two
identities belong to one operator. The facts that could separate them exist
outside the chain: who paid for an identity, which network an operator's host
sits on, and which transit provider carries it. Those facts are worth
**publishing**. They are not worth letting a relay steer a pairing with, and this
is the section that explains why the design says so twice.

The signals are derivable from what is already public:

- **funder** — the sender of the first inbound `transfer` to an address that is
  not the network's faucet. That is normally the top-up that funded the
  registration fee, so it names the account that bought the identity. Faucet grants are excluded on
  purpose: on a testnet every account is funded by the same faucet, and counting
  it would make the whole roster look like one operator.
- **subnet** and **asn** — where the operator says its miner runs, and which
  transit provider that is. Neither is on the chain any more (section 13.3), so an
  indexer that wants them collects them out of band, from the operator or from a
  relay's published config.

A dashboard can put those beside a registered identity and say "these four keys share
a funding wallet", which is a true and useful statement. What this design refuses
to do is let that statement change who plays whom, because the pairing is what
consensus recomputes. An earlier revision did exactly that: a node projected a
funder, subnet and ASN onto the roster it served, the relay swapped seats to
separate them, and the chain — which never saw those labels — recomputed a
different matchup and refused the proof. The diversity nicety cost liveness: the
round produced games nobody could settle, and the trigger was as ordinary as two
honest operators sharing a host or funding from the same wallet, which in a small
roster is the normal case. Since the targeted operator is a minority by
construction, the feature punished precisely the situation it was meant to defend.

So pairing is the beacon's, and nothing else. Everything else is reportable:

1. **A node cannot derive it reproducibly.** A subnet depends on DNS answers and
   on where an operator's host really is; an ASN depends on a table that ships
   with the software. Two honest nodes with different resolvers, different DNS
   answers or different table versions disagree.
2. **A consensus rule that read it would fork.** The proof rules recompute the
   pairing exactly (section 12.2), so one divergent label would change which
   proofs a node accepts.
3. **It is a third-party dataset with a maintenance life.** Registry assignments
   change and hosting ranges move; the table is versioned software. Consensus
   cannot own a value that has to be updated like a package.
4. **It is a label anyone can change for a few dollars.** Permanence buys nothing
   when the input is spoofable, and committing it would freeze an uninformative
   claim into history and publish each operator's coarse network location to
   every reader forever.

The honest description of what the protocol guarantees is therefore narrow:
**pairing is unpredictable and verifiable**, not "self-play is forbidden". A
split operator still meets itself whenever the beacon selects it. The fee-paid
registration and the cost of running two engines are economic friction, not
cryptographic separation.

For contrast, everything the chain does commit is something it can re-derive from
its own history: the beacon, the roster's addresses with their public keys, quotas
and variants (`roster_root`), account
state including engine fingerprints (`state_root`), every settled proof with its
PGN, certificate and clock or move evidence, and the finality checkpoint. Sections
[13](#13-the-ledger-accounts-assets-and-transactions) and
[14.1](#141-header) enumerate them.

---

## 11. The match protocol and clocks

### 11.1 Sessions

A matchmaker instance maintains a session per match. The session holds the
certificate, the board, the clock, ordered signed moves, witness receipts and
the result. The relay exposes endpoints to join, fetch the session, submit a
move, resign or agree a draw, fetch the transcript and fetch receipts. The
transport is HTTP for v1; messages are signed objects, not bearer-token
commands.

### 11.2 The certificate

A `MatchCertificate` binds:

- network;
- match id, epoch and round;
- white and black addresses;
- white and black engine fingerprints;
- opening id, opening hash and the exact book moves;
- the chess variant, which fixes the `Rules` header, the start position and the
  pool the seats were paired in;
- time control;
- both seats' start signatures.

Both seats sign the canonical certificate payload. The relay refuses to start
until both signatures verify. The signatures are over the certificate, not over
a relay-generated session token, so the same certificate can be checked offline.
The built-in v1 control is 10 minutes per seat with no bonus, but a registered
token fixes its own clock and a network may override its standard entry —
testnet gave each seat twenty minutes for one release (0.80.5), while its proof
floor sat at forty plies, and went back to ten when the floor returned to
fifteen. The three protocol forms are:

```text
TimeControl(initial_ms = 600_000, increment_ms = 0)              # sudden death
TimeControl(initial_ms = 600_000, increment_ms = 5_000)          # Fischer increment
TimeControl(initial_ms = 600_000, delay_ms = 5_000)              # per-turn delay
TimeControl(initial_ms = 5_400_000, increment_ms = 0,            # FIDE periods
            first_period_moves = 40,
            periods = (TimeControlPeriod(moves = 20,
                                         initial_ms = 1_800_000,
                                         increment_ms = 30_000),))
```

### 11.3 Starting the clock

The clock starts when the second valid start signature is accepted and the relay
has played the book line. The side to move on the resulting board is to move
(White normally, Black if the opening ends after an odd ply). Only that side
spends time. The certified opening is never charged to either clock, but its
plies count toward FIDE period boundaries: a boundary the opening already
crossed credits its `initial_ms` to both clocks before the first timed turn.
A move deducts

```text
max(0, elapsed_ms - lag_grace_ms - delay_ms)
```

from the mover, adds the period's increment and switches turns. When the move
reaches a period boundary, that period's `initial_ms` is added to both clocks
after the mover's increment; it is added time, not a clock reset. If the
deduction would leave zero or less, the move is rejected and the side to move
is flagged. `lag_grace_ms` defaults to 250 ms and is capped at 1,000 ms. It is a
relay policy that is recorded in network parameters; it is not part of the game
hash. A clock that is stopped after the game ends freezes its displayed values.

### 11.4 Moves

Each move is a signed object containing at least the match id, ply, seat and SAN
(or a canonical move representation). The relay checks:

1. the signature belongs to the seat whose turn it is;
2. the ply is exactly the next ply;
3. the SAN is legal on the relay's board;
4. the certificate and match id agree;
5. the clock has not already expired.

The relay then applies the clock and records the move. A move that arrives after
the flag is rejected; it cannot be used to rescue an expired clock. A move that
is legal but loses does not become invalid: chess legality and game outcome are
separate.

### 11.5 Move receipts and the clock witness

The relay is the live clock, but it is not trusted as the final authority. For
each accepted move it obtains a signed `MoveReceipt` from one or more witness
keys. A receipt commits to the match, ply, seat, receipt kind, remaining clocks
and receive time. Witness keys are registered on-chain, bond-free.

A quorum of receipts is required for on-chain clock evidence. Mainnet reserves a
quorum of three; testnet uses one so that local operation is practical. The
key that equivocates can be removed from the quorum; there is no witness bond. The relay
stores receipts in order and serves the bundle to either seat.

### 11.6 Ending a game

The result record contains the match id, network, ply count, result, game hash
and termination. The normal path is a co-signed result:

- both seats sign the same result record (`GameResult`);
- the relay checks that the board, game hash and result agree;
- the transcript is complete and either seat can build a proof if it won.

Special cases:

- **Checkmate without the loser's co-signature.** The winner's signed final
  move plus the certificate is sufficient to replay the mate. The loser cannot
  escape by refusing to sign a position that is already checkmate.
- **Resignation or agreed draw.** Both signatures are required. A unilateral
  "I resign" message is not a proof until the result protocol records it.
- **Time forfeit.** A co-signed result can still carry a `time_forfeit`
  termination with clock evidence. If the flagged seat refuses to sign,
  settlement uses a `FlagReceipt` and the timeout-claim path below. A flag
  before the variant's `min_plies` proves nothing (8.4): the relay abandons
  that game as a no-show and the chain refuses the proof.
- **Disconnect or refusal before a terminal position.** The game remains
  unfinished. It produces no win proof unless one side can prove a flag.

### 11.7 Timeout claims, disputes and slashing

The intent is that a winner never needs the loser's cooperation to settle a
flag. The pieces are:

1. **Flag evidence.** A witness-signed `FlagReceipt` says the flagged seat has
   zero milliseconds and the claimant has positive time, at the ply immediately
   after the claimant's last signed move.
2. **Bond-free claim.** The claimant submits a `timeout_claim` with the
   certificate, the last move and the receipt bundle. The claim is gated by its
   fee and its witness quorum, not by capital, and it opens a dispute window.
3. **Dispute.** The accused may submit `timeout_dispute` with its signed move at
   exactly the next ply, a witness-signed `MoveReceipt` for that move and a
   hybrid `receipt` checkpoint, before the deadline. It locks
   `timeout_dispute_bond` (10 ZQWX on the shipped networks) and cancels the
   claim for its answer window. An offline-forged move has no witness receipt.
4. **Answer.** The claimant may submit `timeout_answer` carrying flag evidence
   at the same ply whose witness-signed `received_at_ms` is no later than the
   disputed move receipt's. That proves the game was already flagged when the
   move arrived, so the move was never accepted: the dispute is baseless, its
   bond is burned and the claim is restored. Otherwise the dispute stands, the
   bond is returned after the answer window, and the claim cannot finalise. A
   match allows only **one claim attempt**, so the claim cannot be re-opened.
5. **Finalisation.** If no valid dispute arrives, a proof with
   `time_forfeit` references the claim and finalises it.
6. **Witness pay.** Finalising pays the witnesses whose flag receipt settled the
   claim a slice of the block's mined subsidy (`witness_time_forfeit_share_bps`,
   10% by default), taken out of the miner's coinbase so total issuance is
   unchanged. A custom token's forfeit pays its witnesses the same slice of that
   token's mint, in the token. Stalling is **self-punishing**: the flagged seat
   loses the game and earns nothing, so there is **no separate slash** and no
   bond to seize.
6. **Witness equivocation.** Two conflicting signed receipts from the same witness
   are `slash_evidence`. The equivocator forfeits its unvested coinbase earnings
   (`Account.immature`) and its finality weight (`miner_stats.wins`, with
   `miner_stats.token_wins` alongside it) resets to
   zero; it is banned for `unbond_delay`. There is no witness bond to burn.

The ledger validators and appliers for claims, disputes and witness slashing are
implemented, and the engine miner builds and locally verifies a timeout claim.
`sccp miner run` submits that claim to `--node` by default, retries it through
the shared availability nonce sequence, and queues the winner-signed proof that
finalises it once the node reports the claim in a block. A flagged game
therefore settles without operator intervention when a funded, registered miner is
running; `--no-submit-timeout-claims` keeps the claim local for inspection.

### 11.8 Why the clock is not a consensus timestamp

Block time is coarse and miner-controlled within limits. Chess clocks need
sub-second accounting. The protocol therefore treats clocks as *evidence*:
witnesses attest to what they observed, the claim binds the evidence to signed
moves, and the chain checks arithmetic and signatures. A malicious witness
quorum can lie about a flag; registration and bans make that costly, and a larger
quorum makes collusion harder. The chain does not pretend that a block timestamp
is a chess clock.

---


## 12. Win proofs and verification

### 12.1 The proof is self-contained

A `WinProof` carries the match id, epoch, round, winner, loser, winner seat,
result, termination, ply count, opening reference, full PGN, certificate, result
signatures and any evidence needed for the exceptional endings. It is designed
so an offline verifier with the network parameters, epoch beacon, roster and
public keys can check it without trusting the relay or the miner.

The proof id is:

```text
proof_id = H("sccp/v1/proof", {
    "game_hash": game_hash,
    "match_id": match_id,
    "winner": winner_address
})
```

The game hash is the canonical move/result commitment from section 8.3. Two
proofs for the same game necessarily collide; two proofs with the same id are
the same claim.

### 12.2 Verification order

The verifier is deliberately ordered from cheap and objective to expensive:

1. **Network.** Proof, certificate and beacon must name the verifier's network.
2. **Beacon.** Recompute `B_e` from reveals; check availability if supplied;
   check drand when the beacon declares it, and require that declaration on a
   drand network.
3. **Certificate shape.** Match id, epoch, round, seats, colour draw and fixed
   time control must agree with each other.
4. **Opening.** The proof's opening must equal the certificate's, be internally
   valid, and — when a book is available — be the line the beacon selects.
5. **Roster and pairing.** Both seats must be in the epoch roster, and the
   matchup must be exactly the one the roster, quota and beacon produce.
6. **Signatures.** Both start signatures verify; result signatures are checked
   against the seats. One missing signature is allowed only for the two evidence
   paths: a timeout claim or a checkmate final move.
7. **PGN replay.** Parse exactly one game, enforce required tags, replay every
   move, check legality, opening prefix, result and termination, and apply the
   minimum-ply rule.
8. **Hashes.** Recompute the game hash, result, termination, plies, winner seat
   and `low_ply`; they must equal the proof's declared fields.
9. **Evidence.** For a time forfeit, verify clock evidence against the signed
   move stream and witness quorum. For checkmate, verify any move evidence and
   that the final mover is the winner.
10. **Proof id and uniqueness.** Recompute the id and reject an already-seen
    game hash or proof id. Chain-level code additionally checks the epoch ended,
    the claim window and the roster.

A failure at any step rejects the proof as a whole; the block builder does not
partially repair it.

### 12.3 Result signatures and the two exceptions

The normal proof has both seats' result signatures. Two carefully bounded
exceptions prevent a loser from vetoing an already-decided game:

- **Checkmate:** the winner's signed final move plus a replayable PGN is enough
  when the missing signature is the loser's. The final move must be the
  winner's, and the board must actually be checkmate.
- **Time forfeit with a claim:** the winner's signature plus witness clock
  evidence and a timeout-claim id is enough when the missing signature is the
  flagged seat's. The claim must exist, be owned by the winner and not be
  disputed without a successful `timeout_answer`.

A resignation or draw has no such exception: if the opponent will not sign, the
game is not proof-grade. That is intentional. A unilateral claim that the
opponent resigned is not evidence.

### 12.4 Chain-level eligibility

Even a cryptographically valid proof is not automatically mineable. At block
height `h` inside epoch `E`, the block builder and validators require:

- `proof.epoch < E`; the referenced epoch has ended;
- a standard-chess proof names the block miner as its winner; a custom token's
  proof may be won by anyone (it is an extra, never a quota slot);
- the winner was on that epoch's roster;
- the proof's variant is one the chain knows, and the proof, its certificate
  and its opening all name that same variant (a Chess960 win is checked against
  the seat that registered for Chess960, section 13.6);
- the epoch has a matchable roster;
- `h > epoch_end`: settlement starts at the first block of the next epoch (the
  header at `epoch_end` still belongs to the proof's own epoch);
- `h <= epoch_end + claim_window`;
- the opponent has not already appeared in another proof in this block;
- the matchup is the one the epoch roster and beacon derive; that is the whole
  pairing rule (section 10.1), so a rematch the beacon draws is settled like any
  other;
- `low_ply` exactly matches `plies < min_plies`;
- the proof's game hash and proof id are not already on the chain;
- the block carries `wins_required` weighed proofs, or zero during bootstrap. A
  weighed proof is a standard-chess win by the sealing miner, and nothing else
  ever is: a custom token's proof — C960 included — does not fill a slot and
  rides along as an extra, at most as many as the block owes (section 13.6).

The distinct-opponent rule within a block, and the uniqueness of game hashes and
proof ids, stop a miner from recycling one finished game. They do not stop a
miner from operating many keys; that is the Sybil problem discussed in section
16.

### 12.5 Move quality is not evidence

`WinProof` carries no quality field. Clocks and PGN expose an optional
resignation hook, but the node does not supply one, and no engine runs during
validation.

An earlier version of this section described an optional `quality_summary`, a
deterministic sample and a bonded challenge panel. The code was built and run on
a testnet, then removed: consensus checked only that the summary field was
present, never what it said, so the field added a lie surface without adding
assurance; the panel's verdicts were attested, never re-derived; a refundable
challenger bond made smearing cheap; and no liveness rule existed, so one
unavailable adjudicator could lock a challenger's bond forever. More
fundamentally, "lost on purpose" and "lost badly" produce the same bytes, so a
quality threshold is a tax on honest weakness rather than a fraud test.

A quality signal is still possible, off chain: an indexer can replay the stored
PGNs with any engine it likes and publish a label or a rating, wrong or right,
without invalidating a block. The reasoning, the economics and the minimum shape
of any future fraud court are in
[`PROTOCOL.md` §9.2](PROTOCOL.md#92-why-quality-is-not-arbitrated-on-chain).

### 12.6 Ratings are a derived view

A proof settles a result, and a result is all a rating needs. A node replays
every proof on the adopted branch as a Glicko-2 tournament — one rating period
per epoch, both seats rated, a 1500/350/0.06 prior, inactivity widening the
deviation — and serves the outcome at `/v1/ratings`. The rating is not in a
header, not in a transaction and not in `state_root`: a miner cannot announce
one, and every node at the same tip replays the same blocks into the same table.
The one-period arithmetic is the pinned `glicko2` package; the replay, the epoch
boundary and the prior are the node's.

That placement is the security argument as much as a convenience. A rating is
only as meaningful as the games under it: a legal, co-signed game that nobody
contested still counts, so the number is a lens on settled proofs, not a second
consensus rule. It is also why the explorer can draw a rating history without
trusting a server-side database — the chart is the chain, grouped by epoch.

---


## 13. The ledger: accounts, assets and transactions

### 13.1 Account state

State is an account map plus epoch, proof, match, timeout, witness, registration,
pool and hash-lock indexes. An account holds spendable and immature native
balance, spendable and immature per-asset balances, next nonce and registration
metadata, including the chess variant it registered for. There is no bond field:
the chain is bond-free (`docs/design/NO_BOND.md`). Amounts are integers; no float
exists anywhere in the ledger.

The state root is a Merkle root over the account map in address order. A chain
that has DEX pools adds one `pool:<pool_id>` leaf per pool, and one
`htlc:<htlc_id>` leaf per hash lock, so reserves, LP positions and escrowed
secrets are as authenticated as balances and the namespaces cannot collide with
an address. Indexes are derived from committed transactions and proofs, so they
can be rebuilt by replay; the consensus commitment is the state root plus the
block chain.

### 13.2 Transaction types

| Type | Purpose |
| --- | --- |
| `transfer` | Move spendable balance; an optional `asset` field names a variant token instead of ZQWX |
| `register` | Register a miner as a standing, bond-free identity and choose a chess variant |
| `register_token` | Permissionlessly create a variant token and fix its immutable asset, ruleset and issuance |
| `register_witness` | Register a standing, bond-free clock witness |
| `update_registration` | Change a miner's declared engine fingerprint |
| `availability` | Commit to play a future epoch |
| `reveal` | Reveal the availability nonce |
| `timeout_claim` | Open a claim that an opponent flagged |
| `timeout_dispute` | Answer a claim with the next signed move and witness-accepted receipt, locking a bond |
| `timeout_answer` | Rebut a baseless dispute with flag evidence that the move was not accepted |
| `slash_evidence` | Prove clock-witness equivocation |
| `slash_equivocation` | Prove a finality signer attested two checkpoint hashes at one height |
| `create_pool` | Create a DEX pair and make its first deposit |
| `add_liquidity` | Deposit both sides of a pool and mint LP shares |
| `remove_liquidity` | Burn LP shares and withdraw both sides pro rata |
| `swap` | Trade one reserve for the other under the constant-product curve, optionally as a commit-reveal pair |
| `swap_commit` | Publish a digest of a swap so its terms stay off the mempool until it executes |
| `htlc_lock` | Move coins into consensus escrow under a SHA-256 hashlock |
| `htlc_claim` | Reveal the preimage and take a locked hash lock |
| `htlc_refund` | Reclaim a hash lock after its timelock |

`PROTOCOL.md` section 10.2 carries every payload key and per-type rejection rule.
Three of these families are easy to confuse with something bigger than they are:
the pool types are a fixed constant-product pair (section 13.7), the hash locks
are a two-chain atomic swap primitive (section 13.8), and the variant is a second
chess ruleset rather than a second chain (section 13.6). None of them is a
deployed contract or a general-purpose programming environment.

A transaction is rejected for the wrong network, unknown fields, wrong type,
bad signature, wrong nonce, insufficient balance, insufficient fee, or a
type-specific violation. The mempool additionally rejects a transaction that is
still valid on chain but already superseded in the pool. The chain validates
again at inclusion time; the pool is not a trusted pre-validation.

### 13.3 Registration

A miner registers with an engine string and no bond, and the registration is
standing: it does not expire and never needs renewing. The only cost is the
transaction fee, so identity is cheap enough to test but every seat still has to
keep winning games to earn ([`NO_BOND.md`](NO_BOND.md)).

A registration carries no network location. An earlier revision required an
`endpoint` string — a "where this miner can be reached" claim the chain stored and
never dialed — and it was removed in the revision that made pairing purely
beacon-driven. It was harmless in isolation and corrosive in combination: the only
thing that read it was an off-chain projection that let a relay steer a pairing,
which is the pairing the chain then refused (sections 10.5 and 16.6), and in the
meantime it published a permanent, enumerable address for every registered identity.
Where a miner runs is the relay's configuration and the operator's business. The
engine string is the opposite case: a commitment the proofs are checked against,
not an advertisement, and it stays.

Clock witnesses register separately, also bond-free, for only the transaction
fee. A key that equivocates on a receipt can be removed from the quorum rather
than slashed for a posted bond. Registration is not a proof of personhood; it is a
standing, fee-only claim that keeps the key in the witness set.

### 13.4 Coinbase and maturity

Every non-genesis block has exactly one coinbase transaction paying the block
miner. It has no signature (the block seal authorises it), no nonce, no fee, and
its sender and recipient are the miner. The subsidy is:

```text
subsidy(h) = params.subsidy >> (h // halving_interval)   if halving is set
             params.subsidy                              otherwise
subsidy(h) = min(subsidy(h), max(0, max_money - minted))
```

Coinbase outputs mature after `coinbase_maturity` blocks and cannot be spent
before then. Transaction fees in the block are added to the miner's reward by
the coinbase accounting. There is no separate fee transaction.

### 13.5 Deterministic application

Applying a block means applying its coinbase and transactions in order to a copy
of the parent state, then applying each proof's side effects (proof indexes,
match indexes, miner statistics and timeout finalisation). If any step raises,
the block is invalid and the original state is unchanged. The resulting state
root must equal the header's `state_root`.

The implementation uses copy-on-write state transitions internally; consensus
semantics are "all or nothing". A node never persists a partially applied block.

### 13.6 Variant assets

Only one variant is native: standard chess. Every other variant is a custom
token whose settled proofs mint a different asset inside the same block that
carries them, not a second chain and not a second roster:

| Variant | Rules | Asset | Symbol | Issue schedule |
| --- | --- | --- | --- | --- |
| `standard` | `chess` | native ZQWX (`asset` is `None`) | `ZQWX` | the network's own subsidy, halving and cap |
| `token-0960` | `chess960` | a derived asset id | `C960` | 50 per block, halving every 210,000 blocks, 21,000,000 cap |

The asset id is not assigned by an issuer. For a custom token it is
`H("sccp/v1/asset", {kind, ticket, decimals, ruleset})`, so two nodes that agree
on the registration cannot disagree about which asset a transfer names, and
nobody can mint a second token under a different id. C960's record uses ticket
`0960`; `GET /v1/tokens` publishes it and every other registration.

A miner registers for one variant (the `variant` field on `register`) and that
choice travels with its roster seat. Pairing happens *within* a variant, so a
standard seat and a Chess960 seat never meet: an engine tuned for one ruleset is
not comparable to the other, and the pairing function does not pretend it is.

Issuance follows the block, not the miner. `coinbase` pays the native subsidy
only when the block carries at least one weighed (standard-chess) proof, and
every custom token the block represents mints its own schedule at most once per
block (`variant_subsidy`, `minted_variant_rewards`). A block holding one standard
win and one Chess960 win pays both; a block that carries only custom tokens is a
heartbeat, which mints nothing and carries one transaction, because a block's
quota is filled by weighed proofs alone (section 12.4). Token balances live in a
per-asset map on the account (`assets`, `immature_assets`), mature on the same
`coinbase_maturity` clock as native coinbase, and move with `transfer` plus an
`asset` field — a native transfer that names an asset is rejected rather than
quietly downgraded.

A custom token's proof is an unweighed extra that any sealer may carry, whoever
won it, so the token's mint is divided by a rule that never asks whose proof it
is (`token_reward_payouts`): the time-forfeit witness slice in the token itself,
then `token_settlement_share_bps` of what is left to the sealer, then equal
shares across the proofs of that variant the block carries, each to its winner.
A sealer that won every one of them still receives the whole mint.

Chess960 has no opening book: the shuffled start position is the point of the
variant, so its book is `none` and a proof's PGN starts there instead of from a
book line. Fees are always paid in ZQWX, which is why the winner of a C960 game
still needs a little native coin to spend its C960.

Every non-native asset is registered the same way. Any account may pay a fee and
submit `register_token`, which adds one variant to the chain's registry. A
registration claims a unique `ticket` (16 lowercase hex characters, or a short
four-digit serial) and an existing ruleset —
`standard`, `chess960`, or one of the python-chess variants `antichess`, `atomic`,
`crazyhouse`, `giveaway`, `horde`, `kingofthehill`, `racingkings`, `suicide` and
`threecheck` — and chooses a display name and printable ticker. The ticket
derives the internal variant name `token-<ticket>` and salts the asset id; the
name and ticker are display metadata, so two tokens may share them and only the
token id identifies which one a balance or pool means. The token's games settle
as proofs of that variant, and a block pays its `subsidy` (halved on its own
`halving_interval`, capped by `max_supply * 10^decimals` base units) at most once
per block. A token's proofs mint that token and nothing else: they are unweighed
extras that fill no proof quota, earn no chain work, move no difficulty schedule
and carry no finality weight, because a registration is permissionless and its
rules — `min_plies`, the start position, the clock, the ruleset — are its
registrant's, not the network's. A custom token is never a consensus parameter:
standard chess is the one variant the network declares, and C960 is a token like
any other (section 12.4). Any miner who filled the quota may carry a token's
proof — anyone's — so the variant's mint is divided by a rule that never asks
whose proof it is: the time-forfeit witness slice in the token, then
`token_settlement_share_bps` of what is left to the sealer, then equal shares
across the proofs of that variant, each to its winner. The payload
fixes `ruleset`, `decimals`, `initial_supply`, `min_plies`,
an optional pinned `start_fen`, `opening_book`, its
optional SAN `openings`, the initial/increment/delay clock and any later
`time_control_periods`; an omitted `opening_book` is `token-<ticket>` when the
token declares its own lines, `none` when it pins a start without lines, and
otherwise the network's own `book_version`. When the beacon selects a network
line that is illegal under the token's start and ruleset, the match starts from
the token's pinned position or the ruleset's fixed initial position with book
`none`. The asset id is derived as
`H("sccp/v1/asset", {kind, ticket, decimals, ruleset})` from the unique
registration serial and the consensus-relevant rules, so it is immutable and
needs no issuer key. An unused ticket is required, derived asset ids may not
collide, and the registering key receives `initial_supply` base units, which
are minted and count against the cap exactly like a mined reward.
`GET /v1/tokens` publishes the registry, including the total
minted, so a wallet or pool can quote a token without replaying the chain.

### 13.7 Liquidity pools

A pool is consensus state, not a deployed contract: an ordered asset pair, two
integer reserves and an LP share ledger. `pool_id = H("sccp/v1/pool",
{asset_a, asset_b})` is derived from the pair, so either side order yields the
same id and a pair can only ever have one pool.

Four transaction types drive it (`create_pool`, `add_liquidity`,
`remove_liquidity`, `swap`). The curve is `x * y = k`; a swap pays

```text
amount_out = amount_in * (10000 - fee_bps) * reserve_out
             / (reserve_in * 10000 + amount_in * (10000 - fee_bps))
```

rounded down, with `fee_bps = dex_fee_bps` — 30 basis points on every shipped
network — left in the input reserve for the LPs. An initial deposit mints
`isqrt(amount_a * amount_b)` shares; a later deposit mints the minimum of the two
proportional share counts, so a deliberately imbalanced deposit cannot mint value
out of the pool; a redemption pays both reserves pro rata, refuses to pay zero of
either side, and deletes the pool when the last share is burned.

Two properties are deliberate and worth stating without euphemism. First,
reserves and LP positions are committed in `state_root`, so a swap is as
authenticated as a balance and a reader can check a price without trusting a
server. Second, a swap is a limit order with an expiry, and a block clears every
order for a pool at one price: `deadline_height` bounds when it may execute,
`min_amount_out` bounds what it may receive, and neither the order's position in
the block nor the builder's transaction ordering can change its fill. An order
whose clearing share misses its floor is cancelled rather than repriced.

Pre-trade privacy is available but not free. A trader can send `swap_commit`, a
digest of the order plus a 32-byte salt, and reveal it in a later block with the
salt in an ordinary `swap`; until that block the mempool shows a digest, a sender
and an expiry, not a pool, size or floor. The reveal consumes the commitment, a
reveal is refused in the same block as its commit, and an unrevealed commitment
is pruned at its expiry, so the pair adds no way to execute twice and no
unbounded state. What it does not hide is that the address is trading, or what it
traded once the reveal is mined: commit-reveal buys privacy, not confidentiality,
and it costs a second fee. `sccp dex swap --private` runs the pair
(`PROTOCOL.md` section 10.8, `BIG_PICTURE.md` section 6.2).

Fees for pool transactions are paid in native ZQWX, so an account holding only a
variant token needs a small ZQWX balance to trade it.

### 13.8 The Ethereum bridge

Moving value between ZQWX and Ethereum needs both chains to agree on one secret
without either chain trusting the other's node. v1 does it with two hash locks
over the same plain SHA-256 preimage:

- **The SCCP leg is consensus.** `htlc_lock` moves coins into escrow under
  `hashlock = sha256(preimage)`, with `timelock_height > height` and an optional
  `asset` (omitted means native ZQWX); `htlc_claim` is signed by the beneficiary
  and valid only before the timelock, paying the escrow and recording the
  revealed preimage in state; `htlc_refund` is signed by the original locker at
  or after it. `htlc_id = H("sccp/v1/htlc", {from, nonce})`. A closed lock stays
  in state and in `state_root` so the counterparty and an explorer can read the
  secret, and a *native* claim or refund may pay its fee out of the released
  amount, which lets a taker who holds no ZQWX claim the first leg.
- **The Ethereum leg is a small contract**, `contracts/EthHtlc.sol` with
  Foundry tests: `lock`, `claim`, `refund` and a read-only `getLock`, one
  `Locked` event, and the same 32 hashlock bytes the SCCP chain checks. There is
  no issuer, no wrapped token and no custodian on either side.

Neither leg is taken on faith. `GET /v1/bridge` publishes the deployment facts —
chain id and name, explorer, contract address, confirmation depth, SCCP margin,
and whether a contract is configured — for the one chain a network may bridge to:

| Network | Ethereum chain | Confirmations | SCCP margin |
| --- | --- | --- | --- |
| `devnet` | Anvil (31337) | 1 | 24 blocks |
| `testnet` | Sepolia (11155111) | 6 | 24 blocks |
| `mainnet` | Ethereum (1) | 12 | 20 blocks |

That mapping is a constant, not configuration: a Sepolia deposit must never be
credited by a mainnet node, so the chain id cannot be pointed elsewhere by an
environment variable. The chain id, confirmation depth and margin are deployment
facts, which is why they live in `bridge/config.py` rather than in
`NetworkParams`; consensus enforces the SCCP hash lock and nothing else.

The order of the legs is the safety argument. The taker locks ETH first,
publishes a signed take naming the ETH transaction, hashlock and timelock, and
only then does the maker lock ZQWX. The take carries an SCCP height, and the node
rejects one whose ZQWX lock does not expire at least `sccp_margin` blocks before
the ETH timelock (converted with `target_block_seconds`, so 24 blocks is twelve
minutes at testnet's 30-second target) or that is already behind the tip. The
maker checks the same rule again before locking, and the margin is larger than
`reorg_depth` on every network, so the maker can wait for the taker's ZQWX claim
to be final and still have time to claim ETH with the now-public preimage. If the
maker never locks, the taker's ETH expires and comes back; if the taker never
claims, the maker's ZQWX refunds. Each side has a block-height exit that needs no
counterparty, which is the whole reason the swap can be untrusted.

The order book is explicitly **not** consensus. `/v1/orders` holds makers' signed
sell-ZQWX promises and takers' signed takes in node memory: it holds no funds,
any node can mirror it, and losing it costs a re-post. Signatures are the
ledger's hybrid scheme over canonical domain hashes, so an order cannot be forged
or redirected to another beneficiary, and expiry is evaluated against the node's
injected clock rather than a browser's. A take is a record with a lifetime rather
than a permanent claim: it lapses with the ETH leg it names (by which point the
SCCP leg has expired too, `sccp_margin` blocks earlier) and is retired the moment
a block claims or refunds its hash lock, so a settled swap frees the maker's
order immediately instead of after a week, and one keypair may hold at most
`MAX_TAKES_PER_TAKER` live takes. Verification of the ETH leg stays with the
party that cares: the maker reads `getLock` through `sccp bridge eth-lock-info`
before locking ZQWX. A node with `SCCP_ETH_RPC_URL` and
`SCCP_ETH_HTLC_CONTRACT` set repeats that check when it admits a take and refuses
one the endpoint cannot confirm, but no consensus rule depends on a third-party
RPC — a node without an endpoint relays the take unverified, which is why the
maker's own check is still the one that protects its coins.

`sccp dex` and `sccp bridge` drive all of this from a terminal, the web wallet
has DeFi pages that sign the same transactions, and
[`TEST_DEVNET_BRIDGE_DEX.md`](../guides/TEST_DEVNET_BRIDGE_DEX.md) walks an
end-to-end devnet run — Anvil, `EthHtlc`, two wallets, an order, both claims and
a pool swap.

---


## 14. Blocks, difficulty and fork choice

### 14.1 Header

A block header contains, in canonical order:

```text
version, network, height, prev_hash,
merkle_root, state_root, roster_root,
timestamp, epoch, beacon_hash,
wins_required, seal_bits, seal_nonce, miner
```

`version` is 1. `network` is the network id. `height` is parent height plus one.
`prev_hash` is the parent block hash. `merkle_root` commits to the body (section
14.2). `state_root` is the post-state account root. `roster_root` is the epoch's
matchable roster commitment. `timestamp` is Unix seconds. `epoch` is
`height // epoch_length`. `beacon_hash` is the epoch beacon or the zero hash.
`wins_required` and `seal_bits` are the declared difficulty. `seal_nonce` is the
64-bit work counter. `miner` is the address that receives the coinbase.

The block hash is:

```text
block_hash = H("sccp/v1/header", header_payload)
```

The header does not contain a block reward field; the coinbase transaction
carries it and validation checks it against the schedule.

### 14.2 Body commitment

The body Merkle root is built over one ordered list:

```text
[coinbase_txid, transaction_txid_1, ..., proof_id_1, ...]
```

Leaves are `sha256(0x00 || decimal_position || 0x00 || canonical_json(item))`.
Internal nodes are `sha256(0x01 || left || right)`. An odd node is promoted
unchanged; an empty body has the fixed zero root. The root is `merkle_root` in
the header. There is no separate transaction root or proof root in the header;
the ordering and position keys make the list unambiguous.

Block size is the canonical JSON byte length of the whole block and must not
exceed `max_block_bytes`. Transactions and PGNs have their own caps. A block
that exceeds a cap is invalid even if every individual signature is correct.

### 14.3 Timestamps

A block timestamp must be:

- strictly greater than the median of the previous 11 block timestamps
  (`MTP_WINDOW = 11`), when the parent has history;
- no more than two hours ahead of the verifier's current time, when the
  verifier supplies one.

The median rule is the consensus constraint. The two-hour bound is a relay and
node sanity check; deterministic replays pass `now = None`. Timestamps are
seconds, not milliseconds, and they are not used for chess clocks.

### 14.4 The seal

The seal is a separate, cheap proof-of-work over the header hash. A header is
sealed when:

```text
int(block_hash, 16) < 2 ** (256 - seal_bits)
```

`seal_bits = 0` accepts every hash. Miners increment `seal_nonce` and rehash
until the condition holds. On mainnet the initial target is 16 bits; testnet and
devnet start at 0. The seal is not the security budget: it smooths block
arrival and prevents trivial header grinding. The expensive part is `k` verified
chess wins.

### 14.5 Difficulty schedule

Two values are scheduled together:

- **`wins_required` (`k`)** is the number of weighed proofs a block must carry
  after bootstrap — standard-chess wins by the sealing miner. It is the coarse
  lever and moves in integer steps.
- **`seal_bits`** is the hash target. It moves in single-bit steps and absorbs
  variance the chess results cannot.

The schedule is a pure function of the parent state, the parent's last `k`
change height and the last `retarget_interval` timestamps. On a retarget height
with enough samples:

```text
actual   = last_timestamp - first_timestamp
expected = target_block_seconds * (retarget_interval - 1)
```

- If `actual > 4/3 * expected`, reduce `seal_bits` by one and, if allowed,
  reduce `k` by one.
- If `actual < 3/4 * expected`, raise `seal_bits` by one and, if allowed, raise
  `k` by one.
- Otherwise carry the parent difficulty unchanged.

`k` may move only on an epoch boundary and not within one epoch of its previous
move. Bounds are `k_min..k_max` and `0..32` seal bits. Retargeting can be
disabled by parameters; devnet does so for determinism. Testnet begins at zero
seal bits and one required win; mainnet begins at 16 bits and three wins.

### 14.6 Fork choice

Each block declares:

```text
block_work = (1 << seal_bits) + wins_required * 65536
```

Fork choice credits the same expression minus the chess term when the block
carries fewer than `wins_required` weighed proofs (section 12.4: standard-chess
wins by the sealing miner, never a custom token's extra). A bootstrap block and
a heartbeat block (section 5.2) carry none, so each earns its seal work alone.
The chess term is paid for proofs the block actually carries; crediting it for
a proofless block would let that block claim work nobody performed.

A branch's work is the sum of the work its blocks earn. The node adopts the
branch with the greatest cumulative work. Ties are broken by the numerically
lower block hash, so two nodes that see the same two branches choose the same
tip.

The formula is deliberately simple and documented as a v1 approximation. At
mainnet's initial 16-bit seal target, the seal contributes 65,536 units, the
same as one required win, so a proof block's work is `1 + k` such units and a
heartbeat block's is `1`. The formula does not attempt to model actual engine
strength, game length or wall-clock cost. Fork choice is about which history has
the most protocol-defined work, not which miner is strongest.

### 14.7 Reorganisations

A reorg happens when a competing branch becomes heavier. The node:

1. validates every block on the competing branch from the fork point;
2. finds the highest common ancestor;
3. adopts the heavier branch's blocks above it;
4. returns orphaned transactions and proofs for rebroadcast;
5. persists the new adopted tip and invalidates cached tip-dependent data.

Blocks are immutable and content-addressed, so a reorg never rewrites a stored
block. It changes which branch the tip points at. A transaction or proof that
was only in an orphaned block becomes eligible again, unless it has since been
included in the new branch.

### 14.8 Genesis

Genesis is a special height-0 block with no coinbase and no proofs. Its header
has the genesis timestamp, zero parent, genesis state root and genesis roster
root. It is loaded from a pinned document; its hash must equal
`params.genesis_hash`. A network with no pinned hash still parses the document,
but production callers are expected to pin it.

The genesis state contains the initial allocations. Mainnet allocates nothing:
there is no premine, so every ZQWX and C960 is a mined subsidy and C960 is a
genesis-registered custom token but remains mined-only. The former three-tranche
bootstrap plan in [`BOOTSTRAP.md`](BOOTSTRAP.md) is superseded. Testnet and devnet
include a faucet allocation under a published deterministic key, and testnet also
seeds a ZQWX/C960 pool and a completed ZQWX bridge HTLC. Mainnet has no faucet.
Every later block must
descend from the genesis block; a document with a different genesis hash is a
different chain.

---


## 15. Node, gossip, sync and storage

### 15.1 One node process

A node combines:

- a validated in-memory block tree with the adopted tip;
- the current state and its indexes;
- a mempool of signed, validated transactions and pending proofs;
- a transcript store for matches the node has seen;
- a peer table and a gossip deduplication cache;
- an HTTP API for wallets, miners, operators and peers;
- an optional SQLite database for durable blocks and snapshots.

The reference node is a single process. There is no separate consensus client,
execution client or database server. `sccp node run` starts the HTTP server and
optionally bootstraps from peer URLs.

### 15.2 HTTP API

The public v1 surface is a single unauthenticated HTTP API. `PROTOCOL.md` section
14.1 has the field-level table and `/openapi.json` is the machine-readable
contract (snapshotted in `tests/fixtures/openapi.json`):

| Route | Purpose |
| --- | --- |
| `GET /v1/status` | Network, height, tip, sync, mempool, minted and burned totals, the epoch's witness count and the finalised height/lag |
| `GET /v1/params` | Effective network parameters, including each variant and its asset |
| `GET /v1/blocks` | Newest blocks first, paged, with proof counts per variant |
| `GET /v1/blocks/bodies` | Whole blocks, newest first and paged, for pull-sync |
| `GET /v1/blocks/{reference}` | A validated block |
| `POST /v1/blocks` | Submit a block; 202 when the parent is unknown |
| `GET /v1/headers` | A contiguous header page, lowest first, for a client that verifies the chain from genesis |
| `GET /v1/state/proof/{key}` | One ledger leaf with the path that commits it, or the path that proves it absent |
| `GET /v1/body/proof/{txid}` | A transaction's or proof's position in a block body, up to the header's `merkle_root` |
| `GET /v1/difficulty` | Current and next difficulty, with retarget history |
| `GET /v1/finality` | Finalised checkpoint and the attestation set still collecting weight |
| `POST /v1/finality/attestations` | Submit one seat's epoch-boundary checkpoint signature |
| `GET /v1/accounts/{address}` | Native and per-asset balances (spendable and immature), nonce, registration and clock-witness seat |
| `GET /v1/mempool` | Pending transaction and proof ids |
| `GET /v1/policy` | This node's mempool bounds, fee floor and per-client write limits (policy, not consensus) |
| `GET /v1/transactions/{txid}` | Transaction status |
| `POST /v1/tx` | Submit a signed transaction |
| `POST /v1/proofs` | Submit a win proof |
| `GET /v1/epochs/{epoch}` | Roster, beacon, quotas and withheld miners |
| `GET /v1/epochs/{epoch}/beacon` | The epoch beacon document |
| `GET /v1/drand/{round}` | A quicknet round this node verified, proxied for miners with no egress |
| `GET /v1/games` | Settled games, paged, each naming its variant |
| `GET /v1/games/{game_hash}` | Indexed proof/game metadata |
| `GET /v1/games/{game_hash}/pgn` | The move text a proof carries |
| `GET /v1/matches/{match_id}` | Match record |
| `GET /v1/matches/{match_id}/transcript` | Stored certificate, result and PGN |
| `GET /v1/ratings` | Derived Glicko-2 rating per miner, strongest first |
| `GET /v1/ratings/{address}` | One miner's rating, record and per-epoch history |
| `GET /v1/pools` | Every DEX pool: reserves, total shares, fee, LP positions |
| `GET /v1/pools/{pool_id}` | One DEX pool |
| `GET /v1/tokens` | Every registered variant token and its minted supply |
| `GET /v1/tokens/{reference}` | One token by ticket, token id, internal variant name, display name or ticker |
| `GET /v1/tokens/{reference}/overview` | One token's top holders, token transactions and proof miners; unapproved tokens are included with `approved: false` |
| `GET /v1/bridge` | The Ethereum deployment facts for this network |
| `GET /v1/htlcs` | SCCP hash locks, filtered by address or hashlock |
| `GET /v1/htlcs/{htlc_id}` | One lock, its status and the preimage once claimed |
| `GET /v1/orders` | Open signed sell-ZQWX orders in the off-consensus book |
| `GET /v1/orders/{order_id}` | One order and its take, if any |
| `POST /v1/orders` | Publish a signed order |
| `POST /v1/orders/{order_id}/takes` | Attach a signed take after the ETH leg is locked |
| `POST /v1/orders/{order_id}/cancels` | Withdraw an untaken order with the maker's signature |
| `GET /v1/faucet` | Faucet status and limits (test networks) |
| `POST /v1/faucet` | Request testnet/devnet coins |
| `GET /v1/peers` | Known peers and scores |
| `POST /v1/gossip` | Receive a signed gossip envelope |

Accepted objects are validated exactly as a block would validate them, so an
invalid transaction or proof never reaches the mempool, and a duplicate
`(sender, nonce)` or proof id is rejected rather than replacing the pending one.

The API has no authentication or TLS in v1. It is intended for localhost, a
private network or a reverse proxy. Exposing it directly to the internet gives
strangers the ability to submit objects and consume resources; every submitted
object is still validated, but availability is not protected.

### 15.3 Gossip envelopes

A gossip message is:

```json
{
  "network": "testnet",
  "kind": "transaction | proof | block | peer",
  "payload": { "...": "..." },
  "sender": "sccpt1...",
  "signature": "..."
}
```

The sender signs the canonical body in domain `sccp/v1/gossip`. The network id
and kind are inside the signed body, so an envelope cannot be replayed on
another network or relabelled. Objects are deduplicated by content id: txid,
proof id, block hash or peer URL. The envelope's sender identity is separate
from the embedded object's author; a relay may forward a block it did not mine.

When the sender's public key is known — supplied by the transport or found in
the ledger — the envelope signature is checked. An unknown sender may still
relay a block, proof or transaction because the embedded object is independently
validated, and transactions and proofs carry their own signatures. Unknown
senders only affect the abuse score.

### 15.4 Fanout and peer scoring

After accepting a new object, the node chooses up to four eligible peers at
random, excluding the sender, and forwards the envelope it received to them —
verbatim, so the origin's signature still identifies the author and a relay
cannot forge or launder an object. Fanout is capped at four concurrent
deliveries and happens only for an object this node newly applied, so duplicates
are not re-applied and not re-sent. A peer that refuses a delivery is scored
against like any other failed exchange; the client that submitted the object is
still told its object was accepted, because it was.

The relay carries envelopes, not local writes: an object a client posts to this
node's own write routes (`POST /v1/tx`, `/v1/proofs`, an order cancel) is applied
here and left to the peers' pull-sync, because re-enveloping it would need a node
identity to sign with.

The peer table is bounded (64 by default). Each failure increments a counter;
three consecutive failures ban the peer for 300 seconds. A success clears the
counter and the ban. This is a coarse abuse score, not a reputation system. It
protects the node from repeatedly timing out on a dead URL; it does not prove
that a peer is honest.

Peer discovery is manual by default: an operator supplies URLs with `--peer` or
`--peer-file`, or a peer envelope advertises one. An operator may opt in to seed
discovery with `--discover`, which resolves the seeds in a small seed list,
checks every resolved address, and pins each connection to a vetted address
(`Host` and TLS SNI preserved, redirects and proxy environment variables off);
discovered peers are untrusted and only ever dialled for pull-sync. There is no
DHT and no NAT traversal. The node binds loopback by default, serves HTTPS with
`--tls-cert`/`--tls-key`, and refuses a plaintext bind on a non-loopback
interface unless the operator states that a proxy terminates TLS in front of it.
A peer is still just an HTTP(S) base URL.

### 15.5 Pull sync

Sync is pull-based and height-oriented. The node asks a peer for
`GET /v1/status`, checks the network id, and requests the next range of blocks,
at most 512 per call by default, in pages of up to 200 from
`GET /v1/blocks/bodies`. Each block is validated through the same
`connect_block` path as gossip, and adopted if it makes the branch heavier. A
sync spends at most 16 requests, so catching up thousands of blocks is tens of
requests; a malformed or out-of-order block aborts the sync and the peer gets a
failure. A peer that is down at startup is skipped rather than fatal.

Because blocks are validated, a malicious peer can waste bandwidth and time but
cannot make an invalid chain valid. It can withhold blocks, serve an old tip or
serve a valid but lighter branch; the node simply does not adopt it. A node that
cannot reach any peer keeps its current tip and continues serving.

### 15.6 Mempool

The mempool holds transactions and proofs that pass stateless validation and
the current-state checks the node can perform before inclusion. It evicts by
age and size, revalidates on inclusion, and prunes transactions invalidated by a
new block. A reorg returns orphaned transactions and proofs for possible
rebroadcast. The pool is a convenience, not consensus: two nodes may order or
retain different sets, and the chain only cares about what a block contains.

### 15.7 SQLite persistence

The store is one SQLite database with:

- `meta` — schema version, network id, tip hash, height;
- `blocks` — canonical block JSON keyed by hash, with height, parent and
  cumulative work;
- `snapshots` — periodic state snapshots keyed by height, newest four kept by
  default (`--snapshot-keep`, `0` keeps every one).

WAL mode allows reads during writes. The schema version is checked at startup;
an incompatible database fails loudly instead of being misread. A database is
bound to one network id and refuses to open under another.

A snapshot is a cache, never a trusted state, and it is a cache that is
actually used: a restart seeds the chain from the newest snapshot and replays
only the blocks above it. Two checks make that safe. The snapshot block's own
header commits to the root of the state it produces, so a row that does not
reproduce that root is dropped before anything is connected; and the first block
after the snapshot commits to the root of the whole state it produces, so a
wrong balance, a missing account or a stale registry fails that block and the
node falls back to replaying from genesis. A snapshot that will not load at all —
a corrupt row, or one holding an account this build refuses to construct — is
dropped the same way. `--from-scratch` skips the cache deliberately. A stored tip
that disagrees with the block table is the exception and stays a hard error,
because that is the database contradicting itself rather than a stale cache.

The chain keeps a bounded window of states in memory (`state_window`, four by
default: the tip's last four blocks plus genesis). A reorg deeper than the window
reconnects the branch by replaying from the nearest retained ancestor — the same
validation that admitted the block — so retention is a memory policy rather than
a property of the chain, and a year of blocks no longer costs a full ledger copy
per block.

That window is sized for the request paths, and the finality walk is not one of
them: it reads the state at an epoch boundary, which is older than four blocks,
and every node already computed that state once when it connected the block. So
the last `boundary_states` boundaries (sixteen by default) stay resident too.
Without them the walk rebuilt its boundary by replaying the branch from genesis —
a drand pairing per epoch and a PGN replay per settled proof — which on the
2026-12-11 testnet was still running when the relay's request timed out.

The snapshot interval comes from the network's `snapshot_interval`: 100 blocks by
default, 200 on testnet, because halving the block time doubled every
block-denominated window. `reorg_depth` exists in the
parameter set but is not currently enforced by the reference node: fork choice
follows any heavier branch, however deep. Treat the parameter as reserved for a
future operational policy, not as a guard that is active today.

### 15.8 What is not stored

The node stores block bodies, including proofs and their PGN strings, because
they are part of the block. It does not store a full chess engine, an analysis
database, an opening tree beyond the shipped book, or a historical price feed.
The relay stores live sessions and receipts; a node may store transcripts it
has seen, but consensus does not require every node to retain every transcript
forever. Archival policy is an operational choice in v1.

---


## 16. Economics, security and residual risk

### 16.1 Where the cost comes from

A block's cost has three parts:

1. **Chess work.** `k` games, each requiring an engine strong enough to win
   against another registered miner. This is the dominant cost and the only part
   that is adversarial in a useful way.
2. **Seal work.** `2^seal_bits` expected hashes per block. On mainnet the
   initial target is 16 bits, which is negligible compared with running two
   engines for a game; it exists to smooth arrival, not to secure the chain.
3. **Identity and opportunity cost.** There is no bond: identity creation is free
   at the margin, because the onboarding reserve pays a zero-balance account's
   first three fees out of 10% of block fees. What remains is engine time, the
   wins an identity needs before it carries any finality weight, and -- for a
   large fleet -- the fee volume that has to flow through the network to sponsor
   it. That makes disposable identities cheap to create and expensive to make
   *count*; it does not make them impossible.

The reward is the block subsidy plus net fees. On mainnet the subsidy starts at
50 coins and halves every 210,000 blocks, with a 21,000,000-coin cap. Genesis
allocates **nothing** at height 0: there is no premine and no custom-token
supply, so every ZQWX and every C960 in existence is mined. A slice of each
block's fees is routed to an **onboarding reserve** that pays a zero-balance
account's first `register`/`availability`/`reveal` fees, and another slice is
**burned**, so a miner can join without startup capital and fee money is recycled
rather than minted. The reserve's capacity is its inflow, not a price: it fills at
10% of fees, so one sponsored newcomer takes about 27 settled fee-paying
transactions, and the design (`docs/design/ONBOARDING.md`) states both the
mechanism and that limit. Because a network with no premine must still be able to
re-seed itself after every miner leaves, the operations playbook is
`docs/operations/REBOOTSTRAP.md`; the bond-free rationale is in
[`NO_BOND.md`](NO_BOND.md). Testnet and devnet rewards are valueless.

A stall is the one loss a seat can choose instead of playing on. It is
**self-punishing** -- the flagged seat loses the game and earns nothing -- so
there is **no separate slash** and no bond to seize. Settlement instead pays the
witnesses whose flag receipt settled a `time_forfeit` claim a slice of that
block's mined subsidy (`witness_time_forfeit_share_bps`, 10% by default), taken
out of the miner's coinbase so total issuance is unchanged. The witness share is
what pays for the flag evidence the claimant needed.

Trading adds revenue rather than cost. The DEX's `dex_fee_bps` (30 basis points)
stays in the pool for its LPs and the protocol takes no cut, so a swap moves
value between the trader and the pool's share holders and mints nothing. The
bridge charges no fee at all: its cost is two timelocks and the margin between
them (section 13.8), which is time, not coin.

### 16.2 The central attack: self-play

The simplest attack is for one operator to run both seats. If its two engines
can produce a decisive game that passes every structural check, it earns a
proof without competing against an independent miner. The protocol does **not**
prevent this. It raises the cost and the chance of detection:

- both seats must be registered;
- availability and reveals are public and consume epochs;
- pairing is beacon-driven, so the operator cannot always choose its twin;
- distinct opponents within a block, and unique game hashes and proof ids,
  prevent one pair from minting many proofs in one block;
- game hashes and proof ids are unique, so replaying a game is impossible;
- both seats must sign the certificate and, normally, the result;
- the winner must run an engine that can actually win the game.

None of these proves that the two seats are independently controlled. A
sufficiently rich operator can register many identities and accept the fee and
opportunity costs. The honest claim is that self-play is priced, not excluded.
In per-seat terms the pair earns what a median honest miner earns, with no
variance, and v1 has no mechanism that can tell a deliberately lost game from a
badly played one; that is why the protocol does not pay anyone to adjudicate
intent.

### 16.3 Sybil resistance

Sybil resistance is economic, not cryptographic:

- **Engine cost.** A seat earns only when it wins, so each Sybil identity must
  run an engine that actually plays; identity is bond-free, but a losing engine
  earns nothing.
- **Sponsored identity fees.** Every `register`, availability commit and reveal
  pays a fee, but a zero-balance account's fee is paid by the onboarding reserve
  out of 10% of block fees, so mass-producing identities costs an attacker
  nothing at the margin. What bounds a fleet is the reserve's inflow -- the fee
  volume the rest of the network generates -- plus the wins each identity needs
  before it carries any finality weight (`README.md` §3.3,
  `docs/design/ONBOARDING.md` §5 and §7).
- **The beacon.** Pairing is a pure function of the round's beacon and the
  roster, so an operator cannot pick an opponent; two identities one operator
  holds meet only when the draw says so, and a rematch the draw makes is played
  like any other. The chain stores no funding or hosting label, none steers a
  pair (`PROTOCOL.md` 7, `WHITEPAPER.md` 10.5), and no anti-rematch window
  survives either: separating a pair the beacon chose would be another input a
  relay and a block have to agree on, for a saving per-identity fees already price.
- **Unique games.** A game can only be claimed once, so a fixed script cannot
  be replayed across many blocks.

A cartel large enough to control most of the roster can still pair internally.
At that point it is not attacking a rule; it is the network. The design does not
claim otherwise.

### 16.4 Other attacks and mitigations

| Attack | Mitigation | Residual risk |
| --- | --- | --- |
| Fabricated PGN | Full replay, certificate tags, result/termination agreement, signatures | A legal but thrown game still passes |
| Replay a famous game | Game hash uniqueness; certificate binding to seats and epoch | None if hashes are checked |
| Claim someone else's win | A weighed (standard-chess) proof's winner must be the block miner, and a custom token's proof is credited to the winner who signed it, never to whoever carried it; seats and result signatures | None for a valid signature scheme. A sealer may include a stranger's token proof, and is paid a share of that token's mint for carrying it, but the win and the rest of the mint stay the winner's |
| Forge availability | Commit/reveal with chain-stored commitment; reveal window | Withholding still biases the entry set on a network without drand (devnet) |
| Relay lies about a flag | Witness-signed receipts, quorum, registration, bans | A corrupted witness quorum can lie |
| Miner withholds a proof | Claim window; proof remains valid until expiry | Lost opportunity, not a safety break |
| Long-range fork | A 2/3 win-weighted epoch-boundary checkpoint is final and a conflicting branch is refused; equivocation forfeits the signer's unvested rewards and bans it | Below finality the tip is cumulative-work only, and a checkpoint needs a live roster quorum |
| Eclipse a node | A node names peers from several operators (`--peer`/`--peer-file`), warns when it has fewer than two, prefers a diversity heuristic for pairing, and caps untrusted table entries per host and subnet; seed discovery is opt-in and pinned to vetted addresses | Still no DHT and no automatic diversity enforcement in the table beyond the caps; an operator with one seed inherits that seed's liveness |
| DoS the HTTP API | Validation before storage, size caps, peer bans | No auth, rate limiting or TLS |
| Stolen wallet key | Passphrase-encrypted keyfile | Key compromise is identity compromise |
| Quantum key recovery | One scheme: hybrid Ed25519 + ML-DSA-65 (6.5). Every account is a version-1 address over the full 32-byte digest, every spend carries both signatures, and certificates, results and evidence checkpoints are hybrid-signed | Breaking ML-DSA-65 is the only path; the scheme is younger than Ed25519 and its implementation surface is larger, and one lattice family carries the whole post-quantum guarantee. The 2026 quasi-polynomial module-lattice result does not reach deployed parameters, and the revisit trigger is written down rather than implied (THREAT_MODEL.md section 6) |
| Weak engine / thrown game | Only a winner's proof is paid, so a bad engine loses and earns nothing | A colluding pair can trade legal wins; that is self-play, priced by engine cost and per-identity fees |
| Pool price manipulation (sandwich) | Every swap for a pool clears at one price per block, and `min_amount_out` cancels an order below its floor, so ordering inside the block buys nothing | A miner can still choose which orders to include and can trade around the block; the mempool is public (section 13.7) |
| Fake bridge order or take | Both are hybrid-signed over canonical domain hashes and the book holds no funds; the counterparty verifies the ETH leg before moving its own coins, and a node with an Ethereum endpoint configured checks the receipt too and refuses a take it cannot confirm | A node without an endpoint relays a take it cannot disprove, and no consensus rule depends on a third-party RPC, so the maker must still read `getLock` itself before locking ZQWX |
| Take flood or a take that outlives its swap | A take lapses with its ETH leg, is retired the moment a block claims or refunds its hash lock, and one keypair may hold at most `MAX_TAKES_PER_TAKER`; the book also caps its total at `MAX_TAKES` | A stuck take costs the maker time, not the order: it expires, and a settlement frees it sooner. Until then the order cannot be withdrawn |
| Bridge leg griefing | Both legs are hash-locked under the same secret and the SCCP leg always expires first by `sccp_margin`, which exceeds `reorg_depth` | The ETH leg is only as safe as the deployed contract and the confirmation depth an operator configures; no protocol-owned deployment exists |

### 16.5 Finality

Cumulative work chooses between branches, but an epoch-boundary block can become
final by attestation. A roster seat signs
`H("sccp/v1/checkpoint", {network, height, block_hash})` for the block at an
epoch end, where `block_hash` excludes the header's finality set. The
attestations ride in a later block header; when the set reaches 2/3 of the
eligible win weight, `State.finalized_height` advances and a node refuses to
adopt a heavier branch whose block at that height is different. That weight is
the seat's settled standard-chess wins: a custom token's wins — C960's included —
are counted in `miner_stats.token_wins` and carry none of it, so a mate-in-one
token cannot sign a chain final. Below the
finalised checkpoint a deep reorg is still possible in principle if an attacker
can produce more cumulative work, and a checkpoint with insufficient live win
weight simply lags. `slash_equivocation` forfeits the seat's unvested rewards and
bans it when it signs two different hashes for one height. `reorg_depth` remains a
separate confirmation-depth policy; finality does not depend on it.

### 16.6 Privacy and anonymity

There is none. Addresses are public keys, transactions are public, registration
metadata may include an engine string, and matches reveal which miners played. A
miner's address is linkable across epochs unless it rotates keys, and rotating
keys costs a fresh registration and its fee. The protocol is not a privacy system and
makes no confidentiality claim.

A registration used to carry an `endpoint`, and that section is now a note on why
it does not: the field was a free-text claim the chain only shape-checked, and one
query enumerated every address in a roster, permanently, in the account leaf and in
the historic `register` transactions. It is gone (section 13.3). What a node still
publishes about its own deployment it publishes in a relay config, which an
operator can keep behind a proxy, a name or nothing at all. What none of that hides
is the rest of the record — the key, the funding wallet, the engine
fingerprint and the games themselves. Funding provenance in particular is derivable
by anyone who reads transfers, which is exactly why it is reported rather than
acted on (section 10.5).

### 16.7 The quality layer that was removed

v1 once shipped an on-chain quality layer: deterministic sampling, a
`quality_summary` on every proof, a bonded `challenge` transaction, a
beacon-ranked panel and `panel_vote` adjudication. It was removed, and this
section records why rather than pretending it was never there.

What the layer actually did:

- consensus required a summary's *presence* on a "sampled" network and never
  inspected its contents, so a false summary was free to write;
- panel members re-ran an engine off chain and committed a verdict, which the
  chain trusted without re-deriving it, so a majority could invalidate any proof;
- a successful challenge refunded the challenger's bond and paid no bounty, so a
  smear campaign cost only the fee;
- the panel was selected from "bonded and not a party", with no
  pairing-diversity rule behind it, so every diversity claim was inert;
- no deadline existed, so one unavailable adjudicator left a case open and a
  challenger's bond locked;
- two different trigger policies coexisted (the node's sampler challenged a
  `fail` verdict; the testnet script challenged a summary mismatch).

None of that is fixable by hardening the same idea. "Lost on purpose" and "lost
badly" produce the same game record; a quality threshold is therefore a weakness
tax, and the colluding pair that controls both seats can always clear it. The
subsidy pays only the winner of a valid proof, so a genuinely bad engine loses
and earns nothing — which is the whole quality story the chain needs.

A published quality *opinion* still has a home, off chain, over the PGNs the
chain already stores. If a future design ever needed a fraud court, its minimum
shape is recorded in
[`PROTOCOL.md` §9.2](PROTOCOL.md#92-why-quality-is-not-arbitrated-on-chain).

The protocol's security statement is structural plus economic, not a proof of
strong chess. Do not describe a proof as "proof of honest play".

---

## 17. Current status and roadmap

### 17.1 Implemented

| Area | Status |
| --- | --- |
| Canonical JSON, domain hashing, Merkle roots | Implemented |
| Ed25519 keys, bech32 addresses, encrypted keyfiles, mnemonic backup | Implemented |
| Hybrid Ed25519 + ML-DSA-65 keys, version-1 addresses, version-2 keyfiles | Implemented for transactions and bonds |
| Account ledger, transfers, fees, coinbase, maturity, supply cap | Implemented |
| Transactions: register, update, unregister, withdraw, availability, reveal | Implemented |
| Genesis loading and pinned genesis hash | Implemented |
| Block validation, header seal, state root, body root | Implemented |
| Difficulty schedule and cumulative-work fork choice | Implemented |
| Commit/reveal beacon | Implemented |
| Deterministic pairing, colour draw, opening selection | Implemented |
| PGN validation, game hash, required tags, minimum plies | Implemented |
| Match relay: certificate, signed moves, clock, results, receipts | Implemented |
| Win proof construction and offline verification | Implemented |
| Timeout claim/dispute and witness slashing ledger rules | Implemented |
| Gossip envelopes, peer table, pull sync | Implemented |
| SQLite persistence with replayed, snapshot-checked state | Implemented |
| REST node API, proof settler and CLI | Implemented |
| Wallet, devnet, multi-miner demo, unit/integration tests | Implemented |
| Public faucet, deterministic bootstrap and four-miner testnet stack | Implemented |
| Variant assets: Chess960/C960, per-variant issuance and per-variant pairing | Implemented |
| Constant-product DEX: pools, LP shares, swaps, reserves committed in `state_root` | Implemented |
| ETH↔ZQWX bridge: consensus HTLCs, `EthHtlc` contract and Foundry tests, off-consensus order book, CLI and web flows | Implemented; the deployed ETH contract is operator configuration |
| Browser wallet: hybrid ledger signing, certificates, bridge orders and takes | Implemented |
| Finality: 2/3 win-weighted epoch-boundary checkpoints, reorg refusal and `slash_equivocation` | Implemented; unaudited and not yet exercised on mainnet |
| GHCR image build and SSH testnet deploy workflow | Implemented |

### 17.2 Planned or incomplete

| Area | Status |
| --- | --- |
| Continuous public testnet and 72-hour soak | Not yet run |
| Metrics, alerting and block explorer | Not implemented |
| Production bridge deployment | `EthHtlc.sol` and its Foundry tests are in-repo; a deployed, reviewed contract on Sepolia or mainnet is operator configuration, and no protocol-owned contract is live |
| drand quicknet verifier | Pinned verifier and offline `sccp verify proof` landed in 0.49.0 (`protocol/drand.py`); drand became a network parameter: quicknet on mainnet and testnet, off on devnet |
| Faucet limit persistence | Limits are in memory |
| Storage pruning and restore tooling | Not implemented |
| Light client / SPV proofs | Not implemented |
| P2P encryption, discovery, NAT traversal | Not implemented |
| Mainnet launch and audit | Not done |

### 17.3 Next work

The protocol build is complete; the next work is operational confidence and
mainnet readiness. In priority order:

1. Run a persistent public testnet and publish a 72-hour soak report.
2. Add metrics, alerting and a block explorer.
3. Persist faucet limits and harden storage, peer networking and miner/relay
   recovery.
4. Complete an external review and decide whether to launch mainnet.

The acceptance criteria and the longer list of improvement areas are in
[`IMPLEMENTATION_PLAN.md`](IMPLEMENTATION_PLAN.md). The distinction that matters
publicly is unchanged: a proof shows that a legal, assigned game happened and
was co-signed; sampling and bonds raise the cost of a weak game but do not prove
that both engines played honestly.

### 17.4 Readiness statement

The reference implementation is suitable for:

- local experiments and teaching;
- testnet/devnet integration;
- protocol research and adversarial testing;
- building wallets, explorers and tooling against a documented API.

It is not suitable for:

- storing real monetary value;
- claiming production-grade security;
- anonymous or private payments;
- high-throughput or low-latency applications;
- any use that assumes finality.

---


## 18. Operating the reference implementation

### 18.1 Requirements

- Python 3.11 or newer.
- `python-chess` on the pinned 1.11 behaviour line.
- An Ed25519 wallet keyfile for signing.
- A UCI engine binary for real play, or the built-in mock engine for devnet.
- SQLite is part of the Python standard library; no external database server.

Install from a checkout:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
sccp --version
```

The project pins `python-chess` deliberately. Upgrading it can change PGN
semantics and therefore consensus behaviour. It also pins `glicko2`, the
one-period rating update; upgrading that changes displayed ratings, never
consensus.

### 18.2 Create a wallet

```bash
sccp wallet new --network testnet --out alice.key
sccp wallet address --key alice.key
```

The command prompts for a passphrase. For automation, put the passphrase in a
mode-0600 file and pass `--passphrase-file` globally:

```bash
sccp --passphrase-file ./alice.pass wallet new --network testnet --out alice.key
```

Back up the key with the 24-word mnemonic:

```bash
sccp wallet export-mnemonic --key alice.key
```

Anyone with the mnemonic or the keyfile plus passphrase controls the identity.

### 18.3 Run a node

```bash
sccp --data-dir ./data node run --network testnet --port 8645
```

The node opens `./data/chain.sqlite`, replays the chain, serves the API and
accepts gossip. Add `--peer http://host:8645` to pull-sync at startup and to give
the relay somewhere to push: an object a node accepts is forwarded to its named
peers, so a wallet that submits to one node does not have to submit to all of
them (`--no-relay` turns that off). Repeat `--peer` for several URLs. If a peer
is down, the node warns and continues.

Inspect the same data directory with read-only commands:

```bash
sccp --data-dir ./data chain info --network testnet
sccp --data-dir ./data chain blocks --limit 5 --network testnet
sccp --data-dir ./data chain account sccpt1... --network testnet
sccp --data-dir ./data chain verify --network testnet
```

The node API has no authentication. Bind it to localhost or a trusted network,
or put an authenticating reverse proxy in front of it.

### 18.4 Use the faucet

Testnet and devnet only:

```bash
sccp --data-dir ./data faucet send --network testnet \
    --to sccpt1... --amount 1000
```

The faucet is a local command that submits a transfer from the published
deterministic genesis key. It is not a public service and it does not exist on
mainnet. Mainnet parameters have no faucet and no genesis allocation: there is no
premine, and every coin is mined. The genesis shape is described in
[section 14.8](#148-genesis).

### 18.5 Register and commit availability

```bash
sccp --data-dir ./data miner register --network testnet \
    --key alice.key

sccp --data-dir ./data miner availability --network testnet \
    --key alice.key --max-games 3
```

The availability command prints the nonce secret. Keep it; the reveal must
present it in the next epoch:

```bash
sccp --data-dir ./data miner reveal --network testnet \
    --key alice.key --nonce-secret <hex-from-previous-step>
```

A missing reveal means the miner is not matchable and does not contribute to the
beacon. Registration is bond-free; only the transaction fee comes from spendable balance.

### 18.6 Run the relay

```bash
sccp matchmaker run --config relay.json --store ./relay-state.json \
    --witness-key relay.key --round-seconds 900

# The public relay takes its roster from the chain instead of a file.
sccp matchmaker run --roster-source chain --node http://127.0.0.1:8645 \
    --store ./relay-state.json --witness-key relay.key --round-seconds 900
```

`relay.json` supplies the network, beacon/epoch, roster, engine fingerprints and
match configuration. With `--roster-source chain` the node's
`GET /v1/epochs/{e}` supplies the beacon and roster, and a miner that registers
and covers an epoch with availability is admitted in that epoch without an
operator edit; `relay.json` becomes optional policy. `--store` persists sessions
and receipts across restarts. `--witness-key` makes the relay sign clock
receipts. `--round-seconds` optionally opens the next round on an interval.

The relay is not a trusted matchmaker. It can refuse service, but it cannot
change a proof's pairing, colour, opening or result without producing something
that fails verification.

An independent witness runs beside the relay:

```bash
sccp witness run --key w1.key --relay http://127.0.0.1:8646 \
    --node http://127.0.0.1:8645 --port 8647 \
    --relay-witness-key <relay witness public key hex>
```

It polls the relay's open matches, re-checks the clock arithmetic with the
protocol's own verifier and co-signs what it observed, serving its bundle on
`GET /v1/matches/{match_id}/receipts`. The witness is read-only towards the
relay: it cannot move a clock or a move, and a receipt the relay signed with no
key at all is still co-signed and reported, because that attests to nothing on
its own. Its key must be registered on chain with `register_witness`, which is
bond-free (the transaction fee is the only cost); only registered witness
signatures count towards `clock_witness_quorum`, and neither seat of the match
counts, because a seat may not witness its own game. On mainnet, where the quorum is
3, independent witnesses are what make a flag settleable without trusting the
relay.

### 18.7 Run a miner

```bash
sccp miner run --network testnet \
    --key alice.key \
    --engine-path ./bin/stockfish-macos-universal \
    --relay http://127.0.0.1:8646 \
    --node http://127.0.0.1:8645 \
    --relay-witness-key <relay-witness-public-key-hex>
```

The miner polls the relay, joins assigned matches, plays its moves, co-signs
results, builds proofs and submits them to the node. `--iterations N` stops after
N polls, which is useful for tests. `--engine-profile mock` uses the
deterministic mock engine.

Two miners are the minimum for a match. Without enough available miners, the
network stalls; that is expected liveness behaviour, not a bug.

### 18.8 Offline verification

```bash
sccp verify pgn game.pgn --network testnet
sccp verify proof proof.json --context context.json --network testnet
```

The PGN command replays every move and prints the canonical game hash. The proof
command checks signatures, pairing, opening, PGN, hashes, evidence and
uniqueness against a context document that supplies the beacon, roster, public
keys and parameters. It needs no node.

### 18.9 Devnet

```bash
sccp devnet up --miners 4 --blocks 10 --engines mock
sccp --json devnet up --miners 2 --blocks 4
```

Devnet runs in-process with one-block epochs, zero bonds, zero seal difficulty
and mock engines. It is deterministic and designed for tests, demos and CI. It
does not prove that real engines or real timing work; use testnet or the timed
relay scripts for that.

Devnet is also the environment the bridge, DEX and Chess960 flows are exercised
in: `sccp dex` and `sccp bridge` speak to an Anvil chain, and
[`TEST_DEVNET_BRIDGE_DEX.md`](../guides/TEST_DEVNET_BRIDGE_DEX.md) walks the run
from `EthHtlc` deployment to both swap claims.

### 18.10 A hand-played game

```bash
python scripts/play_miner.py
python scripts/play_miner.py --on-chain
python scripts/play_miner.py --on-chain --games 3
python scripts/play_miner.py --relay http://127.0.0.1:8646 --key alice.key
```

Solo mode builds a relay and a mock opponent in-process. It is an off-chain
protocol demo: real clocks, receipts and auto-flag, but no node, proof or block.
`--on-chain` is devnet-only; it resumes a chain, plays a co-signed game, turns
the transcript into a proof and mines it. A draw, a flag, a too-short game or a
result the engine will not co-sign produces no block.

### 18.11 Export games

With `sccp node run` serving the chain you played on:

```bash
python scripts/export_block_games.py --node http://127.0.0.1:8645 --out ./games
python scripts/export_block_games.py --block 5 --out ./games
```

The exporter writes PGN files and a `manifest.json`. Point it at the right data
directory and network; otherwise it may export a different chain's genesis
(block 0, zero games).

### 18.12 Docker testnet

```bash
docker compose up --build
```

The compose stack runs a node, a relay and three mock miners on testnet. It is a
demo and integration stack, not a production deployment: keys are generated for
the stack, the API is unauthenticated and the chain is local.

### 18.13 Tests

```bash
make test          # unit + property, mock engines only
make test-all      # adds the integration/e2e tests that exist
```

The default pytest selection excludes tests marked `engine`, `adversarial`,
`slow` and `network`. Those markers exist because real Stockfish, long-running
timing tests and socket tests are environment-dependent. Run them explicitly
when the environment supports them. `make test-all` does not automatically run
the engine-marked tests.

### 18.14 Operational checklist

- Pin the network id and genesis hash; never mix data directories.
- Back up keyfiles and mnemonics; a lost key cannot be recovered on-chain.
- Keep the node API on localhost or behind an authenticating proxy.
- Monitor height, peer count, mempool size and relay sessions.
- Treat a relay as replaceable: run more than one, and verify its pairings.
- Keep enough peers to avoid eclipse; v1 has no automatic discovery.
- Do not treat testnet coins or confirmations as valuable or final.
- Do not describe a proof as evidence of good chess; it establishes who won a
  legal, signed game, and nothing about how well either side played.

---


## 19. Glossary

| Term | Meaning |
| --- | --- |
| **Asset id** | A domain hash of a token's immutable identity: `H("sccp/v1/asset", {kind, ticket, decimals, ruleset})` for every custom token, including C960; derived rather than issued, and display names and tickers are not part of a token's identity |
| **Availability** | A standing commitment to be matchable in a future epoch |
| **Beacon** | Public epoch randomness derived from reveals (and optionally drand) |
| **Block** | Header plus coinbase, transactions and win proofs |
| **Bond** | Locked collateral for a miner or witness identity |
| **Bootstrap** | The initial heights where no proofs are required |
| **C960** | The Chess960 variant's asset symbol; standard chess mints native ZQWX |
| **Certificate** | Both-seat signed record of a match's fixed parameters |
| **Claim window** | Number of blocks after an epoch in which its wins can be proven |
| **Coinbase** | The unsigned transaction paying the block reward and fees |
| **Cumulative work** | Sum of `(1 << seal_bits) + k * 65536` over a branch |
| **DEX pool** | An ordered asset pair with two integer reserves and an LP share ledger, keyed by `pool_id` |
| **Epoch** | Fixed number of heights used for availability, beacons and pairing |
| **Game hash** | Hash of network, start position, SAN moves and result |
| **Genesis** | Pinned height-0 block and initial state |
| **HTLC** | A hash time-locked contract: coins escrowed under `sha256(preimage)` until a claim, or returned after a timelock |
| **Hybrid key** | Ed25519 and ML-DSA-65 keypair sharing one seed; scheme byte `0x01` prefixes both key and signature |
| **k / wins_required** | Number of valid proofs a block must carry |
| **LP share** | A pool's proportional claim on both reserves: minted on deposit, burned on redemption |
| **Low ply** | A game shorter than its variant's `min_plies` |
| **MTP** | Median time past of the previous 11 block timestamps |
| **Opening hash** | Commitment to the book version, line id and move list |
| **Order / take** | Off-consensus, signed ETH/ZQWX book entries: a maker's sell promise and a taker's announcement that the ETH leg is locked |
| **Proof id** | Hash of game hash, match id and winner |
| **Roster** | Miners with valid availability and reveals for an epoch |
| **Seal** | Header hash work measured in leading zero bits |
| **Self-play** | One operator controlling both seats of a match |
| **Timeout claim** | Assertion that an opponent's clock reached zero |
| **Transcript** | Certificate, signed moves, result, receipts and PGN |
| **Witness** | Registered key that signs clock receipts |
| **Win proof** | Self-contained evidence that a miner won an eligible game |

---

## 20. References

### 20.1 Repository documents

- [`PROTOCOL.md`](PROTOCOL.md) — normative wire formats and rule details.
- [`IMPLEMENTATION_PLAN.md`](IMPLEMENTATION_PLAN.md) — next steps, acceptance
  criteria and improvement areas.
- [`PLAY_AND_EXPORT.md`](../guides/PLAY_AND_EXPORT.md) — on-chain play and game
  export walkthrough.
- [`OPEN_A_WALLET.md`](../guides/OPEN_A_WALLET.md) — wallet creation, backup and
  restore.
- [`SEND_COINS.md`](../guides/SEND_COINS.md) — transfers, fees and settlement.
- [`TEST_DEVNET_BRIDGE_DEX.md`](../guides/TEST_DEVNET_BRIDGE_DEX.md) — the
  devnet bridge, DEX and Chess960 walkthrough.
- [`RUN_A_TESTNET_MINER.md`](../setup/RUN_A_TESTNET_MINER.md) — the relay
  and miner operator guide.
- [`README.md`](../../README.md) — overview, quickstart and command examples.
- `data/openings.json` — the shipped opening book.
- `data/engines.json` — pinned engine profiles and checksums.
- `genesis/{testnet,mainnet,devnet}.json` — pinned genesis documents.
- `contracts/EthHtlc.sol` — the Ethereum hash-lock contract, with Foundry tests
  in `contracts/test/` and a deploy script in `contracts/script/`.

### 20.2 Standards and libraries

- **Ed25519** — RFC 8032.
- **ML-DSA-65** — FIPS 204 module-lattice signature (NIST category 3), the
  post-quantum half of a hybrid key.
- **BIP-39** — mnemonic code for generating deterministic keys.
- **Bech32** — BIP-173, used for address text with a 21-byte (Ed25519) or
  33-byte (hybrid) program.
- **AES-256-GCM** — NIST SP 800-38D, used for keyfile encryption.
- **scrypt** — RFC 7914, used for keyfile key derivation.
- **UCI** — Universal Chess Interface, the engine protocol.
- **PGN** — Portable Game Notation, the transcript text format.
- **python-chess** — board state, move generation, PGN and UCI support.
- **glicko2** — the Glicko-2 one-period rating update behind the derived Elo view
  (MIT).
- **drand quicknet** — BLS12-381 randomness beacon; a network parameter
  (`drand_chain`), on for mainnet and testnet. The verifier pinned to quicknet's
  chain key and genesis time ships in `protocol/drand.py` and is used by both the
  miner's fetch and `sccp verify proof`.

### 20.3 Design lineage

The project borrows ideas, not code, from:

- Bitcoin: proof of work, account/UTXO trade-offs, cumulative-work fork choice,
  coinbase maturity and halving.
- Ethereum: account model and state roots (without a VM).
- Commit/reveal randomness beacons and drand: public, verifiable epoch
  randomness.
- Tournament chess: pairing, colours, openings, clocks and PGN as an auditable
  record.

### 20.4 A closing note on claims

This whitepaper describes a working prototype. It deliberately marks the line
between implemented and remaining rather than presenting the design as finished.
The strongest honest claim is:

> A miner can prove that it won a legal, assigned, previously unseen chess game
> against another registered key, and the chain can verify that proof without
> trusting the relay.

The claim it does **not** make is:

> The two keys are controlled by different people, or both engines played
> honestly and well.

Quality is not part of that claim, and v1 does not try to judge it. A weak or
deliberately thrown game is indistinguishable in the record from an honest loss;
the subsidy pays only the winner, so a bad engine prices itself out. Read every
"proof of chess" statement with the structural and economic qualifiers attached.
