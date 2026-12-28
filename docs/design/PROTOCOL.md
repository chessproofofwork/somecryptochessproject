# sccp wire protocol, version 1

Status: **normative** for protocol v1 (canonical encoding, game hash, PGN
contract, opening book, engine fingerprints, epoch beacons, pairing,
certificates, transcripts, clocks and clock evidence, stream commitments,
win-proof verification, the ledger — transaction envelopes, account state, block
headers and bodies, difficulty, fork choice and genesis documents — and the node:
HTTP API, gossip envelopes, peer scoring
and pull-sync). The clock layer covers the off-chain primitives *and* on-chain
settlement.

There is exactly **one signature scheme**: hybrid Ed25519 + ML-DSA-65. Every
address, account, transaction, certificate, result and piece of evidence is
post-quantum by construction; nothing in this document describes a classical
fallback, because there is none (section 10.5 lists what was removed and the
grep-level invariants that keep it removed).

Reference implementation: `src/sccp/protocol/`, `src/sccp/chess/`,
`src/sccp/chain/`, `src/sccp/node/`, `src/sccp/miner/`, `src/sccp/devnet.py` and
`src/sccp/serialization.py`. This document is the normative source for these
rules; forward work is tracked in [`IMPLEMENTATION_PLAN.md`](IMPLEMENTATION_PLAN.md).

---

## 1. Conventions

- **Hash function.** `H(domain, payload) = SHA-256(domain.encode("utf-8") ||
  0x00 || canonical_json(payload))`, where `canonical_json` is sorted-key,
  compact, UTF-8, NFC-normalized JSON with no floats and integers in
  `[-2**63, 2**64 - 1]`. A string carrying a surrogate code point is rejected
  rather than encoded: UTF-8 has no representation for one, so no such string
  can have a canonical form. `src/sccp/serialization.py` is the only encoder.
  The beacon and pairing-score constructions in sections 6 and 7 are byte-level
  concatenations instead and specify their own input encoding. Section 8.5
  defines one more non-`H` construction, the stream fold, byte for byte.
- **Domains.** Every domain starts with `sccp/v1/`. Chess uses `game` and
  `opening`; matchmaking uses `beacon`, `beacon-commit`, `pair`, `match`,
  `certificate`, `result` and `proof`; evidence uses `commitment`; the bridge
  order book uses `order`, `take` and `order-cancel`; the rule-set digest a
  genesis header commits to uses `rules` (section 12).
- **Digests.** Lowercase hex, 32 bytes (64 characters).
- **Signatures.** Two encodings, one scheme, and **no union type at runtime**:

  | Role | Encoding | Hex length | Where |
  | --- | --- | --- | --- |
  | ledger, identity, commitments | hybrid `0x01 \|\| ed25519_sig(64) \|\| mldsa65_sig(3309)` | 6748 | transactions, certificates, results, stream checkpoints |
  | live streams | Ed25519 `64` bytes | 128 | move messages, clock receipts, gossip envelopes |

  The stream signatures are the *inner half* of the same key and are anchored by
  a hybrid signature over a commitment (section 8.5), so no claim ever rests on
  Ed25519 alone. A verifier chooses the check from the field it is reading, never
  from a length or from unauthenticated data.
- **Ints, never floats.** All numeric protocol values are integers. No
  wall-clock value enters a game hash.
- **Network binding.** `network_id` (`testnet`, `mainnet`, `devnet`) is part of
  every game hash and every address hash, so a testnet game can never be
  replayed as a mainnet one.
- **No encryption.** Nothing in this protocol encrypts anything. Addresses,
  move streams, receipts and proofs are public data by design, so there is no
  key-exchange message, no ML-KEM and no ciphertext on the wire. Keyfiles are the
  one place a secret exists at rest, and they use scrypt + AES-256-GCM locally
  (`src/sccp/crypto/wallet.py`), not a network protocol.

## 2. Canonical game hash

```text
game_hash = H("sccp/v1/game", {
    "network":   <network id>,
    "start_fen": <standard start FEN>,
    "san_list":  [<SAN>, ...],
    "result":    "1-0" | "0-1" | "1/2-1/2"
})
```

Rules:

1. `san_list` is produced by replaying the mainline from the standard start
   position and calling `Board.san(move)` **on the live board at that ply**.
   Re-deriving SAN from the final or root board is forbidden: `Board.san()`
   depends on the current position.
2. SAN is the canonical form emitted by `python-chess` 1.11.x: `O-O`, `O-O-O`,
   `e8=Q`, `exd8=Q+`, `Qxf7#`, and explicit disambiguation where required.
3. `result` uses the PGN vocabulary. `"*"` never enters a proof.
4. `start_fen` is `rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1`
   for standard chess. A Chess960 game uses one of the 960 legal positions in
   Shredder-FEN, carries `SetUp "1"` and `Variant "Chess960"`, and adds
   `"variant": "chess960"` to the hash payload. A chain-registered token may pin
   its own legal start FEN at registration; its games carry that canonical FEN
   with `SetUp "1"` and hash it as their `start_fen`. A standard game that is not
   a token match carrying any other `FEN` (or an ambiguous `KQkq` Chess960 FEN)
   is rejected.
5. PGN headers, comments, clock annotations, move numbers and whitespace are
   **not** hashed. The same moves with different metadata hash identically; a
   different move order or result hashes differently. Nothing that is not hashed
   is carried either: comments, annotations and variations are refused by the
   PGN validator (3.2), so the hash and the text agree on what a game is.
6. The hash commits to uniqueness only. Certificates commit to identity,
   pairing and engine metadata; transcript hashes are a separate construction.

## 3. PGN contract

A proof-grade PGN is UTF-8, at most `max_pgn_bytes`, and contains exactly one
game. The payload is rejected when `chess.pgn.read_game` reports an error, or
when a second game follows the first.

### 3.1 Required headers

| Tag | Meaning |
| --- | --- |
| `Event`, `Site`, `Date`, `Round` | Free-form event metadata (never hashed) |
| `White`, `Black` | Seat addresses of the players |
| `Result` | `1-0`, `0-1` or `1/2-1/2` (`*` is rejected) |
| `Termination` | `checkmate`, `draw`, `resignation` or `time_forfeit` |
| `MatchID` | Match identifier from the certificate |
| `TimeControl` | `<initial>+<bonus>` with optional `d` delay suffix, or a colon-separated FIDE multi-period form, in whole seconds; must equal the certificate |
| `Epoch`, `RoundNumber` | Non-negative integers; must equal the certificate |
| `SeatWhite`, `SeatBlack` | Bech32 addresses; must equal the certificate |
| `EngineWhite`, `EngineBlack` | Engine fingerprints; must equal the certificate |
| `OpeningID`, `OpeningHash` | Book line id and its opening hash |
| `Rules` | the ruleset's PGN `Rules` value: `chess`, `chess960`, `antichess`, `atomic`, `crazyhouse`, `giveaway`, `horde`, `kingofthehill`, `racingkings`, `suicide` or `threecheck` |
| `FEN`, `SetUp`, `Variant` | Every non-standard ruleset, and every token with a pinned `start_fen`, requires `SetUp "1"` and its canonical start `FEN`; `Variant` is the ruleset's canonical python-chess header. Chess960 also uses `Variant "Chess960"` with a Shredder-FEN. |

Every tag must be present and non-empty. When a certificate is supplied,
`MatchID`, `Epoch`, `RoundNumber`, `SeatWhite`, `SeatBlack`, `EngineWhite`,
`EngineBlack`, `OpeningID`, `OpeningHash` and `TimeControl` are compared
exactly; any mismatch is a validation error. The `TimeControl` form is strict:
decimal seconds with no underscores or whitespace, initial time at least one
second, and the worst case — the base initial time plus every later period's
initial time plus the largest increment times `max_plies` — may not exceed
`MAX_CLOCK_MS` (24 hours). `600+0` is sudden death, `600+5` adds a five-second
increment after each move, and `600+5d` grants a five-second delay at the start
of each turn. A control uses an increment or a delay, never both; delay is free
time and never grows a clock, so it does not contribute to the worst case.

FIDE-style multi-period controls use the standard colon-separated form:
`40/5400+0:20/1800+30` gives 40 moves at 90 minutes, adds 30 minutes to both
clocks when the 40-move limit is reached, and uses a 30-second increment during
the following 20-move period. Every segment after the first must carry a move
count; each period's `initial_ms` is time **added** at its boundary, not a clock
reset. The move counts must fit within the network's `max_plies`, and a
single-period tag may not carry a move count.

### 3.2 Replay

- Replay starts from the standard position, or from the certificate's Shredder
  FEN for Chess960 with `Board(fen, chess960=True)`. Every mainline move must
  satisfy `Board.is_legal(move)` **before** it is pushed; `Board.push()` does not
  validate and must never be trusted as a gate.
- The game may not exceed `max_plies`; a proof also requires at least the
  settled variant's `min_plies` half-moves. No termination is exempt: a flag
  below that floor is a no-show, not a win (8.4).
- **A PGN is its transcript: the headers, the moves and the result, nothing
  else.** `validate_pgn` rejects comments (`{...}` and `;`), annotation glyphs
  (`!`, `?`) and numeric glyphs (`$1`), variations (`(...)`), `%` escape lines,
  and any token that is not a move number, a move or the result. `chess.pgn`
  accepts every one of them and silently drops what it cannot read -- `1. e4
  hello e5` replays as `1. e4 e5` -- and none of it is covered by `game_hash`
  (2.5), so a comment is a notes field on a public ledger. Offline verification
  is no exception: `sccp verify pgn` refuses them exactly as a node does. Move
  numbers may be attached to their move (`1.e4`); SAN is the canonical form of
  2.5, so a missing check or mate marker is still a different token.

### 3.3 Result and termination derivation

`computed = board.outcome(claim_draw=False)` decides the result; the headers
must agree with it.

| Board state | Required `Result` | Required `Termination` |
| --- | --- | --- |
| Checkmate | winner (`1-0` or `0-1`) | `checkmate` |
| Stalemate, insufficient material, 75-move rule, fivefold repetition | `1/2-1/2` | `draw` |
| No automatic outcome, both seats attest the loss | decisive | `resignation` |
| No automatic outcome, `ClockEvidence` proves a flag | winner | `time_forfeit` |
| Anything else (abandoned, unterminated) | rejected | rejected |

A `time_forfeit` PGN is accepted only when its `TimeControl` matches the
certificate and the accompanying clock evidence verifies. The control is fixed
by the variant token, not negotiated per match: standard chess uses the network
default (sudden-death 10+0 unless the network overrides its standard entry —
testnet overrode it to twenty minutes a side for one release, 0.80.5, because a
forty-ply proof floor could not be reached on ten; with the floor back at
fifteen moves every network plays 10+0), and every custom token declares its own
initial time, increment or delay, and optional FIDE-style later periods at
registration.
See section 8.2 below and the clock implementation in
`src/sccp/protocol/clocks.py`.

Notes:

- `claim_draw=False` deliberately excludes claimable 50-move and threefold
  draws. A game stopped by one of those is only valid as a resignation.
- For a resignation the side to move is the side that resigned, so a White
  resignation is `0-1`.
- A resignation may be checked by a caller through
  `validate_pgn(..., resignation_check=...)`, which must confirm the position is
  lost. The node does not supply that check: judging a position is not a
  consensus rule, and a resignation is accepted as written (section 9.2).
- Draws are valid PGNs but earn nothing; a win proof requires a decisive
  result.

### 3.4 A PGN is its transcript

`game_hash` covers the moves, not the text, so any text a PGN can carry is
content no hash covers -- a comment is a notes field on a public ledger. Two
rules close that, one at each layer.

**The grammar has no such text** (3.2). `validate_pgn` refuses comments,
annotations, variations, escape lines and stray tokens before any relay, miner
or block builder sees the game, offline as well as on chain: `sccp verify pgn`
accepts exactly what a node accepts.

**A proof is one exact rendering.** `render_transcript_pgn`
(`src/sccp/protocol/transcript.py`) produces the text from the certificate, the
final position and the result; the relay renders it, the miner builds the proof
from it, and `verify_win_proof` re-renders it and compares, byte for byte. That
covers what the grammar cannot: header order and whitespace. Anything else is
`ProofFailure.PGN`.

The second rule is a budget rule as much as a canonicalisation rule: unhashed text
in a proof is unhashed bytes in a block, and no cap on the PGN can bound that while
the game itself is a few kilobytes. With both rules in place `max_pgn_bytes` is
again a cap on real games, not on padding (section 12.5).


## 4. Opening book

The packaged book is `data/openings.json`, shipped inside the wheel at
`sccp/chess/data/openings.json`. A chain-registered token may add its own lines
on top of that format (see the end of this section).

```json
{
  "format": 1,
  "books": {
    "v1": {
      "description": "...",
      "lines": [
        {"name": "Italian Game: Giuoco Piano",
         "moves": ["e4", "e5", "Nf3", "Nc6", "Bc4", "Bc5"]}
      ]
    }
  }
}
```

- `line_id` is the line's zero-based index in its book. It is stable for a
  published book version: never reorder or delete a line, only append.
- Each packaged-book line has 1–12 plies of legal SAN from the standard start.
  Stored SAN is normalized to canonical SAN on load (check and mate markers
  included).
- Loading replays every line. An illegal move, a line that continues after the
  game ended, a duplicate name, an empty book or an unsupported `format` is a
  hard error, not a warning.
- `opening_hash = H("sccp/v1/opening", {book_version, line_id, moves})` where
  `moves` is the canonical SAN list. For a non-standard start the payload also
  carries `start_fen` and `variant`, so the same moves under two rulesets cannot
  share a hash.
- Selection for a match:

  ```text
  index = int.from_bytes(SHA256(beacon || "opening" || match_id)[:8], "big")
          % len(book)
  ```

  `beacon` is the 32-byte epoch beacon; any other length is rejected. Selection
  is deterministic and uniform over the book.
- A chain-registered token may instead declare its own `openings` at
  registration. Each token line may carry 1–40 plies (20 full moves), so a token
  can certify a middle-game prefix before the engines take over. Those lines are
  canonicalised to SAN, recorded on chain and selected with the same formula. A
  token that declares lines records
  `opening_book = "token-<ticket>"` by default; a token that declares none uses
  the network's `book_version`, except that a token with a pinned `start_fen`
  and no lines records `opening_book = "none"` and starts from that position.
  The selected line is accepted only when it replays legally from the token's
  start; otherwise the match starts from that start with `book_version = "none"`,
  `line_id = 0` and no moves. Token lines replay from the pinned `start_fen` when
  present and from the ruleset's own start otherwise, and Chess960 allows no book
  moves at all. A fixed-start or pinned-start token's certificate carries its
  start FEN and variant name alongside the selected line.
- The certificate carries the chosen line and its `opening_hash`, plus the start
  FEN and variant when the ruleset is not standard or the token pins a start, so
  a verifier checks the replay prefix without consulting a local book.

## 5. Engines and fingerprints

A match certificate records one fingerprint per seat. Verifiers use it to
detect "same moves, different claimed engine" substitutions.

| Engine | Fingerprint |
| --- | --- |
| UCI binary | SHA-256 of the executable file, lowercase hex |
| UCI binary + external networks | `<binary sha256>:nets=<first 32 hex of SHA-256("name=sha256\|name=sha256…")>`, names sorted |
| `mock` | `mock-v1:<first 16 hex of SHA-256("mock-v1:<seed>:<name>")>` |
| `scripted` | `scripted:<first 16 hex of SHA-256(<comma-joined move list>)>` |

Engine profiles and pinned downloads live in `data/engines.json` (shipped in the
wheel as `sccp/chess/data/engines.json`) and are installed by
`scripts/fetch_engine.py`. The manifest pins, per engine and
platform, the HTTPS URL, the archive SHA-256 and the archive member. A download
whose digest does not match is never extracted. Profiles in this release:
`mock`, `stockfish-19` (current) and `stockfish-18` (older reference). Engine
binaries are GPL-3.0 and are not redistributed with this package.

A release also declares where its evaluation network lives. `network_mode:
"embedded"` (both Stockfish builds) means the network is compiled into the
binary, so the archive digest is the network pin: a different net is a different
binary and fails the download check. `network_mode: "external"` requires a
`networks` object pinning every network file (name, SHA-256, optional size); the
fetcher extracts each one and installs nothing unless every digest matches.
When a profile loads external networks, their digests are folded into the
certificate fingerprint as shown above, so two miners with the same binary and
different weights never share a fingerprint. `sccp miner run
--require-pinned-engine` is the policy enforcement point: it refuses to start
unless the manifest knows the profile and every declared network matches its
pin. Any further provenance (a repacked binary, a self-built engine) is outside
this guarantee and is what the beacon-chosen pairing, the win-weighted finality
and the cost of settling real wins price; an identity's own onboarding fees are
sponsored, so they are not part of that price (`README.md` §3.3,
`docs/design/ONBOARDING.md` §7).

## 6. Epoch beacon

A miner commits in epoch `e-2` and reveals in `e-1`:

```text
commitment = H("sccp/v1/beacon-commit", {address, epoch, nonce})
```

`nonce` is a 32-byte value as 64 lowercase hex characters. The payload has no
network field because the address already commits to its network.

The beacon for epoch `e` is a byte-level hash over public data:

```text
digest = SHA256("sccp/v1/beacon" || 0x00 || network || 0x00 || u64(epoch)
                || block_hash
                || concat(sorted(commitment_bytes || nonce_bytes)))
B_e    = digest                                   when drand_used = 0
B_e    = SHA256(digest || drand_signature_bytes)  when drand_used = 1
```

`block_hash` is the 32-byte hash of `H_e`, the last block of `e-1`. Each reveal
contributes 64 bytes (32-byte commitment + 32-byte nonce); entries are sorted as
byte strings, so reveal order never affects the result. `u64(x)` is 8-byte
big-endian.

Whether drand is mixed in is a **network parameter**, not a per-beacon choice.
`drand_chain` is set in the network's parameters (quicknet for mainnet; testnet
too, to rehearse the path) and then every epoch beacon on that network carries
the attestation. `drand_used` on a beacon is derived from that rule and is
consensus-checked in both directions, so no epoch can opt out: the roster that
controls the reveal nonces could otherwise pick, per epoch, whichever of the two
valid beacons pairs it with a colluding account -- a free bit, which is exactly
what drand is there to remove. A network with `drand_chain = None` (devnet)
derives the plain digest and refuses any beacon that carries an attestation.

Validation:

1. `network` is the verifier's network and `epoch` is the epoch being checked.
2. Every reveal's address belongs to the network, is unique, and recomputes its
   commitment. When availability transactions are supplied, the commitment must
   equal the availability commitment, and a reveal without availability is
   rejected.
3. Availability with no reveal is **not** a beacon error: the miner is omitted
   from the epoch roster and the withholding is public, so the chain or relay can
   record it.
4. On a drand network the opening block of every epoch that has a beacon must
   carry `drand_round` and a 48-byte (96 hex chars) `drand_signature`, the round
   must be the one derived below, and a verifier pinned to `drand_chain` must
   accept `(round, signature)`. No other block may carry either field, and no
   block on a network without `drand_chain` may carry them. A beacon whose
   `drand_used` disagrees with the rule is invalid, as is one whose fields are
   half-set.
5. The round is deterministic:
   `round(e) = (mtp(H_e) - drand_genesis_time) // drand_period_seconds + 1`, where
   `mtp` is the median of the last 11 block timestamps ending at `H_e` (lower
   median for an even count). `drand_genesis_time` is the chain's `genesis_time`
   from its `/info` document, the second round 1 was sealed at; quicknet uses
   1692803367 and 3 s. A chain whose median time past precedes that origin has no
   round to attest, and the boundary is invalid rather than attested by round 0.
6. Recompute `B_e` and compare it with the declared `hash`.

drand quicknet signs with BLS12-381. The reference implementation ships a
verifier pinned to quicknet's chain hash and 96-byte G2 public key
(`protocol/drand.py`); it checks
`e(signature, G2) = e(H(SHA256(u64(round))), pk)` with the `..._SSWU_RO_NUL_`
hash-to-curve tag. `sccp verify proof` always supplies that verifier, so a
beacon with an attestation is verifiable offline. A beacon attested by any other
drand chain fails closed: one key is pinned, not a key server.

The attestation travels in the header of the block that opens the epoch
(§12), not in the beacon object, because it has to be committed by `prev_hash`:
`B_e` is mixed with the signature, so the header that declares `beacon_hash`
must also declare which signature produced it. The miner that assembles that
block fetches the round from a drand endpoint (`--drand-url`), retries on
failure, and never falls back to a drand-less beacon; a node serves a verified
round at `GET /v1/drand/{round}` for miners with no egress. The endpoint is
`{host}/{chain-hash}/public/{round}`, and the default names quicknet's chain
hash: `api.drand.sh` serves several chains, and its bare `/public/{round}` route
answers with a different one, whose signature the pinned key refuses. A bare
host is only correct for a mirror that serves exactly the pinned chain. Because
the round is derived from median time past it is always in the past, so an
outage delays the epoch boundary rather than making the attestation impossible.
Testnet at `seal_bits = 0` rehearses the fetch, the carry and the consensus
check, not the anti-grinding property, which needs seal work to matter.


## 7. Pairing

Pairing is a pure function of the roster, the 32-byte beacon and the round:

```text
score(m) = SHA256("sccp/v1/pair" || network || beacon || u64(round) || address)
```

Candidates with a positive quota are sorted by `(score, address)`. Adjacent
candidates are paired from the front. An odd miner sits the round out.

- Hard constraints: distinct addresses, both in the roster, both with quota.
- Nothing else may move a pair. The roster is the epoch record's: `public_key`,
  `max_games` and `variant`. `roster_root` commits the public key and the quota,
  plus the variant when it is not `standard` (section 11). A relay has no second
  source to consult: the pairing is the beacon's, and every node that reads the
  epoch record derives the same list.
  Earlier revisions let a node project a funder, a subnet and an ASN off chain
  and let those steer a pair; a fact the chain could not derive meant a matchup
  `verify_pairing` refused, so the game could not settle, and two honest miners
  behind one host or one funding wallet were enough to trigger it. The
  clustering information itself is still available -- an indexer can derive who
  paid for an identity and publish it (section 14.1) -- but it is reported, not
  acted on, and no part of the protocol reads it.
  A later revision carried a per-miner opponent-cooldown window instead, and
  swapped a seat away from a recent opponent while another candidate existed.
  That is gone too: the window was one more input a relay and a block had to
  agree on, and a rematch is cheaper to leave to the market than to forbid in
  consensus (WHITEPAPER.md 10.5). Two miners the beacon draws together play,
  whether they played last epoch or not.
- Verification recomputes the pairing from the roster it is handed and requires
  the proof's matchup to be the one that comes out, so every constraint that can
  change the result has to travel with the roster. The roster, the beacon and the
  round are the whole input; nothing else does.
- Quota defaults to `max(0, min(max_games, rounds_per_epoch) - round)`: one game
  per miner per round, so a booked quota of `g` allows `g` rounds. Explicit
  quotas override the default.
- `match_id = H("sccp/v1/match", {network, epoch, round, seats})` with `seats` the
  sorted address list. It deliberately excludes the opening.
- Colour draw: `int.from_bytes(SHA256(beacon || "color" || match_id)[:8], "big")
  & 1`; 0 means the lexicographically first seat is White.
- Opening: `book.select(beacon, match_id)`, the same formula as section 4.
- `verify_pairing(matchup, roster, beacon)` recomputes the round and requires an
  exact match on match id, colours, epoch and round.

## 8. Certificates, transcripts and the relay

### 8.1 Start certificate

A certificate carries the opening line itself, so a verifier needs no local book
to check the prefix:

```json
{"network": "testnet", "match_id": "hex", "epoch": 3, "round": 0,
 "white": "sccpt1...", "black": "sccpt1...",
 "opening": {"book_version": "v1", "line_id": 17, "hash": "hex",
             "moves": ["e4", "e5", "Nf3"]},
 "engine_white": "sha256-or-mock-id", "engine_black": "...",
 "time_control": {"initial_ms": 600000, "increment_ms": 0},
 "start_signatures": {"white": "hex", "black": "hex"}}
```

A token with a pinned start includes its canonical `start_fen` in the opening
reference; the certificate payload and game hash already include that FEN for
every non-standard variant. For a delayed token the control object also carries
`"delay_ms": 5000`; the key is omitted when the delay is zero, so sudden-death
and increment payloads keep their existing bytes. A multi-period token additionally carries
`"first_period_moves": 40` and a `"periods"` array such as
`[{"moves": 20, "initial_ms": 1800000, "increment_ms": 30000}]`. Each later
period's `initial_ms` is added to both clocks when its boundary is reached.

Both seats sign this payload with `H("sccp/v1/certificate", …)`:

```json
{"network": "...", "match_id": "...", "epoch": 3, "round": 0,
 "seats": ["<sorted seat A>", "<sorted seat B>"],
 "colors": {"white": "<address>", "black": "<address>"},
 "opening_hash": "hex",
 "time_control": {"initial_ms": 600000, "increment_ms": 0},
 "engine_fingerprints": {"white": "...", "black": "..."}}
```

`start_signatures` is excluded from the payload. Both signatures are **hybrid**
(section 10.5): a certificate is valid only when both verify against the
addresses' registered 1985-byte hybrid keys, the colour draw matches the beacon,
and `match_id` recomputes from the seats. Signing the certificate is what binds
each seat's ML-DSA-65 key to the match, so a quantum attacker cannot impersonate
a player for the moves that follow.

The certificate commits to the complete `time_control` object — `initial_ms`,
`increment_ms`, a non-zero `delay_ms`, and any FIDE-style `first_period_moves`
and `periods` — and the signed payload covers it. The control is chosen by the
variant token: standard chess defaults to sudden-death **10+0**, and every custom
token fixes its own initial time, either an increment or a delay, and optional
later periods at registration. A network may override its standard entry —
testnet ran twenty minutes a side for one release on a forty-ply proof floor —
and its genesis-registered C960 token always carries the same clock, so a
Chess960 seat is not flagged on a deadline its standard counterpart would have
survived. Matchmaking never accepts a different per-match choice. See section
8.4 for the timed-session API.

### 8.2 Result attestation

When the board is terminal or a seat resigns, both seats sign:

```json
{"network": "...", "match_id": "...", "game_hash": "hex",
 "result": "1-0" | "0-1" | "1/2-1/2",
 "termination": "checkmate" | "draw" | "resignation" | "time_forfeit",
 "plies": 87,
 "move_commitment": "hex",
 "result_signatures": {"white": "hex", "black": "hex"}}
```

The signature domain is `sccp/v1/result`; `result_signatures` is excluded from
the signed payload. `game_hash` is the canonical game hash from section 2, so the
two seats also attest the exact move list. `move_commitment` is the folded root
of the post-opening move stream (section 8.5): because it is *inside* the signed
payload, one hybrid result signature covers every ply as well as the score.

A checkmate may be proven without the loser's result signature: the winner
supplies its own signature plus a `move_evidence` bundle — the committed plies
and a witness checkpoint over their root (section 8.5) — and the verifier
replays them to checkmate. A time forfeit likewise needs only the winner's
signature when the proof carries the `timeout_claim_id` and complete
`clock_evidence`; the evidence is a bounded receipt window plus a witness
checkpoint over the window and the flag. Resignation and agreed draws still need
both signatures. Exactly one missing result signature is tolerated, and the
winner must be the seat that signed. The offline verifier checks the actual
signature bytes against the registered keys.

### 8.3 PGN assembly

A transcript PGN is the game plus the required tags of section 3.1, with
`White`/`Black` = seat addresses, `MatchID`, `Epoch`, `RoundNumber`,
`SeatWhite`, `SeatBlack`, `EngineWhite`, `EngineBlack`, `OpeningID`,
`OpeningHash`, `TimeControl = <initial>+<increment>` (or
`<initial>+<delay>d` for a delayed token, and the colon-separated marked form
such as `40/5400+0:20/1800+30` for a multi-period token) and `Rules` set to the
ruleset's PGN name.
`Termination` and `Result` come from the result attestation. The opening prefix
is included in the move list. A `time_forfeit` PGN without a matching
`TimeControl` tag is rejected before the clock evidence is considered.

### 8.4 Relay API

The relay is untrusted. It derives the round from public data and stores
signatures; it never signs a result. It does keep the clock: every session runs
the control the variant token declares (see `time_control_for` in
`sccp.protocol.clocks`), charged from the relay's own monotonic clock, and the
receipts it issues are the evidence the chain's timeout-claim lifecycle
(section 10.4) settles.

Timed sessions work like this:

- The **second start signature activates the session** and starts both clocks;
  the side to move is on the clock. The certified opening is replayed first: its
  plies count toward FIDE period boundaries but cost neither player time. A
  boundary the opening already crossed credits its `initial_ms` to both clocks
  before the first timed turn, and the later period's increment or delay applies
  from that turn.
- The relay's monotonic millisecond source is authoritative. A move body may
  carry `clock_ms`, but it is display data: the relay ignores it and recomputes
  from its own source.
- A move is checked for turn and SAN legality *before* the clock is charged, so
  an illegal move costs no time. A charge is
  `max(0, elapsed - lag_grace_ms - delay_ms)` (floored at zero) plus the
  increment, applied to the mover only. A delay is free time at the start of the
  turn; unused delay is not carried forward. The delay and increment come from
  the period in force at that ply.
- When a move reaches a FIDE period boundary, that period's `initial_ms` is
  added to **both** clocks after the mover's own increment. The added time is
  the period's `initial_ms`, not a reset: a clock with time left keeps it. The
  later period's increment or delay then applies from the next turn.
- A move arriving after the mover's clock reached zero is refused and the
  session is flagged instead. The flag ends the game whether or not the losing
  seat ever answers, so a stall cannot deny the win. A clock that runs out
  before the game reaches the variant's `min_plies` is **not** a flag: the
  session is abandoned as a no-show, the stalling seat is charged for it, and
  no flag receipt is issued, because no proof below that floor can settle
  (3.2).
- Every accepted post-opening ply gets a **move receipt** (`kind: "move"`, `ply`,
  `seat`, `san`, `received_at_ms`, both clocks); a flag adds a **flag receipt**
  (`kind: "flag"`, `ply` = total plies, the flagged `seat`, both clocks, the
  flagged clock at zero). A witness signs each receipt with the Ed25519 half of
  its key — one cheap signature per ply — and additionally hybrid-signs a
  **clock checkpoint** over the receipt window and the flag, which is what makes
  a forged receipt useless as evidence (section 8.5). A relay without a witness
  key still runs the clock and returns receipts with no signatures and a `null`
  checkpoint: it observes without attesting, and a claim built from its bundle
  will fail the quorum check.
- A witness **counts for an epoch only if it predates it**: its registration must
  be in the ledger before the epoch's first block
  (`registered_at_height < epoch_start_height(epoch)`), and the roster members
  qualify by construction because the roster is that epoch's opening snapshot.
  Standing means no expiry, not retroactive effect, so a key bought inside the
  epoch it signs for is worth nothing there (audit H-06). Evidence is verified
  against this set, not against every key the chain trusts.
- A live clocked session is never abandoned by `timeout_seconds`: that reaper
  only applies to pending joins, because abandoning a clocked game would let the
  losing seat escape the flag.
- After a restart the relay re-bases every live clock to "now" for the side to
  move. Monotonic timestamps from the previous process are meaningless here, and
  flagging on them would punish a seat for the relay's downtime.

| Method | Path | Body |
| --- | --- | --- |
| POST | `/v1/rounds` | `{"round": 0}` — derive and create that round's sessions |
| GET | `/v1/matches` | all sessions, with live clocks; repeat `?status=pending&status=active` to select open states |
| GET | `/v1/matches/{match_id}` | one session: certificate, SAN list, result, PGN, clocks |
| GET | `/v1/matches/{match_id}/receipts` | the `ClockBundle`: time control, clocks, every receipt, the flag, the clock checkpoint |
| GET | `/v1/matches/{match_id}/transcript` | co-signed transcript, 404 until both signs |
| POST | `/v1/matches/{match_id}/join` | `{"seat", "public_key", "signature"}` |
| POST | `/v1/matches/{match_id}/move` | `{"seat", "san"}`, or the signed form below |
| POST | `/v1/matches/{match_id}/resign` | `{"seat"}` |
| POST | `/v1/matches/{match_id}/result` | `{"seat", "signature"}` |
| GET | `/v1/status`, `/v1/reputation` | relay status (timed fields, round, witness) and no-show counts |

`MatchView` carries `time_control`, `white_ms`, `black_ms`, `turn`, `last_ply`,
`flagged` and `receipts` (a count; fetch the bundle for the objects).
`ClockBundle.receipts` is the full observed stream; `ClockBundle.flag` is the
final flag receipt and `ClockBundle.checkpoint` is the relay's hybrid clock
checkpoint over the evidence window, or `null` when it has no witness key. A
`TimeoutClaim` carries `time_control`, `final`, a *suffix* of the receipts
(section 8.5) and the checkpoint.

The signed move body is `{network, match_id, seat, ply, san, clock_ms, signature}`;
`clock_ms` is neither signed nor trusted. The signed payload is
`{network, match_id, seat, ply, san}` under `sccp/v1/move`, and `san` must be the
canonical SAN for the position. A body carrying a signature must also carry
`network` and `ply`, and the signature is verified against the registered seat
key. Moves remain off-chain and only the final proof (or timeout claim) reaches a
block; because each move is signed, a checkmate can later be proven without the
loser's result signature. See section 8.4 for the signed move stream.

Illegal moves, wrong turns, stale plies, forged bodies, duplicate joins and bad
signatures are rejected with HTTP 400 and never change the session or its
clocks. A pending session may be abandoned after `timeout_seconds`; that is a
liveness choice, not evidence. Restart-safe state is a JSON document
(`format: 2`) of sessions with their clocks, receipts and flag; pending sessions
replay their SAN list on load and live clocks are re-based as described above.

`sccp matchmaker run --config relay.json [--witness-key relay.key]
[--round-seconds 900] [--sweep-seconds 1] [--allow-unwitnessed-rounds]` reads a
static config. With `--roster-source chain --node URL`, `--config` is optional:
the relay starts from that node's current `GET /v1/epochs/{e}` and follows later
epochs, so the static document below is only a curated fallback.

```json
{"network": "testnet",
 "beacon": {"network": "testnet", "epoch": 3, "hash": "hex", "block_hash": "hex",
             "reveals": [...], "drand_used": false},
 "roster": {"sccpt1...": {"public_key": "hex", "engine": "sha256-or-mock-id",
                           "max_games": 3}},
 "timeout_seconds": 300,
 "round_seconds": 900,
 "open_round": 0,
 "require_witnesses": true}
```

`engine` is the fingerprint the seat committed to at registration; `open_round`
is optional and opens one round at startup. `round_seconds` (or
`--round-seconds`) is relay policy, not consensus: while the relay serves, a
background loop sweeps the clocks and opens the next round once the interval has
passed, up to `rounds_per_epoch`. The clock limits (`lag_grace_ms`,
`timeout_dispute_window`, `timeout_dispute_bond`, `clock_witness_quorum`) come
from the selected network, not the relay document.
`--witness-key` makes the relay sign its receipts. A miner given the matching
`--relay-witness-key` (the witness's public key in hex) verifies those receipts
locally before it builds a `timeout_claim`; without it the claim is refused
rather than guessed at.

`require_witnesses` (default `true`) is also relay policy: a relay started with
`--node` reads the node's `/v1/status` on every poll, and while the epoch's
active clock-witness count is *known* to be below the network's
`clock_witness_quorum` **plus the match's own two seats** it refuses to open a
round. A match played below that line can produce a flag that no `timeout_claim`
can ever settle (step 1 of section 10.4 needs `clock_witness_quorum` signatures
from witnesses that are not a seat of the match, and the two players are always in
the epoch's witness set), so the seat that would lose on time gains by stalling —
refusing to pair is the honest answer, and play resumes when coverage returns. An
unknown count is not zero: nodes that predate the field, and relays that are not
following a node, do not gate. `--allow-unwitnessed-rounds` (or
`"require_witnesses": false`) is the devnet escape hatch, where no witness service
runs at all.

### 8.5 Stream commitments

Live play cannot afford a 3374-byte signature per ply, and evidence cannot afford
2 MB per game. Both problems have the same answer: sign the *stream* once.

A seat signs each move message with the Ed25519 half of its key (section 8.4), and
a witness signs each clock receipt the same way. Those signatures are cheap
authentication for a live peer. The **claim** is different: both seats (or the
witness quorum, when a seat refuses) fold the whole stream into one 32-byte root
and hybrid-sign that root exactly once.

**The fold.** Leaves are folded in order with a single SHA-256 chain. This is the
one construction in the protocol that is not `H(domain, payload)`, so it is
defined byte for byte:

```text
root_0     = 00 * 32
root_{i+1} = SHA-256("sccp/v1/commitment" || 0x00 || root_i || canonical_json(leaf_i))
```

`canonical_json` is the encoder of section 1, the domain string is UTF-8, and
`root_i` is the raw 32-byte digest (not its hex). An empty stream folds to
`00 * 32`. A browser needs only `sha256` and the canonical encoder to reproduce
this, which is why the web library ships it (`src/web/src/lib/commitment.ts`)
even though it cannot sign.

**Move leaves.** A move leaf is

```json
{"network": "...", "match_id": "hex", "seat": "<address>", "ply": 12, "san": "Nf6"}
```

with `seat` fixed by the ply (`white` on even plies) and `ply` the zero-based SAN
index in the *full* game. The committed stream is the post-opening plies only:
`ply >= len(certificate.opening.moves)`.

`move_commitment` in a game result (section 8.2) is the fold of exactly those
leaves for the whole game. The relay folds the same leaves as it accepts moves, so
its checkpoint and a result's commitment are the same 32 bytes.

**Checkpoints.** A `StreamCheckpoint` is

```json
{"network": "...", "kind": "moves" | "clock", "match_id": "hex",
 "ply": 87, "root": "hex",
 "witnesses": [{"witness": "<address>", "signature": "6748-hex"}, ...]}
```

Each witness hybrid-signs `H("sccp/v1/commitment", {network, kind, match_id, ply,
root})`. `ply` is the number of plies the root commits to, so a checkpoint also
pins the game's length. Verification is: the checkpoint names this network and
match, `ply` matches the evidence, `root` recomputes from the evidence, and at
least `clock_witness_quorum` *distinct* witnesses produced a valid hybrid signature
over the payload. **Neither seat of the match counts.** Witness duty is folded into
the miner set, so both players are in the epoch's witness list by construction; a
receipt is a statement about the opponent's clock, so `certificate.white` and
`certificate.black` are removed from the witness map before any receipt or
checkpoint signature is checked (`clocks.independent_witness_keys`). Seat *move*
signatures are checked against the unfiltered map — the seat is the author there,
not a witness.

**Move evidence.** A refused-checkmate proof carries

```json
{"moves": [{"ply": 4, "seat": "sccpt1...", "san": "Qh5"}, ...],
 "checkpoint": {"kind": "moves", "ply": 7, "root": "hex", "witnesses": [...]}}
```

`moves` covers every post-opening ply exactly once, in order, each authored by
the seat whose turn it was. There are **no per-ply signatures**: with the
checkpoint in place they would be 2,000-odd redundant hex characters per ply.
The verifier replays `san` values, folds the leaves, compares `root`, then
verifies the witness quorum. A quantum attacker who can forge the loser's Ed25519
move signatures still cannot produce a root covered by an honest witness's
ML-DSA-65 signature, which is exactly the gap this section closes.

**Clock evidence.** A flag bundle carries

```json
{"time_control": {...},
 "final": {"kind": "flag", "ply": 400, "seat": "<flagged>", ...},
 "receipts": [<MoveReceipt>, ...],
 "checkpoint": {"kind": "clock", "ply": 400, "root": "hex", "witnesses": [...]}}
```

`receipts` is a **window**, not the whole game: at most
`CLOCK_EVIDENCE_PLIES = 64` consecutive receipts ending at the flag, and at least
one whenever the game has a post-opening move. The first receipt in the window
carries absolute `white_ms`/`black_ms` and is the arithmetic anchor; every later
receipt is checked as a delta from it (section 8.4's charging rule), so a suffix
is sufficient evidence and a 400-ply game no longer overflows the transaction
cap. Window plies and period boundaries count total board plies, including the
certified opening, even though those opening plies were never charged. When the
window starts at the first post-opening move, the idle clock must still equal the
starting time after any period bonus the opening unlocked; a later suffix is
anchored entirely by its signed receipt. `checkpoint.root` is the fold of the
window followed by the flag receipt leaf, and the same witness quorum
hybrid-signs it.

Receipt leaves use the exact payload the witness signs:

```json
{"network": "...", "kind": "move" | "flag", "match_id": "hex", "ply": 12,
 "seat": "<address>", "san": "Nf6", "received_at_ms": 1700000000000,
 "white_ms": 590000, "black_ms": 600000}
```

(`san` is absent on a flag leaf.) The chain-level `timeout_claim` validator
recomputes `checkpoint.root` and verifies the quorum before it opens a timeout-claim
record, so a forged flag receipt cannot start a claim even if every per-ply
Ed25519 signature on it is fake.

**Why this is enough.** Every value that moves money or reputation is covered by
a hybrid signature over a commitment to the data it depends on:

| Claim | Anchored by |
| --- | --- |
| this game was played by these two keys | hybrid certificate signatures (8.1) |
| this is the game that was played | `move_commitment` inside the hybrid result payload (8.2, 8.5) |
| the loser refused, but these are the moves | witness-quorum hybrid move checkpoint (8.5) |
| this seat's clock reached zero | witness-quorum hybrid clock checkpoint + window (8.5) |

---

## 9. Win proofs and offline verification

A proof wraps the co-signed transcript:

```json
{"network": "testnet", "proof_id": "hex", "game_hash": "hex",
 "match_id": "hex", "epoch": 3, "round": 0,
 "winner": "sccpt1...", "loser": "sccpt1...", "winner_seat": "white",
 "result": "1-0", "termination": "checkmate", "plies": 87,
 "move_commitment": "hex", "low_ply": false,
 "opening": {...}, "pgn": "[Event ...] ...",
 "certificate": {...}, "result_signatures": {"white": "hex", "black": "hex"},
 "clock_evidence": null, "move_evidence": null, "timeout_claim_id": null}
```

`proof_id = H("sccp/v1/proof", {game_hash, match_id, winner})`.
`clock_evidence` is required for every `time_forfeit` and carries the time
control, a window of witness-signed move receipts, the final flag receipt and the
witness checkpoint over them (section 8.5). `timeout_claim_id` binds a
single-signature proof to its timeout claim; it is null for every other
termination.
`move_evidence` is the committed post-opening move stream plus its witness
checkpoint for a single-signature `checkmate`. Both evidence fields must be absent
for other terminations.

`move_commitment` is re-derived from the replayed SAN list and must equal both the
proof's field and the value inside the signed result payload. A proof whose PGN
does not fold to that root is rejected even if every result signature verifies.

Verification runs cheap checks first and stops at the first typed failure:

| Reason | Check |
| --- | --- |
| `network` | proof, certificate and beacon all name the verifier's network |
| `beacon` | epoch matches and `B_e` recomputes from reveals/availability/drand |
| `certificate` | match id, epoch, round, seats, winner seat, colour draw |
| `opening` | line hash, canonical SAN, book version and beacon-selected line |
| `roster` | both seats are in the verifier's roster |
| `pairing` | the matchup is exactly what the beacon and roster produce |
| `signature` | both hybrid start signatures and every present hybrid result signature verify; a missing loser signature requires matching clock or move evidence |
| `pgn` | section 3 replay, headers including `TimeControl`, and opening prefix |
| `game-hash` | the replayed SAN list hashes to `game_hash` |
| `commitment` | the replayed post-opening plies fold to `move_commitment`, which is the value inside the signed result payload |
| `result` | result, termination, plies and winner seat match the replay; clock and move evidence are rooted in a witness checkpoint and checked against the replay for `time_forfeit` and `checkmate` |
| `proof-id` | `proof_id` recomputes from its fields |
| `duplicate` | neither hash has already been seen by the caller |

A proof that passes is structurally and cryptographically valid. It says nothing
about how well the moves were played, and deliberately so: section 9.2 explains
why that is not a consensus question.

### 9.1 Context document

`sccp verify proof FILE --context FILE` reads public data only:

```json
{"network": "testnet",
 "beacon": {"network": "testnet", "epoch": 3, "hash": "hex",
             "block_hash": "hex", "reveals": [...], "drand_used": false},
 "roster": {"sccpt1...": {"public_key": "hex", "max_games": 3}},
 "availability": {"sccpt1...": "commitment-hex"},
 "quotas": {"sccpt1...": 2},
 "seen_game_hashes": [], "seen_proof_ids": []}
```

`availability`, `quotas`, `drand_round` and the seen sets are optional. The
opening book is loaded from the installed package unless `--book` names an
override. `sccp verify proof` supplies the pinned quicknet verifier (section 6),
so a `drand_used = 1` beacon is checked offline against that chain key; a
library caller that builds a `ProofContext` itself passes `drand_verifier`
explicitly, and without one the beacon is rejected instead of accepted blindly.

### 9.2 Why quality is not arbitrated on chain

Protocol v1 has no quality summary, no challenge transaction and no adjudication
panel. Earlier drafts of this document described all three; they were built,
exercised on a testnet, and then removed. This section records what the layer
did, and why the useful part of it belongs off chain. It is normative only in
the negative: a proof carries no quality field, a block cannot change because of
how well a move was played, and `challenge`/`panel_vote` are not transaction
types (section 10.2). The change is wire-incompatible: a chain whose blocks
carry the old field must be rebuilt from genesis, because `WinProof` forbids
unknown fields.

**The record is already complete.** A proof carries the PGN, both result
signatures, the move commitment and — for a clock or single-signature
settlement — witness-signed clock or move evidence. Anyone can replay the game
and check every field. A `quality_summary` added nothing a verifier could not
derive itself: consensus touched it only to require its *presence* on a
"sampled" network and never inspected its contents. It was an unverified cache
with an unbounded lie surface, and the only consensus effect a false summary
could have was to create a dispute about a field that did not matter.

**Intent is not in the record.** "Lost on purpose" and "lost badly" produce the
same legal moves, the same signatures and the same PGN. Every rule of the form
"this game was too bad to count" is therefore a weakness tax: it prices honest
weak engines out of the roster without ever catching the colluding miner, who
controls both seats and can produce a decisive game at any quality threshold.

**The economics favour self-play, not fraud detection.** With `wins_required=3`
over five rounds, an epoch mints `3 * subsidy`; one miner holding both seats
collects all of it with two registered seats (registration is bond-free), which is
the same per-seat return as the median honest miner, better than any below-median
miner, and variance-free. A quality layer with a refundable bond and no bounty
did not change that arithmetic either.

**The decidable faults were already elsewhere.** Forged signatures, illegal
moves, a PGN that does not fold to `move_commitment`, a proof from an unseated
pair, a clock claim without receipts, a duplicate proof id — all are rejected
inline by section 9, and none needs a bond, a window or a panel. That is the
whole set of claims that can be decided from the record alone.

**What the layer cost.** As shipped it had votes that were attested, never
verified (a panel member's engine was trusted, so a majority could invalidate
any proof); a panel filtered only on "bonded and not a party", with no
pairing-diversity rule behind it, so every diversity claim was inert; a
challenger bond that was refunded on success, making a smear campaign cheap; no
liveness rule, so one unavailable adjudicator left a challenge open and the
challenger's bond locked indefinitely; and two different trigger policies in one
tree (the node's sampler challenged a `fail` verdict, the testnet script
challenged a summary mismatch). None of those is a bug a better implementation
would remove: they follow from asking a chain to judge chess.

**Where a quality signal belongs.** In an off-chain indexer that reads the PGNs
the chain already stores, re-runs whatever engine it likes and publishes a label
or a rating. It may be wrong, and may disagree with another indexer, without
invalidating a block; it needs no bond, and no miner's money is at stake. If a
quality dispute ever had to become consensus, the minimum shape would be: a
fraud-only trigger on a decidable claim; the verdict re-derived on chain from
submitted counters rather than attested; a bounty paid out of the slashed bond;
a hard voting deadline with a liveness fallback; pairing diversity read from
populated roster fields; one open case per challenger; and a tolerant
summary comparison. That is a different project, and this one does not need it.

## 10. Transactions

A transaction is one canonical JSON object: the same shape in the mempool, in a
block body and on the wire. `src/sccp/chain/tx.py` is the only validator, and
`ALLOWED` there is the normative list of payload keys per type.

| Field | Type | Rule |
| --- | --- | --- |
| `network` | string | equals the chain's `network_id` |
| `type` | string | one of the nineteen values in 10.2 |
| `from` | address | the sender; the Python attribute is `sender` |
| `nonce` | int ≥ 0 | equals the sender's current nonce; a gap is a rejection |
| `fee` | int ≥ 0 | at least `min_fee`, and covered by the sender's spendable balance; debited from that balance, never from a bond |
| `payload` | object | type-specific; unknown keys are rejected |
| `signature` | 6748 hex chars | hybrid Ed25519 + ML-DSA-65 over the txid (section 10.5); `null` only for a coinbase |

`txid = H("sccp/v1/tx", {network, type, from, nonce, fee, payload})`. The
signature is outside the hash, so signing is well defined and re-signing never
changes an id; every payload is normalized (section 1) before hashing. One
`(from, nonce)` pair may exist at most once on a chain and at most once in a
mempool, which is the anti-replay rule at this layer.

Validation order is fixed and identical in both places: schema, network, sender
key and signature, nonce, fee, balance, type rules, size (`max_tx_bytes`).
Blocks rerun the whole checklist from scratch, so a mempool bug cannot make an
invalid block valid. Failures carry a stable reason: `schema`, `network`,
`signature`, `nonce`, `balance`, `fee`, `type`, `size`, `duplicate`, `window`,
`registration`.

The list is the same; the pool adds one thing to it and hides nothing else. Before
the newcomer is checked, the pool decides which queues it would drop to make room
(section 14's bounds), validates the newcomer against the state those evictions
would leave, and only then removes them -- an admission that fails changes
nothing. The pool is also a *ranking heuristic, not a price*: a pending swap is
projected at the marginal price against the running reserves, while a block
settles every swap for a pool at one clearing price (10.7), so a balance read
from the pool is what the sender is likely to have, not what the block will pay.
The same rule applies to proofs, and there it decides *when*, not *whether*: a
`time_forfeit` proof whose timeout claim cannot finalise in the next block
(10.4) is held pending rather than offered, because a proof carries no fee and no
txid, so a builder cannot drop a refused one the way it drops a refused
transaction -- it would rebuild the same body on every poll and stop the chain.

The fee is covered, never overdrawn. The balance rule lives in the validator and
not in each type, because the applier debits the fee for every type it does not
close a hash lock for: an `availability`, `reveal`,
`remove_liquidity`, `timeout_dispute`, `timeout_answer`, `slash_evidence` or
`slash_equivocation` whose sender cannot pay is a `balance` rejection, exactly
like a transfer's. A `timeout_dispute` must also cover `timeout_dispute_bond`.
`apply_transaction` repeats the check and raises rather than debit, so a caller
that skipped validation gets an error instead of a debt. An `htlc_claim` or
`htlc_refund` is the exception: its fee may come out of the native amount the
escrow releases, which is what lets a taker with no ZQWX claim at all.

A balance is never negative. `Account` refuses to construct one, so a snapshot
written by this build cannot hold a debt; one written before the rule could, and
it is then a cache miss rather than a fork (section 11). A chain that ran before
this rule names `balance_invariant_height` in its `NetworkParams`, and applies
`State.repair_negative_balances` at the start of that block, before its
transactions. The repair clamps a debt to zero and is a no-op on a clean ledger,
so every node books it at the same height and derives the same state root. `None`
-- every chain launched by this tree -- means the rule holds from genesis.

### 10.1 Sender keys

Ed25519 is not key-recoverable, so a spend needs the sender's public key from
somewhere. Two sources are authoritative: a genesis allocation and a miner's
`register` transaction, both of which store the key on the account. An account
with neither (a plain recipient) puts `public_key` in the payload of its first
transaction; consensus then checks that the key re-encodes to the `from` address
before storing it. The reveal is self-authenticating, so no key registry and no
extra signature format is needed.

The stored key is *always* the 1985-byte hybrid blob (3970 hex). There is one
address version, one key length and one signature length, so a validator never
infers a scheme from unauthenticated data:

| Check | Rule |
| --- | --- |
| program | `0x01` and exactly 33 bytes; anything else is not an address |
| address | `H("sccp/v1/address", {algorithm, network, public_key})` over the full 32-byte digest |
| key | exactly 1985 bytes, scheme byte `0x01` |
| key ↔ address | the blob must re-encode to `from`; a different key or address fails `signature` |
| signature | exactly 3374 bytes, scheme byte `0x01`, both halves verify over `sha256("sccp/v1/pq-hybrid" \|\| 0x00 \|\| txid)` |

Because the address hash is not truncated, a quantum adversary gets no shortcut
from Grover's algorithm beyond the generic 128-bit preimage margin, and because
the algorithm name is inside the hash, a future scheme is a new address version
rather than a guess.

That 128-bit figure is a *preimage* margin, which is the claim an address makes.
Generic quantum collision search on SHA-256 is ~`2^85` and requires that much
quantum memory (Brassard-Høyer-Tapp), so the state root and the other folded
commitments rest on that memory hardness rather than on 128-bit collision
resistance. The distinction is recorded in `THREAT_MODEL.md` section 6 so that a
later move to SHA-512/384 or SHA-3 is a documented decision rather than a
surprise finding.

The relay roster and the epoch records carry the same blob. Verifiers of the
high-volume streams (moves, receipts) project its Ed25519 half explicitly
(`sccp.crypto.pq.ed25519_public_key_hex`); that projection is a documented part of
the one scheme, not a second way to spend.

### 10.2 Types and payloads

| Type | Payload keys | Effect |
| --- | --- | --- |
| `transfer` | `to`, `amount`, `public_key`\*, `max_fee`? | moves `amount` from `from` to `to`; `to != from`, `amount >= 1` |
| `register` | `public_key`, `engine`, `variant`? | stores key/engine and the chosen variant (`standard` when omitted). Registration is a **standing, bond-free identity** (docs/design/NO_BOND.md §3): it locks no capital and never expires, so there is nothing to renew; a banned key is refused |
| `register_token` | `ticket`, `display_name`, `symbol`, `ruleset`, `start_fen`?, `openings`?, `subsidy`, `initial_supply`?, `decimals`?, `halving_interval`?, `max_supply`?, `min_plies`?, `opening_book`?, `time_control_initial_ms`?, `time_control_increment_ms`?, `time_control_delay_ms`?, `time_control_first_moves`?, `time_control_periods`?, `public_key`* | adds an immutable variant token; `ticket` must be 16 lowercase hex characters (or a four-digit short form) and unused, and is the token's unique registration serial, deriving the internal `variant = "token-<ticket>"`; `display_name` is the user-chosen name and `symbol` is the printable ticker, both are display metadata and need not be unique; `ruleset` must name a shipped ruleset, `subsidy >= 1`, and the derived `H("sccp/v1/asset", {kind: "registered-token", ticket, decimals, ruleset})` must be unused; an optional `start_fen` pins a legal canonical start position for every game and overrides a beacon-selected ruleset start such as Chess960; `openings` are canonicalised to SAN for that ruleset from `start_fen` (1–40 plies per line); an omitted `opening_book` is `token-<ticket>` when the token declares openings, `none` when it pins a start without lines, and otherwise the network's `book_version`; credits `initial_supply` base units to the sender and counts them as minted; `max_supply` is whole coins and is set together with `halving_interval`; clock values are whole seconds expressed in milliseconds and use an increment or a delay, not both, with `time_control_periods` giving FIDE-style later periods. Legacy name-based payloads (`variant` with `symbol` and `display_name`) remain accepted for pre-ticket chains. |
| `register_witness` | `public_key` | registers a **standing, bond-free** clock witness; it locks no capital and never expires, and it counts for an epoch only from the one that opens after its registration block (8.4). Because clock duty is folded into the miner set (8.5) any roster miner may witness without a separate record; a banned key is refused |
| `update_registration` | `engine`, `public_key`\* | changes the declared engine fingerprint |
| `availability` | `epoch`, `max_games`, `commitment`, `public_key`\* | commits for `epoch = current + availability_lead`; `1 <= max_games <= rounds_per_epoch`; the committer must be a registered identity (no bond, docs/design/NO_BOND.md) and may not change a commitment |
| `reveal` | `epoch`, `nonce`, `public_key`\* | only valid in epoch `epoch - 1`, must open that epoch's commitment, may not change |
| `timeout_claim` | `match_id`, `certificate`, `last_move`, `clock_evidence`, `public_key`\* | opens a claim (10.4); a claim locks no bond (docs/design/NO_BOND.md §6). Only one claim attempt per match is allowed |
| `timeout_dispute` | `claim_id`, `move`, `move_signature`, `receipt`, `checkpoint`, `public_key`\* | the accused answers with the accused's next signed move, its witness-signed `MoveReceipt` and a hybrid `receipt` checkpoint; locks `timeout_dispute_bond` (10.4) |
| `timeout_answer` | `claim_id`, `clock_evidence`, `public_key`\* | the claimant answers a pending dispute with flag evidence whose witness-signed `received_at_ms` is no later than the disputed move receipt; burns a baseless dispute's bond and restores the claim (10.4) |
| `slash_evidence` | `evidence`, `proof_id`, `public_key`\* | forfeits an equivocating clock witness's unvested rewards and resets its finality weight (10.4); `proof_id` is refused here |
| `slash_equivocation` | `first`, `second`, `public_key`\* | forfeits the unvested coinbase and resets the finality weight of a miner that signed two different checkpoint hashes at one height (12.6); both signatures are checked against the accused's registered key |
| `create_pool` | `asset_a`?, `amount_a`, `asset_b`?, `amount_b`, `public_key`\*, `max_fee`? | creates the ordered pair's first pool; both sides positive and the omitted asset key means native ZQWX; shares are `isqrt(amount_a * amount_b)`, of which the network's `minimum_liquidity` (1,000) stay locked for the life of the pool and the creator is credited the rest, so a first deposit whose `isqrt` is at or below the floor is refused |
| `add_liquidity` | `pool_id`, `amount_a`, `amount_b`, `min_shares`?, `public_key`\*, `max_fee`? | deposits both sides; mints `min(amount_a * shares / reserve_a, amount_b * shares / reserve_b)` shares and charges only what those shares are worth, so a lopsided deposit keeps its change; `min_shares`, when present, refuses a mint below it |
| `remove_liquidity` | `pool_id`, `shares`, `public_key`\*, `max_fee`? | burns the sender's shares and pays both reserves pro rata; a full redemption deletes the pool |
| `swap` | `pool_id`, `asset_in`?, `amount_in`, `min_amount_out`, `deadline_height`, `salt`?, `public_key`\*, `max_fee`? | a limit order with an expiry: filled at its pool's single clearing price for the block (10.7), or cancelled if that price misses `min_amount_out`; omitted `asset_in` means ZQWX; `deadline_height` must be within `[height, height + 1,000]`; a `salt` turns it into the reveal half of a commit-reveal order (10.8) |
| `swap_commit` | `commitment`, `expires_at_height`, `public_key`\*, `max_fee`? | commits to one swap without publishing it (10.8): `commitment = H("sccp/v1/swap-commit", {sender, pool_id, asset_in, amount_in, min_amount_out, deadline_height, salt})`; `expires_at_height` lies in `(height, height + 1,000]`, and a live digest cannot be committed again |
| `htlc_lock` | `hashlock`, `timelock_height`, `beneficiary`, `amount`, `asset`?, `public_key`\*, `max_fee`? | moves `amount` into consensus escrow under `sha256(preimage) == hashlock`; `timelock_height > height`; omitted `asset` means native ZQWX |
| `htlc_claim` | `htlc_id`, `preimage`, `public_key`\* | signed by `beneficiary`, valid only before `timelock_height`, checks the preimage, pays the escrow and records the revealed secret |
| `htlc_refund` | `htlc_id`, `public_key`\* | signed by the original locker, valid only at or after `timelock_height`; mutually exclusive with a claim |

\* optional: only needed for an account whose public key the chain does not
already know (10.1).

`max_fee` (0.76.0) is the sender's own ceiling on `fee`, and it is optional on
exactly the seven value-moving types: a transaction a service or relay assembles
and the sender signs. `fee` has always been signed, so nobody can change it after
the fact -- what the key adds is a *stated* bound, so a builder that wants to pay
the miner more than the sender agreed to has to produce a transaction the sender
would have to sign again. The rule is `min_fee <= fee <= max_fee`, checked with
`network.fee_ceiling` (the network's own cap, `None` on the shipped networks) in
one place for every type; a stated ceiling that is not a positive integer is a
schema failure, and a fee above either ceiling is a `fee` failure. `max_fee` rides
into the txid with the rest of the payload, so omitting it to dodge the check is a
different transaction that does not verify.

The `register_token` payload does not accept `max_games_per_block`. Nothing read
it -- how much of a token reaches a block is the scheduled `k`, and the roster
decides how many proofs exist -- so a limit that was declared, validated and
served while no consensus check consulted it was removed rather than published
as a promise. A payload that still carries the key fails as an unknown field
instead of being quietly dropped.


A registered token's identity is its asset id, not its display name or ticker.
The ticket is a unique registration serial: it selects the internal variant name
and salts the id, so two registrations may choose the same `display_name` and
`symbol` and still produce different assets. A ticket is normally 16 lowercase
hex characters (8 random bytes, a 2^64 namespace); the finite four-digit space is
retained only for the shipped C960 token and pre-existing registrations. Name
and ticker lookups are therefore convenience aliases that resolve only when one
token uses the value; balances, pools and transfers always name the asset id.
C960 follows the same rule: the shipped networks register it with ticket `0960`
and internal variant `token-0960`, and it has no privilege a later registration
lacks. A custom token is never a consensus parameter: only standard chess is the
network's own variant, and every other variant -- C960 included -- is consensus
state whose proofs are unweighed extras (section 12.2).

`htlc_id = H("sccp/v1/htlc", {from, nonce})`. A claimed or refunded record stays
in state (and in `state_root`) for `HTLC_CLOSE_RETENTION_BLOCKS` (1,000) blocks,
so an explorer and the counterparty can read the preimage; a lock has no preimage
until a claim reveals it, and a lock that is never closed is never reclaimed. A
record buried that deep is deleted by the block-connect sweep (section 12), so
the delete height depends only on its `closed_at_height` and the block height and
every node deletes the same leaf. A native claim or refund may pay its network fee
out of the amount being released, which lets a bridge taker who holds no ZQWX
claim the first leg. The hash is plain SHA-256, not a domain hash, because the
Ethereum contract checks the same 32 bytes.

The DEX's swap fee is `dex_fee_bps` (30 basis points by default). It is charged
inside the curve and stays in the input reserve, so it belongs to the pool's
liquidity providers rather than to the miner. Every DEX transaction still pays
its ordinary fee in native ZQWX.

There is no `endpoint` field. A registration used to carry a "where this miner
can be reached" string, stored in the account leaf and required by shape alone:
no consensus rule read it, the chain never dialed it, and its only consumer was
the off-chain provenance projection that let a relay steer a pairing the verifier
could not reproduce (section 7). It bought a permanent, enumerable, world-readable
claim that cost a miner its privacy and the network its liveness, so it is gone:
`register`, `register_witness` and `update_registration` no longer accept the key,
and an account leaf no longer has a place to keep one. Where a miner is reachable
is the relay's business (`RelayConfig`, section 8) and the operator's, not the
ledger's.

### 10.3 Coinbase

Every block above genesis carries exactly one coinbase: an *unsigned* `transfer`
from the miner to itself with `nonce = 0`, `fee = 0` and
`payload = {to: miner, amount: native_subsidy + fees}`. When the block settles a
custom token, the payload also carries `variant_rewards = {asset_id: amount}`,
the token's scheduled subsidy for this block (minted once per variant per block,
whatever the number of that variant's proofs), and that token's mint is divided
as section 12.2 sets out: its time-forfeit witnesses first, then the sealer's
settlement share, then the winning proofs. Its authorisation is the block seal,
not a signature, so it is never applied as an ordinary transaction and consumes
no nonce.
`native_subsidy = params.subsidy >> (height // halving_interval)`, clamped so
minted supply never exceeds `max_supply`, and it is minted only when the block
carries at least one weighed (standard-chess) proof. Each custom token has the
same schedule on its own asset, with `minted_assets[asset]` (which includes the
registration's `initial_supply`) capped at `max_supply * 10**decimals` base
units. The credited amounts mature after `coinbase_maturity` blocks
(`immature` becomes spendable) and a body transaction may not imitate a
coinbase; a token's time-forfeit witness slice is spendable at once, exactly as
the native one is.

### 10.4 Timeout settlement

A losing seat can always stall, so a flag must settle without its cooperation.
The lifecycle (implemented in `src/sccp/chain/timeout.py`) is:

1. `timeout_claim` — from one seat of the match, carrying the certificate, the
   claimant's own signed `last_move`, and `clock_evidence` whose `final` flag
   receipt is for ply `last_move.ply + 1`, names the *other* seat, shows `0` ms
   for that seat and a positive clock for the claimant, matches the certificate's
   `time_control`, and carries at least `clock_witness_quorum` signatures from
   seats that may witness the certificate's epoch (registered witnesses whose
   registration predates the epoch and the epoch's roster miners, **minus the
   match's own two seats**, see 8.4 and 8.5). There is
   **no bond** (docs/design/NO_BOND.md §6): the claim is gated by its fee and its
   witness quorum. The record gets `deadline_height = height +
   timeout_dispute_window`. Only **one claim attempt per match** is allowed, ever;
   a durable `timeout_claim_attempts` record survives pruning of the claim record.
   The claim record itself is pruned `2 x claim_window` blocks after it is
   finalised or its dispute resolved.
2. `timeout_dispute` — from the **accused** seat only, at or before
   `deadline_height`, carrying its own signed move at exactly the next ply
   (`move.ply == last_move.ply + 1`, with the correct network, seat, turn parity
   and signature), a witness-signed `MoveReceipt` for that exact move, and a
   hybrid `StreamCheckpoint` of kind `receipt` over `receipt_root(network,
   receipt)`. Both the receipt's Ed25519 signatures and the checkpoint's hybrid
   signatures need `clock_witness_quorum` witnesses from the match's eligible
   witness set. The dispute locks `timeout_dispute_bond` for
   `timeout_dispute_window` blocks from the dispute block and cancels the claim
   for its answer window. A forged offline move has no witness receipt and is
   refused.
3. `timeout_answer` — from the **claimant** seat only, at or before the dispute's
   answer deadline, carrying flag `clock_evidence` at the disputed move's ply
   whose witness-signed `received_at_ms` is **no later than** the disputed move
   receipt's. A flag receipt at or before the move receipt means the game was
   already flagged when the move arrived, so the move was never accepted: the
   dispute is baseless, its bond is burned, and the claim is restored and may
   finalise after its original deadline. Without an answer by the deadline the
   dispute stands, its bond is returned, and the claim can never finalise.
4. Finalisation is not a transaction: when a `WinProof` with
   `termination = "time_forfeit"` and `timeout_claim_id` is accepted, the claim
   must exist, match the proof's certificate, be opened by the proof's winner
   and not be disputed without a successful `timeout_answer`. A claim may only
   finalise in a block **after** its deadline. The proof is a proof like any
   other, so the game must reach the variant's `min_plies` (3.2): a flag short of
   the floor finalises nothing and the relay abandons it as a no-show (8.4).
5. **Witness pay.** Settlement does not punish the staller: the flagged seat
   loses the game and earns nothing, which is punishment enough, and there is no
   bond to seize. Instead the block that finalises the claim pays the witnesses
   whose final flag receipt settled it a slice of that block's **mined subsidy**
   -- `subsidy * witness_time_forfeit_share_bps / 10000`, 10% by default -- taken
   out of the miner's coinbase so total issuance is unchanged. The slice is split
   in equal parts across the distinct witnesses named by the `time_forfeit` proofs
   the block carries, with the integer-division remainder to the lowest-address
   witness so the credits sum to exactly the slice. Only addresses that could
   witness the proof's epoch are paid (the set in point 1), so the block a forged
   claim settles cannot reimburse the seat it was bought for. A custom token's
   forfeit pays its witnesses the same slice of **that token's** mint, in the
   token, by the same split (section 12.2): the native slice funds standard chess
   only, and a token's flag games never reach into ZQWX accounting.

`slash_evidence` covers clock-witness equivocation only: it carries
`evidence = {witness, receipts}` with exactly two receipts of the same
`(match_id, kind, ply)`, different contents and valid signatures from the named
witness. The witness may be a dedicated registration or a miner on a roster (clock
witnessing is folded into the miner set, 8.5); there is **no bond** to require
(docs/design/NO_BOND.md §5). The equivocator forfeits its unvested coinbase
earnings -- the native ledger (`Account.immature`, added to `State.burned`) and
every variant-token coinbase (`Account.immature_assets`, added to
`State.burned_assets`) -- its finality weight (`miner_stats.wins`) resets to zero,
and it is `banned_until = height + unbond_delay`.
Equivocation about proofs (`proof_id` in the payload) is refused here: the only
on-chain invalidation there is a rejected proof, which block validation already
handles (section 9).

### 10.5 One post-quantum identity

A key is hybrid Ed25519 + ML-DSA-65 (NIST FIPS 204, category 3). Two encodings are
self-describing by a leading scheme byte:

```text
public key = 0x01 || ed25519_pub(32) || mldsa65_pub(1952)   = 1985 bytes
signature  = 0x01 || ed25519_sig(64) || mldsa65_sig(3309)   = 3374 bytes
```

Both halves are derived from one 32-byte master seed with HMAC-SHA-256 domain
separation (`sccp/v1/pq/ed25519` and `sccp/v1/pq/mldsa65`), so a mnemonic backs
up the whole account and neither half can be replayed as the other.

Scheme byte `0x02` is **reserved** for the hash-based third leg and is not valid
on any 0.x chain:

```text
public key = 0x02 || ed25519_pub(32) || mldsa65_pub(1952) || slhdsa128s_pub(32)
signature  = 0x02 || ed25519_sig(64) || mldsa65_sig(3309) || slhdsa128s_sig(7856)
```

Reserving the identifier is not deploying the scheme: a key or signature whose
first byte is `0x02` fails to parse, a keyfile whose `scheme` is not
`ed25519-mldsa65` fails to load, and `tests/unit/test_pq.py` pins both, so a chain
running this release has exactly one scheme and says so. The reservation exists so
the migration in `docs/design/PQ_MIGRATION.md` starts from a fixed number; the
decision to defer it is recorded in `docs/design/THREAT_MODEL.md` §6 (audit
PQ-01), together with the price.

A **transaction signature** covers the txid digest of section 10 through
`sha256("sccp/v1/pq-hybrid" || 0x00 || digest)` with the FIPS 204 context
`sccp/v1/hybrid-ed25519-mldsa65`. Verification is the conjunction: invalid unless
*both* halves verify, so an attacker must break Ed25519 and ML-DSA-65.
**Certificates, results and stream checkpoints** use the same construction over
their own `H(domain, payload)` digests. **Moves, clock receipts and gossip
envelopes** use Ed25519 over `H(domain, payload)` directly, because they are
per-ply data; each is anchored by a hybrid commitment (section 8.5).

The keyfile (`src/sccp/crypto/wallet.py`) is `version: 2` with `"scheme": "ed25519-mldsa65"`, and
it is the only version. A version-1 (Ed25519-only) keyfile, or a `scheme` other
than `ed25519-mldsa65`, is refused with a typed error rather than upgraded in
place: silent upgrading would be a downgrade attack waiting to happen.

The header also names its own scrypt cost, which makes opening a keyfile a
request to spend whatever the file asks for, so the cost is bounded wherever a
header is built — the loader and the writer alike: `2**10 <= n <= 2**20`,
`r <= 16`, `p <= 4` and `n * r <= 2**23` (scrypt memory is `128 * n * r` bytes,
so the ceiling is 1 GiB). `DEFAULT_KDF` (`N=2**17, r=8, p=1`) sits well inside
them; a header outside them is refused before a byte is derived.
`src/web/src/lib/keystore.ts` applies the same bounds, because the browser and
the CLI have to agree on which files they will open.

**Nothing classical is left.** The dual-path plumbing of the earlier optional
feature is gone, not deprecated:

| Removed | Why it was a seam |
| --- | --- |
| address version `0` and its truncated hash | two program shapes, two hash domains |
| `ADDRESS_VERSION` dispatch in `encode_address` / `decode_address` | a scheme choice inside address parsing |
| `HybridSignatureHex` / `TxSignatureHex` unions | a classical signature could satisfy a hybrid field |
| scheme dispatch in `chain/tx.py` (key length → verifier) | an attacker aims at the branch |
| `SCHEMES`, `SCHEME_ED25519`, `KEYFILE_VERSION_PQ`, `DEFAULT_KDF` | two keyfiles, two KDF profiles |
| `--scheme` / `--kdf-n` scheme selection | an operator could mint a weak account |
| `SigningKey = Keypair \| HybridKeypair` | a type-level invitation to dual paths |
| web `HYBRID_ADDRESS_VERSION` refusal and `isHybridSignatureHex` | a second address/signature shape in JS |
| "a hybrid key cannot mine" guard | the opposite of the point |

The acceptance invariants, checked by `tests/unit/test_pq.py` and the codebase
itself:

```text
SCHEMES, SCHEME_ED25519, SigningKey, ADDRESS_PQ, encode_hybrid_address  -> 0 hits
ADDRESS_VERSION                                                        -> exactly 1 (value 1)
sccp wallet new --scheme ...                                           -> exit 2 (no such option)
keyfile                                                                -> version 2, scheme ed25519-mldsa65
transaction signature                                                  -> always 6748 hex
```

**Fail closed on a backend without ML-DSA.** Verification returns `False` for
everything when the OpenSSL build exposes no ML-DSA provider, and key generation
raises `PQUnavailableError`. A node or miner must refuse to start rather than run
a chain whose signatures it cannot make or check; `sccp node run`, `sccp miner
run` and `sccp devnet up` check `pq_available()` at startup.

**Browsers.** `src/web` re-implements canonical JSON, bech32 (version 1), both
halves of the hybrid key, addresses, tx bodies/txids and the commitment fold. It
can therefore create and derive an account, verify every stream signature and a
result's `move_commitment`, and *produce* hybrid signatures: `keys.ts` derives
ML-DSA-65 through `@noble/post-quantum`, whose FIPS 204 key generation is
byte-identical to `cryptography`'s for the same sub-seed, so the bytes the tab
signs are the bytes the node and the relay verify. Ledger transactions
(`signTransaction`) are hybrid; moves stay Ed25519 because section 8.5 keeps that
stream classical. The hidden legacy Play view still contains proof-verification
and result co-signing code, but Play is unsupported. `sccp wallet sign-result
--payload <hex>` remains an alternative when a match client hands you a result
payload and the key is outside the browser.

### 10.6 Liquidity pools

A DEX pool is consensus state, not a contract account. It has an ordered pair
`(asset_a, asset_b)` — the empty string means native ZQWX — two integer reserves
and an LP share ledger keyed by address. `pool_id` is
`H("sccp/v1/pool", {asset_a, asset_b})`, so both nodes derive the same id from
either side order.

The curve is `x * y = k`. A swap with `fee_bps = dex_fee_bps` pays

```text
amount_out = amount_in * (10000 - fee_bps) * reserve_out
             / (reserve_in * 10000 + amount_in * (10000 - fee_bps))
```

rounded down. The fee remains in the input reserve. An initial deposit mints
`isqrt(amount_a * amount_b)` shares, of which the network's `minimum_liquidity`
(1,000 on the shipped networks, committed by `rules_hash` since 0.76.0) are
**locked**: they are part of `total_shares`, so every later deposit
prices against them, but no address owns them, so no redemption can ever name
them. A first deposit whose `isqrt` is at or below the floor is refused, because
such a pool would have nothing left to credit its creator. Later deposits mint
the minimum of the two proportional share counts and are charged exactly what
those shares are worth, rounded up; the rest of a lopsided deposit stays with the
sender instead of being donated to the pool. Removing shares pays each reserve pro
rata, rounded down. The chain refuses a redemption that would pay zero of either
side, and deletes the pool when the last share is burned.

All reserves are integer base units. Fees for DEX transactions are still paid in
native ZQWX, so an account swapping a variant token needs a small ZQWX balance.
Creating a pool costs nothing beyond the ordinary transaction fee, and the locked
floor is the only protocol-owned liquidity: the first deposit is the whole of `k`,
and a pool whose first deposit cannot fund the floor is refused rather than
created.

A deposit's share count is set by reserves the depositor may not have chosen: the
first depositor chose them, and with integer arithmetic a skewed pair can price a
later deposit at one share. `add_liquidity` therefore carries `min_shares`, the
same kind of bound a swap puts on `min_amount_out`. It is optional and defaults to
zero on the wire, keeping a payload that omits it valid; the wallet fills it with
the mint its own quote promised, so a depositor refuses rather than accepts a
price somebody else set. Genesis pools are exempt from the locked floor: their
deposit is committed by the genesis hash rather than by a transaction, and the
floor only bounds what a *later* depositor can be charged, which the exact charge
above already does.

### 10.7 Swap execution: one clearing price per pool per block

A swap carries `deadline_height` as well as `min_amount_out`. It is a limit
order with an expiry, and a block fills every order for a pool at **one price**:

1. Before any transaction in the block is applied, the block's swaps are grouped
   by pool and direction from their payloads alone.
2. For each pool, the totals `in_a` and `in_b` are priced against the reserves
   the block started with:
   `out_a = curve(reserve_a, reserve_b, in_a)` and
   `out_b = curve(reserve_b, reserve_a, in_b)`. If paying both directions would
   overdraw either reserve, both outputs are scaled by one common factor, which
   is a pro-rata fill: every order keeps the same price and receives a smaller
   share.
3. Each order receives `amount_in * out_direction / total_in_direction`. If that
   share is below its `min_amount_out`, the order is **cancelled**: it takes
   nothing, pays nothing, and still consumes its nonce and fee. An order is
   filled or cancelled, never topped up at a worse price.

Because the price is fixed from the block's start-of-block reserves and the
block's whole swap set, neither the position of a swap inside the block nor the
order a builder lists transactions in can change what it receives. Two swaps of
the same size in one block pay the same price. A node applies the auction in
`chain/tx.py: plan_swaps` and `chain/dex.py: clear_pool`; the block validator
computes it before applying any transaction, so every node derives the same
fills. The **builder** computes it too, and that is not a formality: it prices the
body it is about to seal by applying that body with `apply_block_body`, exactly as
a validator will, because the pool it selects from prices a swap at the marginal
price against its running projection rather than at the clearing price. A
transaction the pool admits can therefore be one the block refuses -- typically a
transaction spending the proceeds of a swap in the same block, which the clearing
price pays less for. When that happens the builder drops the named transaction
from its pool and selects again, so the chain still advances; the dropped
transaction is refused rather than mined at a worse price, and its sender must
re-sign. A pending swap in the pool, and any balance derived from one, is
provisional until a block settles it.

`deadline_height` is the last height that may include the order. It must lie in
`[height, height + MAX_SWAP_DEADLINE_BLOCKS]` (`1,000` blocks) at validation, so
a signed order cannot sit in a mempool indefinitely and then be mined at a price
its signer never saw. `sccp dex swap` sets it twenty blocks past the chain head
and `--deadline-blocks` overrides that; the browser wallet does the same.

Two residual properties remain, and are deliberate:

- a swap whose share is cancelled still pays its fee, because the block space it
  occupied was bought; a client that wants certainty re-signs with a wider
  `min_amount_out` rather than assuming a fill;
- if an earlier transaction in the same block removes liquidity from a pool, a
  fill that no longer fits the remaining reserve is cancelled rather than
  partially paid. The price still does not depend on order; only the quantity,
  in the one case where the liquidity that backed it left in the same block.

`BIG_PICTURE.md` section 6 and `THREAT_MODEL.md` section 4 record the design and
its residual risks.

### 10.8 Commit-reveal swaps: hiding an order until it executes

Single-price clearing makes *ordering* worthless (10.7), but a mempool is still
public: an order's pool, side, size and floor are visible before its block
exists. A trader who cares about that can buy the same order in two
transactions:

1. `swap_commit` publishes
   `commitment = H("sccp/v1/swap-commit", {sender, pool_id, asset_in, amount_in,
   min_amount_out, deadline_height, salt})` and an `expires_at_height`. `asset_in`
   is the empty string for native ZQWX, exactly as in `pool_id` and in state, so
   one order has one spelling. The block that carries the commitment learns the
   digest, the expiry and the sender -- nothing about the order.
2. A `swap` carrying the same terms and the `salt` in its payload is the reveal.
   Validation recomputes the digest from the reveal's own payload and looks it up
   in state, so the two transactions cannot disagree about a term: changing any
   field produces a different digest, and a digest the chain does not hold is
   refused. The applier recomputes it once more to consume the record.

The rules that keep that pair from being an attack surface:

- **A reveal must be mined in a later block than its commitment.** A block that
  lists both is invalid in either order, so a builder cannot make an order valid
  by ordering it after its own commit -- this rule removes an order dependency
  instead of adding one.
- **A mempool will not hold a reveal before its block exists.** Admission
  validates against the state the next block starts from *with the pool's
  pending transactions already applied*, so a reveal submitted while its own
  commitment is still pending is refused. It becomes valid once the commitment's
  block exists, which is why `sccp dex swap --private` polls for that block
  instead of submitting both at once.
- **A commitment is single use.** The reveal consumes the record, so a copy of
  the same reveal that a peer re-broadcasts cannot execute the order twice.
- **Expiry bounds the state.** `expires_at_height` must lie in
  `(height, height + 1,000]`. The record is dropped at the start of the first
  block above that height, before the block's transactions run, so a commitment
  expiring at `h` is still revealable *at* `h` and not at `h + 1`. An unrevealed
  commitment therefore costs its fee and leaves the state within 1,000 blocks.
- **A live digest cannot be committed again.** The same commitment may be
  re-committed once its record is pruned, which is how a trader retries a
  transaction that never confirmed instead of paying for a new salt.
- **No funds are escrowed.** A commit reserves nothing; the reveal must still
  afford its input and fee at the price the pool has when it executes. An order
  the auction cancels (10.7) spends its commitment too: an order is one shot
  either way.

What it does **not** hide: that a given address is trading, and -- once the
reveal is mined -- what it traded, because the reveal is an ordinary `swap`
signed by the same sender. An unrevealed commitment hides its terms permanently;
a revealed one hides them only until its block. The pair also costs two
transaction fees, which is the price of pre-trade privacy and the reason
`sccp dex swap` only takes that path when asked.

`sccp dex swap --private` does the pair in one command: it commits, polls
`GET /v1/transactions/{txid}` on the node named by `--node` (required, since that
is what says when the commitment has a block) until the commitment is mined
(`--reveal-timeout`, 120 s by default), and reveals from a second signed
transaction. The salt is generated in the process and never printed, so a shell
history or a process list cannot leak it; dying between the two submits costs the
commitment's fee and nothing else. The browser wallet has no commit-reveal path:
it signs public swaps.

## 11. Ledger state

The state is a deterministic, integer-only object (`src/sccp/chain/state.py`);
nothing in it reads a clock, a random source or the network. It holds one
`Account` per address:

| Account field | Meaning |
| --- | --- |
| `balance`, `immature` | spendable and maturing native ZQWX base units |
| `assets`, `immature_assets` | spendable and maturing variant-token balances keyed by asset id |
| `nonce` | next valid transaction nonce |
| `public_key` | the spend key, once known (10.1) |
| `variant` | the miner's registered chess variant (`standard` is native) |
| `registered_until_epoch`, `engine`, `banned_until` | registration metadata; `registered_until_epoch` no longer expires or gates matching, and there is no bond field to track (`docs/design/NO_BOND.md`) |

alongside the proof and match registries (`game_hash -> proof_id`, match id ->
epoch/round/seats), per-miner stats (wins, games), per-epoch records (beacon,
roster, quotas, matchable flag), the availability commitments and reveals (by
epoch), the clock
witness registry, open/closed timeout claims, the DEX pools
(`pool_id -> {asset_a, asset_b, reserve_a, reserve_b, total_shares, shares}`) and
the live commit-reveal records
(`commitment -> {sender, expires_at_height, committed_at_height}`, 10.8).

`state_root` commits to a `key -> canonical JSON value` map. Account keys are
bech32 addresses, and an account leaf commits to every field of the table above.
When the chain has DEX pools, hash locks, unrevealed swap commitments or
registered tokens, it also commits one leaf per pool under the key
`pool:<pool_id>`, one per hash lock under `htlc:<htlc_id>`, one per commitment
under `swap_commit:<commitment>` and one per token under `token:<name>`, so
reserves, LP positions, escrowed secrets and the right to reveal an order are as
authenticated as balances, and no namespace can collide with an address. A
claimed or refunded hash lock is a leaf only until it is buried
`HTLC_CLOSE_RETENTION_BLOCKS` (1,000) blocks; the block-connect sweep then deletes
it, which bounds the trie by recent locks instead of by every lock ever made
(section 10.2). The finalised checkpoint (section 12.6) is one leaf under the key
`finality`, present only once a checkpoint is final.

The map is committed by a **binary radix trie**: the shape of the tree follows
from each key's own hash, never from which other keys happen to exist.

| Element | Bytes committed |
| --- | --- |
| path | `sha256("sccp/v1/state-key" + 0x00 + utf8(key))`, 256 bits |
| leaf | `sha256(0x00 + utf8(key) + 0x00 + canonical_json(value))` |
| branch | `sha256(0x01 + depth:2 + nbits:2 + prefix + left + right)` |
| empty subtree | 32 zero bytes |

`depth` is the number of path bits consumed before the branch, `nbits` the
number of bits it skips and `prefix` those bits left-aligned and zero-padded to
`ceil(nbits / 8)` bytes. Every one of them is hashed, so nothing about a node's
position is implied by the walk and a proof cannot move a subtree by lying about
how many bits it skipped.

Unary paths are compressed into the prefix: a branch always has two non-empty
children, and a branch that would be left with one is replaced by its survivor
with the two prefixes joined. An update therefore rewrites only the branches on
that key's path -- at most 256, and 18 at 50,000 leaves -- which is why a node
can carry the tree across blocks and across speculative copies instead of
re-deriving the root from the whole ledger (docs/design/CAPACITY.md section 1).
Two distinct keys whose paths are identical would have to share a leaf; that is
refused rather than merged.

A membership proof is the leaf plus the `(nbits, sibling digest)` pair of every
branch on the way down; an absence proof ends either at an empty subtree, at a
leaf whose key differs, or at a branch whose prefix contradicts the query's own
bits, which is supplied in full so the verifier can recompute it. The verifier
re-derives each prefix from the key's path, folds the siblings back up and
compares the result with the header's `state_root`.

`roster_root` is the sorted fold of section 1 over the epoch's roster,
committing only `{public_key, max_games}` per member plus `variant` for
non-standard members. Both roots are recomputed rather than trusted. Committing
only those two fields is what lets an epoch record carry the recent-opponent hint
of section 7 without moving the root: the hint changes which pairing a proof may
use, never the header a boundary block commits.

Snapshots are JSON with the top-level keys `network`, `height`, `tip_hash`,
`accounts`, `proofs`, `proof_ids`, `matches`, `miner_stats`, `epochs`,
`availability`, `reveals`, `witnesses`, `timeout_claims`, `difficulty`,
`last_k_change_height`, `timestamps`, `minted` and, when non-empty, `pools`,
`htlcs`, `swap_commits` and `timeout_claim_attempts`. A
snapshot is a *cache*: a node starts its replay at the newest one, and checks it
against the block that produced it. Two things make that safe. The snapshot block's
own header commits to the root of the state it produces, so a row whose state
does not reproduce that root is dropped before anything is connected; and the
**first block after the snapshot** commits to the root of the entire state it
produces, so a wrong balance, a missing account or a stale registry fails that
block's `state_root` check and the node replays from genesis instead of serving a
state the chain never had. A snapshot that will not load at all -- malformed JSON,
an account the ledger refuses to construct, a height the block table does not know
-- is logged and ignored for the same reason. That is why a state this build
refuses to construct is never fatal to a node that can still read its blocks;
`--from-scratch` skips the cache entirely, and what is *not* a cache miss is a
stored tip that disagrees with the block table, which is an error rather than a
replay. A node keeps a bounded number of snapshots (four by default,
`--snapshot-keep`); the blocks themselves are never pruned, because a pruned body
cannot be re-served or replayed.
`timestamps` carries `max(MTP_WINDOW, retarget_interval)` entries (section 12.1),
which is the whole window the retarget rule reads. A restart never takes that list
on trust beyond the attesting block: the replay from the snapshot runs every
following block through validation, and a snapshot written by a build that kept a
short timestamp window fails the first block whose median-time-past it cannot
compute correctly.

## 12. Blocks, difficulty and fork choice

A block is a header plus a body of *one* coinbase, a list of transactions and a
sorted list of win proofs. The header commits, in wire order, to:

| Header field | Rule |
| --- | --- |
| `version` | `1` |
| `network` | the chain's `network_id` |
| `height` | parent height `+ 1` (`0` for genesis) |
| `prev_hash` | the parent's block hash; 32 zero bytes for genesis |
| `merkle_root` | body merkle root, below |
| `state_root` | the state merkle root *after* the block (section 11) |
| `roster_root` | the epoch roster root (section 11) |
| `timestamp` | strictly greater than the median of the last 11 timestamps, at most 2 h ahead of the verifier |
| `epoch` | `height // epoch_length` |
| `beacon_hash` | the epoch's `B_e` (0 before the first matchable epoch) |
| `drand_round`, `drand_signature` | present only on the block that opens an epoch with a beacon on a drand network: the derived round and its 48-byte signature (section 6) |
| `finality` | optional `FinalitySet` for an earlier epoch-boundary checkpoint; omitted from the preimage when absent (section 12.6) |
| `wins_required`, `seal_bits` | exactly the values the retarget schedule yields |
| `seal_nonce` | the value the miner ground for the seal |
| `proofs_settled` | how many of the body's proofs are *weighed*: standard-chess wins by this header's `miner`, never a custom token's extra (section 12.2). Replayed by the proof-count retarget in place of the body's length, so the schedule stays a function of headers alone |
| `miner` | the coinbase payee; the required winner of every weighed proof, and the only address a standard-chess proof may be won by |
| `rules_hash` | present **only at height 0**: `H("sccp/v1/rules", params)` over every consensus-relevant `NetworkParams` field (section 15). Every later header omits it and a header that carries one is `BlockFailure.SCHEMA` |

`block_hash = H("sccp/v1/header", header)`. The two drand keys enter the hashed
mapping only when they are present, never as nulls, so a header without an
attestation hashes exactly as it did before drand became a network parameter.
`merkle_root` is the merkle root of
the ordered list `[coinbase_txid, txid..., proof_id...]` — *given* order, no
sorting, leaves `sha256(0x00 || str(index) || 0x00 || canonical_json(item))`, an
odd node promoted unchanged, and the 32-zero-byte hash for an empty body. Genesis
therefore has a zero body root and no coinbase.

### 12.1 The seal and difficulty

`block_work(seal_bits, k) = (1 << seal_bits) + k * 65536` is what a header
*declares*. Fork choice credits `earned_work`: the same expression minus
`k * 65536` when the block carries fewer than the `k` weighed proofs it owes
(section 12.2: standard-chess wins by the sealing miner and nothing else). A
bootstrap block and a heartbeat block (section 12.2) carry none, so each earns its seal
work alone; crediting the chess term regardless would let a proofless branch
claim work nobody performed. A chain's weight is the sum of earned work over its
blocks, so depth plus work *actually performed* decide forks. Genesis is the
root and contributes its declared work as a constant every chain shares.

The seal is valid when `int(block_hash, 16) < 2 ** (256 - seal_bits)`; with
`seal_bits = 0` every hash passes, which is why testnet and devnet can seal for
free. `wins_required` (`k`) is the real cost: it is the number of verified chess
wins a block must carry. Both values are retargeted from the parent's timestamps
every `retarget_interval` blocks, comparing elapsed time with
`expected_interval_seconds`: slower than 4/3 of the target lowers `seal_bits` by
one bit and may lower `k`, faster than 3/4 raises them. `k` is clamped to
`[k_min, k_max]`, may change at most once per epoch, and never within
`epoch_length` blocks of the previous change (so open claim windows survive).

A retarget reads `retarget_interval` timestamps, so a chain retains
`max(MTP_WINDOW, retarget_interval)` of them, where `MTP_WINDOW` is the
11-timestamp median-time-past window the `timestamp` rule above uses: 11 on
testnet and devnet, 40 on mainnet. The window is derived from the parameters
rather than fixed, because a chain that kept only the 11 the median-time-past rule
needs could never fill mainnet's 40-sample window, and a retarget it cannot
evaluate must not silently carry the parent's difficulty forward -- that is a
different schedule, not a weaker check of the same one. Every writer of the list
(`chain/block.py`, `miner/block_builder.py`) and every reader that replays one
(`light/headers.py`) uses `sccp.chain.difficulty.recent_timestamp_window`, and
`next_difficulty` refuses a retarget height handed a shorter list.

A header that declares easier values than the schedule is invalid, so every node
derives the schedule itself. A miner therefore controls the schedule through the
timestamps it writes: a chain mined faster than `target_block_seconds` is
answered with a higher `k`, and one block then has to carry that many verified
wins. A deployment whose roster cannot supply them paces its miner at the target
interval instead -- `sccp node run --mine-interval-seconds`, and the bootstrap
scripts, which synthesize timestamps one target interval apart -- so the
retarget window stays in its neutral band.

### 12.2 Proof rules

A block at `height` must carry exactly `required_proofs(height, k)` proofs, which
is `0` up to and including the end of the bootstrap window (the bootstrap
exemption, a pure function of the parameters) and `k` afterwards. The window is
the last block of the first realizable matchable epoch, and on a network whose
genesis allocates nothing it is stretched to `coinbase_maturity + 1`
(`bootstrap_covers_maturity`). The reason is a one-transaction dependency: a
roster is built from `register`, `availability` and `reveal` transactions, every
transaction pays a fee, and the only balance a premine-free chain can pay one
with is a coinbase older than `coinbase_maturity`. The first coinbase is
credited at height 1 and spendable at `1 + coinbase_maturity`, so mainnet's
window ends at height 101 rather than at the epoch bound of 79; a window that
stopped at 79 would owe three proofs at a height where no account on the chain
could buy the transactions that produce one. Each
proof must: name this network, and name this header's `miner` as its winner when
it is a standard-chess proof (a custom token's proof may be won by anyone, and is
an extra); reference an
epoch that ended before this block's epoch and that has a matchable roster, with
the winner on that roster; use a `game_hash` and `proof_id` not already on the
chain and not repeated in the block; sit inside
`(epoch_end, epoch_end + claim_window]`, i.e. settle from the first block of the
next epoch until the claim window closes; carry the matchup the epoch roster and
beacon derive, which is the only pairing rule (section 7) -- a rematch of two
miners the beacon draws together is paired and settles like any other, because
nothing else may move a pair; declare `low_ply` as `plies < variant.min_plies`
and be at least that many plies long, whatever its termination (section 3.2);
and carry `move_evidence` only for `checkmate` and `clock_evidence` for
`time_forfeit`.
Proofs are ordered by `proof_id`, which makes the body canonical.

**Only weighed proofs fill the quota.** A proof is *weighed* when it is a
standard-chess win by the miner that seals the block, and nothing else ever is.
There are two kinds of token on this chain: native **ZQWX**, which is standard
chess -- the trusted game, the asset the block subsidy is paid in, and the only
thing a block's quota is filled from -- and **custom tokens**, every other
variant, C960 included. A custom token is a permissionless registration
(section 10): its registrant picks the ruleset, `min_plies`, the start position,
the time control and the subsidy, so a single fee buys a variant whose games can
be one ply long and won by construction. Counting such a proof like any other let
one cheap registration fill every block, and with the quota filled it also earned
chain work, set the proof-count retarget and minted finality weight -- the whole
chain's accounting, for every other variant, bought with a mate in one.

So a custom token's proof is never weighed: it fills no quota slot, earns no
chain work and carries no finality weight. It still settles -- it is how that
token mints -- and rides along as an *extra*: any winner's, the sealer's own
custom-token wins included, at most as many extras as the block owes weighed
proofs, and none at all while the quota is zero. A standard-chess proof won by
anyone but the sealer is refused outright, so an extra is always a custom
token's. The header's `proofs_settled` commits the weighed count, so the wins a
block earns (`earned_work`, section 12.1), the count the retarget reads and the
weight a seat carries at a checkpoint (section 12.6) are all weighed; a token's
own rules settle its own games and reach nothing else. There is no activation
height and no variant list: standard chess is the one variant the network
declares, and every other variant is a token the ledger holds.

**Who a custom token pays.** A sealer that carries someone else's token proof is
paid for the block space and the settlement out of that variant's own mint, by a
rule that never asks whose proof it is (so the split is a deterministic function
of the block). The variant's scheduled subsidy for the block is minted once
(section 10.3) and divided in this order:

1. the time-forfeit witness slice, in the token itself, when the block carries a
   `time_forfeit` proof of that variant: `witness_time_forfeit_share_bps` of the
   mint across the witnesses that could have witnessed the proof's epoch, on the
   same rule as the native slice (section 10.4 point 5). A token's witnesses are
   paid in the token they certified and never out of ZQWX;
2. the sealer's settlement share, `token_settlement_share_bps` (1,000 bps, 10%)
   of what is left, to `header.miner`;
3. what remains, divided evenly across the proofs of that variant the block
   carries, remainder to the lowest `proof_id`, each share to its winner.

A sealer that won every proof of that variant in the block receives the whole
mint (its settlement share plus every winner share), so a token a miner mines for
itself pays exactly what it always paid. The shares sum to the minted amount to
the unit, which keeps `minted_assets` equal to the coinbase's `variant_rewards`.
The settlement share is the sealer's only incentive to carry a stranger's proof,
and extras are selected against the room the quota leaves in the block
(`max_block_bytes`), so a stranger's largest legal transcript is passed over
rather than oversizing the block. Neither share is a per-token setting: both are network
parameters, like the clock standard chess is played under.

The exception is the *heartbeat*: past the bootstrap window a block may instead
carry **zero** proofs if it carries **exactly one** transaction, and such a block
mints no subsidy (it still collects its transaction's fee). Without it a chain
can deadlock -- settled proofs are spent once, a small roster plays fewer games
than an epoch has blocks, and if no block may be added then the availability and
reveal transactions that rebuild the roster can never be mined, so no proof can
ever exist again. The exemption cannot be farmed because skipping `k` proofs
always costs more than it saves, and a heartbeat earns seal work only, never the
`k * 65536` chess term (section 12.1), so a branch of proofless blocks cannot
outrun a branch of equal length that carries proofs. Exactly one transaction is
a consensus rule, not a builder policy: a block is also the chain's clock, and an
epoch of `epoch_length` blocks can only end if the ledger supplies that many
blocks' worth of work. A miner that folded the whole pool into one proofless
block would spend that work while producing one block, leaving the chain unable
to reach the next boundary until another transaction arrives; the validator
rejects such a block.

The same reasoning bounds the transactions a *proof* block carries. A proof
block is one of the epoch's blocks without spending any ledger work, so the
reference builder keeps one pending transaction in reserve for every block the
epoch has left and adds only the surplus (the epoch's last block flushes what
remains, still bounded by `max_block_bytes`). Packing
a whole pool into one proof block spends an epoch's work without buying the
epoch's blocks; if the pool then runs dry before the epoch's last block, the
chain cannot open the next epoch until another transaction arrives, and the
proofs that only settle from that boundary stay unselectable in the meantime.
During the bootstrap window, where no proof is required, the builder carries the
whole pool, because the deploy scripts seed those blocks offline one scripted
height at a time.

### 12.3 Order of block checks

Header shape and network, height and parent hash, timestamp, epoch and beacon and
roster root, declared difficulty, seal, body size and tx ids and merkle root,
coinbase maturity and transactions, proofs (the expensive part), coinbase value
(`subsidy + fees` exactly), and finally `state_root` recomputed from the state
the block actually produces. A block that disagrees only on `state_root` is
invalid, not "almost valid": that root is what a light client trusts.

### 12.4 Fork choice and reorgs

The heaviest chain wins, ties broken by the numerically lower block hash. A newly
stored block that is heavier than the current tip triggers a reorg: the fork
point is the highest common ancestor, blocks above it leave the main chain and
the candidate branch is adopted, and the orphaned transactions and proofs are
returned to the mempool. The one exception is finality: if the candidate branch's
block at `state.finalized_height` is not the finalised checkpoint, the block is
stored but not adopted (section 12.6). Storage keeps canonical block JSON, the
adopted tip and periodic snapshots, and seeds the chain from the last snapshot on
restart instead of trusting it (section 11).

The fork point is found in the stored tree, so a branch that was abandoned stays
reconnectable after its states have been evicted: `Chain` retains the tip's last
`state_window` states (four by default) plus the genesis state, and reconnects
anything older by replaying from the nearest retained ancestor. A replay is the
same `connect_block` validation that admitted the block, so a reconnected state
that disagrees with the header that commits it fails rather than being served.

The one read that reaches below that window on a healthy node is the finality
walk, which wants the state at an epoch boundary in order to weigh the boundary's
roster. Replaying to reach it re-verifies a drand pairing at every epoch and
replays every proof's PGN, so `Chain` also keeps the last `boundary_states` epoch
boundaries (sixteen by default) resident: those states were computed when the
blocks connected, and keeping them is the difference between a dict lookup and a
replay of the whole branch.

### 12.5 Size budgets

Every cap is a consensus constant in `NetworkParams`, chosen so the largest legal
object fits with room to spare. All three networks share the same numbers because
the signature sizes are the same:

| Cap | Value | Bounds |
| --- | --- | --- |
| `max_tx_bytes` | 131 072 (128 KiB) | one transaction, including its 6748-hex signature |
| `max_pgn_bytes` | 16 384 (16 KiB) | proof PGN text: five times the longest transcript `max_plies` allows |
| `max_block_bytes` | 1 048 576 (1 MiB) | header + coinbase + transactions + proofs |
| `CLOCK_EVIDENCE_PLIES` | 64 | receipts a `clock_evidence` bundle may carry |

`max_pgn_bytes` is bounded by the block, not chosen freely. The quota of largest
proofs a miner may have to settle — `k_max` of them — is selected without a size
check, so a PGN cap they do not all fit is a height nobody can build, not a limit.
`NetworkParams` therefore refuses a parameter set that cannot carry its own
quota:

```text
k_max * (max_pgn_bytes + PROOF_ENVELOPE_BYTES) + BLOCK_ENVELOPE_BYTES
    <= max_block_bytes
```

`PROOF_ENVELOPE_BYTES` is one proof with an empty PGN — four hex-encoded hybrid
signatures (26 992 B) plus the certificate's fields, 31 088 B in total, measured
at 28 822 B on the devnet fixture by `tests/unit/test_tx_budget.py` — and
`BLOCK_ENVELOPE_BYTES` is a sealed header and a bare coinbase, measured at 995 B
and budgeted at 2 048 B. On mainnet the quota of ten largest proofs is 474 720 B
-- 476 768 B with the header and coinbase budgeted, 45.5% of a block: the other
half is room for custom-token extras and fee-paying transactions. The old
262 144-byte cap needed 2 934 368 B, 2.8 blocks, for one
quota — and because nothing outside the moves is hashed, a padded transcript
reached it while its game hash stayed put. Section 3.4 closes the padding route:
the grammar refuses comments, the canonical render refuses everything else. The
invariant closes the arithmetic one.

A legal game never approaches the cap: the longest transcript the ply ceiling
allows is under 3 300 bytes, so a 16 KiB cap is five games of headroom for a
canonical render and a hard wall for anything else.

The largest transaction the protocol can produce is a 400-ply `timeout_claim`.
`tests/unit/test_tx_budget.py` builds exactly that — a real certificate, a real
window of witness-signed receipts, a three-witness hybrid checkpoint and the
claim — and asserts the result:

```text
window: 64 receipts (3 witness signatures each)    ~55 000 B
final flag receipt + 3-signature hybrid checkpoint
unsigned transaction, before the claim signature    53 030 B   (measured)
cap                                              131 072 B
headroom                                          78 042 B
```

The same claim carrying all 396 receipts instead of the window is **142 236
bytes**; the test asserts that too, so the window cannot be removed by accident.
The old cap was already too small for a 400-ply flag bundle with Ed25519-only
signatures — a latent bug that had nothing to do with post-quantum sizes — and
the hybrid checkpoint is what let the evidence shrink enough to fit without a
block-size change.

A `move_evidence` bundle is smaller still: 400 plies of `{ply, seat, san}` are
about 36 KiB, plus one 3.4 KiB checkpoint signature per quorum member.

### 12.6 Finality checkpoints

Finality is an attestation over an **earlier** epoch-boundary header, carried by
a **later** header. A checkpoint block is a block at
`epoch_end_height(e, params)`. A roster miner signs

```text
checkpoint_payload = {network, height, block_hash}
block_hash         = checkpoint_hash(checkpoint_header)
                   = H("sccp/v1/header", header_payload_without_finality)
signature          = hybrid_sign_domain(keypair, "sccp/v1/checkpoint", payload)
```

Excluding `finality` from the preimage is required: the attestation set cannot be
part of the digest it signs. A header without a set omits the key entirely, so
all pre-finality block hashes are unchanged. A block that carries attestations
hashes them normally through `finality` in its own header.

`BlockHeader.finality` is either absent or a `FinalitySet`:

```json
{"height": 19, "block_hash": "…", "attestations": [
  {"network": "mainnet", "height": 19, "block_hash": "…",
   "signer": "sccp1…", "signature": "…"}
]}
```

Validation: `height` is an epoch end and is strictly below the carrying block;
`block_hash` names an ancestor of the carrying block's parent; every attestation
names that same checkpoint and network; signers are distinct and on the
checkpoint's roster; each signature verifies against the public key registered
at that checkpoint. A checkpoint may also not be older than
`attestation_window_epochs` epochs of the carrying block (0.76.0): past that
window the epoch record the roster is read from may have been pruned, so an
attestation that old is refused rather than checked against a record every node
is entitled to have forgotten. The edge is inclusive, so the oldest attestable
checkpoint is exactly `attestation_window_epochs` epochs back, and that record is
the one the retention sweep keeps. Weight is
`max(finality_min_weight, miner_stats.wins - miner_stats.token_wins)` for each
eligible roster seat -- settled wins read from consensus state
(docs/design/NO_BOND.md §4), so buying finality means buying wins, not capital,
and a win in a custom token is not one of them (section 12.2): `token_wins`
counts those separately so the weight, the resets below and the counters stay one
number per miner while no quota, chain work or vote is bought with a mate in one.
`finality_min_weight` is `0` on `MAINNET` and `TESTNET`, so weight *is* settled
wins and a seat that has won nothing contributes to neither side of the fraction;
a roster whose seats have no wins cannot finalise at all. A floor above zero is a
bootstrap allowance for a tiny roster, not the default. A set below

```text
3 * attested_weight >= 2 * total_weight
```

is valid and accumulates across blocks but does not finalise anything. On the
threshold, `State.finalized_height`/`finalized_hash` advance (monotonically) and
are committed by `state_root` under one `finality` leaf.

`Chain` will not adopt a heavier branch whose block at `finalized_height` has a
different `checkpoint_hash`. It still stores the valid side branch, so a peer is
not punished for gossip order, but the tip does not move. A block carrying a
threshold set for a *different* checkpoint at an already-final height is invalid.

**Equivocation.** `slash_equivocation` carries two `FinalityAttestation`
objects in `first` and `second`. They must name one signer and one height with
different `block_hash` values, and both signatures must verify against that
signer's registered key. The applier forfeits the account's unvested coinbase
earnings (`Account.immature`, added to `burned`), resets its finality weight
(`miner_stats.wins = miner_stats.token_wins = 0`), removes any witness record on
the account, clears unbonding, de-registers at the current epoch and bans the
account until
`height + unbond_delay`. There is no bond to burn (docs/design/NO_BOND.md §5).

**Node routes.** `GET /v1/finality` reports the finalised height, the lag and the
newest checkpoint still collecting signatures plus its weight. The checkpoint is
the last one the node's background walk settled on, so the route answers without
replaying anything: it can be a block or two behind the tip, which the lag in the
same response reports, and it is absent until the first walk finishes.
`POST /v1/finality/attestations` verifies and collects one signature; a duplicate
is idempotent and a conflicting signature from the same seat is refused. The
engine miner walks this route, signs a new checkpoint once, and submits it; the
node's block builder includes the collected set in the next header it builds.
`GET /v1/status` reports `finalized_height`, `finalized_hash` and `finality_lag`.


## 13. Genesis documents

Genesis is the only place where supply can exist before a block subsidy. Its
block hash is pinned in `NetworkParams` (`genesis_hash`), and a pinned network
refuses a document that hashes to anything else, so two nodes cannot disagree
about height 0.

```json
{"version": 2,
 "network": "mainnet",
 "timestamp": 1735689600,
 "miner": "sccp1...",
 "tokens": [
   {"name": "token-0960", "owner": "sccp1...", "registered_at_height": 0,
    "initial_supply": 0,
    "variant": {"ticket": "0960", "ruleset": "chess960", "rules": "chess960",
                "symbol": "C960", "display_name": "Chess960",
                "asset": "<64-hex id derived from ticket 0960>", "...": "..."}}
 ],
 "allocations": [
   {"address": "sccp1...", "public_key": "hex", "amount": 420000000000},
   {"address": "sccp1...", "public_key": "hex", "amount": 420000000000},
   {"address": "sccp1...", "public_key": "hex", "amount": 420000000000}
 ],
 "pools": [],
 "htlcs": [],
 "hash": "64 hex chars"}
```

The `hash` shown above is illustrative; a document may omit it, and a pinned
network always checks the computed hash against `NetworkParams.genesis_hash`.

`version` must be `2` and `network` must name the parameter set. `miner` is
optional and defaults to the first allocation. Each `allocations` entry needs a
positive integer `amount` in base units, a valid address for this network, and a
`public_key` that **derives** that address — Ed25519 is not key-recoverable, so
an allocation without a matching key would be unspendable. The entry is native
ZQWX when `asset` is omitted and otherwise names a custom-token asset id. One
address may appear once per asset; a duplicate `(address, asset)` pair is
rejected.

`tokens` registers custom tokens at height 0. Each entry is the same
`TokenRecord` a `register_token` transaction creates: a unique `ticket`, the
internal name `token-<ticket>`, a registered ruleset, display metadata and
immutable economics. `initial_supply` must be zero; any starting balance belongs
in `allocations`. The C960 entry uses the short ticket `0960`; it is an ordinary
custom token, not part of `NetworkParams`.

`pools` and `htlcs` are optional and are applied after the allocations, in that
order. A genesis pool debits its creator's allocation exactly like `create_pool`
and records the creator's `isqrt(amount_a * amount_b)` LP shares. A genesis HTLC
uses `htlc_id = H("sccp/v1/htlc", {from: sender, nonce})`; `locked` holds the
amount in escrow, `claimed` debits the sender and credits the beneficiary, and
`refunded` has no net ledger effect. A claimed record must carry the preimage
that opens its hashlock. Genesis pools and HTLCs are limited to height 0 and are
part of `state_root`.

Mainnet allocates **nothing at genesis**: there is no premine (docs/design/NO_BOND.md
§9). `scripts/make_genesis.py` mints no native or custom-token coins at height 0,
so every ZQWX and every C960 in existence is a mined subsidy. Testnet and devnet
carry a public faucet grant and, on testnet, demo DEX/HTLC fixtures as test-only
examples. The former three-tranche bootstrap capital plan in
[`BOOTSTRAP.md`](BOOTSTRAP.md) is superseded.

Testnet also seeds a ZQWX/C960 pool with 5 coins per side and one completed
1-ZQWX HTLC, using published demo keys, so `GET /v1/pools` and `GET /v1/htlcs`
are useful on a fresh deployment. The Ethereum leg remains an operator
deployment.

Genesis state is the allocation accounts, any seeded pools and HTLCs, the
initial difficulty, height 0, the genesis timestamp as the first median-time-past
sample, an open epoch 0 record and an empty body. `genesis/devnet.json` is the
devnet chain used by the test suite; `genesis/testnet.json` and
`genesis/mainnet.json` are the pinned networks. Test-network faucet keys come
from published seeds, which is why those networks are safe to hand out and
mainnet must never gain one.

## 14. Node API and gossip

### 14.1 HTTP API

Every response is a frozen pydantic model with `extra="forbid"` and carries the
network id where the plan asks for it, so a wallet can refuse a node on the
wrong network. Errors map as: `NotFoundError` → 404, any other `SccpError` → 400,
an orphan block on `POST /v1/blocks` → 202.

| Method | Path | Response |
| --- | --- | --- |
| GET | `/v1/status` | `NodeStatus`: network, protocol version, height, tip, genesis, peers, syncing, mempool sizes, native and variant-token minted totals, native issuance excluding transaction fees (`minted_subsidy`), the native burned total, the epoch's active clock-witness count (`witnesses`, which the relay gates pairing on), the finalised height/hash and `finality_lag` |
| GET | `/v1/params` | the network parameters, including each variant and the asset it mints |
| GET | `/v1/blocks` | `BlockList`: newest first (`?limit=`, default 25, max 200; `?before_height=` for the next page), with proof counts per variant |
| GET | `/v1/blocks/bodies` | `BlockBodyList`: whole blocks newest first with the same paging, for pull-sync (`node/p2p.py: fetch_blocks`); a syncing peer pages this instead of one request per block |
| GET | `/v1/blocks/{reference}` | `BlockView`: network, hash, parent, height, work, main-chain flag, block |
| POST | `/v1/blocks` | `BlockView`, or 202 when the parent is unknown |
| GET | `/v1/headers` | `HeaderPage`: a contiguous run of headers lowest height first (`?from_height=`, default 0; `?limit=`, default 500, max 1000) with `tip_height`, for a light client that verifies the chain itself (section 14.7). A `from_height` past the tip is an empty page, not a 404 |
| GET | `/v1/state/proof/{key}` | `StateProofView`: one ledger leaf at the tip's `state_root` with the sibling path that commits it, or the path that proves it absent -- an absent key is a proof, not a 404 |
| GET | `/v1/body/proof/{txid}` | `BodyProofView`: where a transaction id or proof id sits in its block body, with the path up to the header's `merkle_root` (404 when no block or mempool entry carries it). The node scans ids as it goes and hashes one body per request -- the block that matched -- so a miss costs a scan, not a merkle root per block |
| GET | `/v1/accounts/{address}` | `AccountView`: network, native and per-asset balances, immature queues, bonded, nonce, registration variant, engine, key, ban height |
| GET | `/v1/faucet` | the faucet's public policy: network, the published faucet address, the grant amount and maximum, the per-address cooldown and the per-client grant window (404 when the network has no faucet) |
| POST | `/v1/faucet` | `FaucetRequest {address, amount?}` → `FaucetView {network, address, amount, txid}`: the node spends from the published faucet key and admits the transfer; 429 when the address or client is over a limit |
| GET | `/v1/pools` | `PoolList`: every DEX pool with reserves, total shares, fee, and each LP address's shares |
| GET | `/v1/pools/{pool_id}` | `PoolView`: one DEX pool (404 when the chain has not created it) |
| GET | `/v1/tokens` | `TokenList`: every registered variant token with its ticket, user-chosen name and ticker, network-assigned `token_id`, approval flag, immutable parameters and minted supply |
| GET | `/v1/tokens/{reference}` | `TokenView`: one token by ticket, token id, internal variant name, display name or ticker (404 when unknown or ambiguous because a name or ticker is shared). An unapproved token is still returned with `approved: false`. |
| GET | `/v1/tokens/{reference}/overview` | `TokenOverview`: the token record, its top ten holders by current and immature balance, the newest token-touching transactions (`?transaction_limit=`, default 50, max 200) with the adopted-chain total, and the miners whose blocks carried the most proofs for its variant. An unapproved token is still returned with `approved: false`. |
| GET | `/v1/bridge` | `BridgeView`: the Ethereum chain id/name, HTLC contract, confirmation depth and SCCP margin for this network |
| GET | `/v1/htlcs` | `HtlcList`: SCCP hash locks filtered by `?address=` or `?hashlock=`; a claimed or refunded record is listed only until it is reclaimed |
| GET | `/v1/htlcs/{htlc_id}` | `HtlcView`: one lock, its status and the preimage once claimed (404 when unknown or reclaimed after `HTLC_CLOSE_RETENTION_BLOCKS`) |
| GET | `/v1/orders` | `OrderList`: open signed sell-ZQWX orders (`?maker_sccp=` filter) |
| GET | `/v1/orders/{order_id}` | `OrderDetail`: one order and its take, if any |
| POST | `/v1/orders` | `OrderAccepted`: publish a signed order in the off-consensus book |
| POST | `/v1/orders/{order_id}/takes` | `TakeAccepted`: attach a signed take after the ETH leg is locked |
| POST | `/v1/orders/{order_id}/cancels` | `OrderCancelled`: withdraw an untaken order with the maker's signature (`removed` says whether this node still held it) |
| GET | `/v1/epochs/{epoch}` | `EpochView`: beacon, roster, availability, quotas, matchable flag |
| GET | `/v1/epochs/{epoch}/beacon` | `Beacon` (404 when the chain has none) |
| GET | `/v1/drand/{round}` | `DrandRound`: a quicknet round this node verified, proxied for miners with no egress (404 without a feed) |
| GET | `/v1/difficulty` | `DifficultyView`: network, current `wins_required`/`seal_bits` and retarget history |
| GET | `/v1/finality` | `FinalityView`: finalised height/hash, lag since the tip, and the newest checkpoint still collecting attestations with its total/attested weight and threshold flag |
| POST | `/v1/finality/attestations` | `FinalityAttestationAccepted`: verify and collect one roster seat's checkpoint signature; a duplicate is idempotent and a conflicting signature from one seat is refused |
| GET | `/v1/ratings` | `RatingsView`: derived Glicko-2 rating per miner, strongest first (`?limit=`, default 100), each row naming the miner's registered variant, plus the fixed-bucket distribution |
| GET | `/v1/ratings/{address}` | `MinerRatingDetail`: rating, deviation, volatility, record, rank, registered variant and one history point per epoch (the 1500 prior when the seat has no settled game) |
| GET | `/v1/games` | `GameList`: pooled proofs first, then newest settle (`?limit=`, default 25, max 200; `?before_height=` and `?before_game_hash=` for the next page); `total` counts every game the node knows (settled plus pooled) and `pending` the pooled subset, both independent of the page; every row names its variant |
| GET | `/v1/games/{game_hash}` | `GameView`: proof/match ids, winner, variant, height, mempool flag |
| GET | `/v1/games/{game_hash}/pgn` | `GamePgn`: the move text the proof for that game carries (404 when this node holds no block body for it) |
| GET | `/v1/matches/{match_id}` | `MatchInfo`: epoch, round, seats, variant, certificate, transcript |
| GET | `/v1/matches/{match_id}/transcript` | `Transcript` |
| GET | `/v1/mempool` | `MempoolView`: pending txids and proof ids |
| GET | `/v1/policy` | `NodePolicy`: this node's mempool bounds, fee floor, write limits and proof-read limits (policy, not consensus -- see below) |
| GET | `/v1/transactions/{txid}` | `TransactionRecord`: type, height, block hash, mempool flag, decoded body |
| POST | `/v1/tx` | `TxAccepted`: the recomputed txid |
| POST | `/v1/proofs` | `ProofAccepted`: the proof id |
| POST | `/v1/gossip` | `GossipResult`: object id, duplicate flag, fanout |
| GET | `/v1/peers` | `PeerView[]`: network, url, address, height, failures, ban and last-seen times, trusted flag |

`POST /v1/tx` and `POST /v1/proofs` run the same checks a block would, so an
invalid object never reaches the mempool; a duplicate `(sender, nonce)` or proof
id is rejected instead of replacing the pending one. `POST /v1/blocks` is
idempotent for a block the node already has and returns 202 for an unknown
parent so a peer can retry once it receives the ancestor.

The order book is the one part of this surface that is **not consensus**: an
`Order`, a `Take` and a `Cancel` are hybrid-signed objects a node keeps in memory
and relays, and the chain never sees them. A take is signed over
`H("sccp/v1/take", {network, order_id, taker_sccp, taker_eth, hashlock,
eth_timelock, sccp_timelock_height, eth_tx_hash, nonce})`, and the node refuses
one whose `eth_timelock` is not in the future or is more than
`MAX_ETH_TIMELOCK` (seven days) away, one whose `sccp_timelock_height` is not
after the tip, and one that leaves fewer than the bridge's `sccp_margin` SCCP
blocks between that height and the ETH unlock. The bounds are what keep a take
from locking the maker's ZQWX past the point where the taker's ETH is at risk;
the same week is enforced by `EthHtlc.lock` and by both clients before a lock is
submitted.

A take is also a record with a lifetime, because the book is what keeps a maker's
order open. It lapses with the ETH leg it names: once `eth_timelock` is past, the
taker can refund that ETH and the SCCP side can no longer be claimed either (the
SCCP leg expires `sccp_margin` blocks earlier), so the swap is over rather than
merely stuck and the record is dropped. It is retired earlier when a block claims
or refunds the lock it belongs to, which is what lets a maker re-post or withdraw
the moment the swap settles instead of waiting out the week. A taker may hold at
most `MAX_TAKES_PER_TAKER` (three) live takes at once.

None of that is consensus, and neither is the strongest check available: a node
with `SCCP_ETH_RPC_URL` and `SCCP_ETH_HTLC_CONTRACT` set reads the ETH leg back
before admitting a take and refuses a receipt that is too shallow, not from the
taker's address, or not the maker's funded terms -- `eth_tx_hash` is otherwise
only the taker's word, and a maker who locks ZQWX against a hash lock nobody
funded has given the ZQWX away. A node without an endpoint admits the take it
cannot disprove, because consensus must not depend on a third-party RPC; the
maker's wallet repeats the same check before it locks. The refusal is
fail-closed, so an unreachable endpoint costs a taker a retry rather than costing
a maker the swap.

**What a node will hold is policy, not consensus.** The ledger decides whether a
transaction or proof is valid; a node decides how much unconfirmed work it keeps
and how fast it accepts writes. Five limits are therefore local, published on
`GET /v1/policy` and never in `/v1/params`:

- A body-size cap per write route (`413` above it): 32 KiB for `/v1/tx`,
  `/v1/orders` and a take or a cancel, 4 KiB for `/v1/faucet`, 384 KiB for
  `/v1/proofs`, and 2 MiB for `/v1/blocks` and `/v1/gossip` -- each at least
  twice the largest object the protocol lets that route carry.
- A token bucket per client in front of `/v1/tx`, `/v1/proofs`, `/v1/blocks`,
  `/v1/gossip`, `/v1/faucet`, `/v1/orders`, `/v1/orders/{order_id}/takes` and
  `/v1/orders/{order_id}/cancels` (`429` with `Retry-After` above it; default 20
  writes/second with a burst of 100).
- A second token bucket per client in front of the two proof reads
  (`/v1/state/proof/{key}` and `/v1/body/proof/{txid}`), because a proof walks the
  trie or hashes a body even though it is a `GET` (`429` with `Retry-After` above
  it; default 50 reads/second with a burst of 200). It is a separate bucket from
  the write one, so a wallet syncing and proving cannot spend its own write
  budget on reads; `/v1/headers` is deliberately *not* behind it, because a client
  syncing a long chain must be able to page without spending a budget.
- Mempool bounds: bytes of pending transactions, bytes of pending proofs, and a
  per-sender count. A pool under pressure drops another sender's cheapest queue
  -- the queue whose lowest fee is lowest, newest arrival first on a tie, txid
  after that -- to make room; it never splits a sender's nonce chain. The ranking
  is what a builder reads first, not a fee market: every ordinary transaction
  pays `min_fee`, so per-byte ranking would evict exactly the largest
  transactions first. Eviction is decided before the newcomer is admitted and
  committed only if it passes, so a refused transaction cannot empty the queue it
  displaced. A transaction below this node's own fee-per-byte floor is refused
  even when it clears the consensus minimum.
- Proof replays run two at a time, and so do gossip applications (a gossiped
  proof is a replay too); the two limits are separate, so a flood of envelopes
  cannot starve `/v1/proofs` and vice versa. Everything else keeps answering
  meanwhile.

The client a limit is keyed on is the socket's peer address. A node behind a
reverse proxy has to opt in (`SCCP_TRUST_PROXY=1` or `sccp node run
--trust-proxy`) before `X-Forwarded-For` is believed, and then only its
rightmost entry -- the one the proxy appended -- is used, because the leftmost
entries are whatever the caller wrote.

The generated OpenAPI schema is part of the contract: prose and the package
version are stripped and the rest is snapshotted in
`tests/fixtures/openapi.json`, so a route, field or status-code change fails CI
until `scripts/make_openapi_fixture.py` is run deliberately.

A running node serves that schema at `/openapi.json`, with Swagger UI at `/docs`
and ReDoc at `/redoc`. The pages' group names (node, chain, ledger, chess, DeFi)
and prose are documentation only, so they stay out of the snapshot while the
routes, parameters and models stay in it. The two HTML pages load their assets
from a CDN; a client that cannot reach one should read `/openapi.json` instead.

### 14.2 Gossip envelopes

```json
{"network": "testnet",
 "kind": "transaction" | "proof" | "block" | "peer" | "cancel",
 "payload": {"transaction": {...}},
 "sender": "sccpt1...",
 "signature": "128 hex chars"}
```

The signature covers the canonical JSON of
`{"network", "kind", "payload", "sender"}` in the `sccp/v1/gossip` domain, so an
envelope cannot be replayed on another network or relabelled as another kind.
`verify_envelope` checks the network id and the signature whenever the sender's
public key is known — passed by the caller or registered in the ledger. An
unknown sender may still relay blocks, proofs, transactions and order cancels
because those carry their own signatures and are revalidated by the ledger; its
identity only feeds the abuse score. A `peer` envelope is the exception: its
payload is a URL and nothing else, so it is applied only when the node can
verify the sender — either a key the transport supplied or one the ledger
registered. An unverifiable `peer` envelope is a `400` and adds nothing to the
peer table.

A `cancel` payload is the maker's hybrid-signed withdrawal, `Cancel
{network, order_id, maker_sccp, public_key, signature}` over
`H("sccp/v1/order-cancel", {network, order_id, maker_sccp})`. It is applied only
when that key is the order's maker and the order has no take; a relayed copy with
a forged signature is dropped without touching the book, so relaying a cancel is
a favour to the maker and never a lever against it.

Object ids are recomputed from content, never taken from the sender: the block
hash; the peer URL; for a transaction, its txid hashed together with its
signature; for a cancel, its id hashed together with its signature; for a proof,
the digest of the whole signed proof. The dedupe cache is bounded *per kind* —
4096 ids each for `transaction`, `proof`, `block`, `peer` and `cancel` — and
evicts the least recently seen id, so a flood of one cheap kind cannot make a
block or proof look new again.

Binding the signature into an id is what keeps that cache from becoming a
lever. A dedupe id is a claim on the object: whichever copy reaches a node first
is remembered, and every later envelope carrying that id is answered
`duplicate: true` without being applied. `txid`, `cancel_id` and `proof_id` all
leave out the signature that makes their object valid — `proof_id` is
`H("sccp/v1/proof", {game_hash, match_id, winner})`, three public values — so an
id derived from them alone could be burnt by a relayer holding the genuine
object's id and a garbage body: the node rejects the forgery *after* recording
the id, and the maker's or winner's real transaction, cancel or proof is then
discarded as a duplicate. Hashing the signature in means only the signer's key
can mint that id: a copy whose signature or body differs is a different id, and
the forgery is refused without touching the cache entry of the genuine object.

For the same reason the id is recorded only once the object has been *applied*:
a refused envelope leaves the cache exactly as it found it (`GossipCache.forget`),
so a forged `peer` envelope — the one kind whose id is not bound to a signature,
because the URL is the object — cannot pre-empt the sender's own advertisement.
That is also why `POST /v1/gossip` spends the write guard's token and runs behind
its own small concurrency limit, like `/v1/proofs`: applying a gossiped object
costs what submitting it directly costs, and the route is open to anyone.
A duplicate is acknowledged with `duplicate: true` and is not applied again.
Fanout picks up to four eligible peers at random and never includes the peer the
envelope arrived from; only peers the operator named (`sccp node run --peer`) are
eligible, so a gossiped URL is never a target this node pushes traffic at.

**And the node dials that plan.** Having applied an object, the node `POST`s the
envelope to each peer in the fanout — the envelope it *received*, not a re-signed
copy, so the origin's signature travels with it and the receiving node attributes
the object to the identity that signed it. A relay can therefore neither forge an
object nor launder someone else's: it is a courier, and the signature says whose
article it carries.

Relaying is bounded on every axis that matters, because `POST /v1/gossip` is
open to anyone:

- only an object this node **newly applied** is forwarded. A duplicate is
  answered `duplicate: true` and not re-sent, so two nodes that both hold an
  object cannot echo it back and forth — each node relays a given id at most
  once;
- at most `MAX_BROADCAST_CONCURRENCY` (4) deliveries are in flight at once, so a
  popular node fans out without opening a burst of sockets per envelope;
- each delivery is one `POST /v1/gossip` and is scored like any other peer
  exchange: a refusal is a failure for that peer (three ban it for 300 seconds)
  and never becomes an error for the client that submitted the object, because
  the object is already applied here and a third party being down is not that
  client's fault.

`sccp node run --relay` is the default; `--no-relay` makes the node a leaf that
serves what it holds and learns only by pulling. A node given no operator-named
peer has an empty plan and pushes at nobody.

The relay carries **envelopes, not local writes**. An object that reaches this
node through one of its own write routes — `POST /v1/tx`, `/v1/proofs`, the order
routes — is applied here and is not wrapped into a new envelope, because that
envelope would need a node identity to sign it and a node has none. Such an
object reaches peers by their pull-sync, or when some client gossips it itself.

### 14.3 Peer scoring and pull-sync

A peer starts with zero failures. Each failed sync or malformed block response
adds one; three consecutive failures ban the peer for 300 seconds, and any
successful response clears the score. Unknown-parent blocks are *not* failures:
gossip order is not a promise.

The table is a cache with rules, not a list that only grows:

- A peer the operator named (`--peer`) is **trusted**. It may live at a private
  address, it is never aged out, and it is the only kind of peer gossip is
  relayed to. Everything else is learned from gossip and is untrusted.
- An untrusted peer nobody has heard from for an hour is forgotten, and its
  socket slot is free for the next one. A gossiped URL has to be `http`/`https`
  with a host and no credentials, query or fragment, and a literal loopback,
  private, link-local (the cloud metadata endpoint), unspecified (`0.0.0.0`,
  `::`), IPv4-mapped IPv6 or zoned address is refused outright — the node will
  not be talked into fetching an internal endpoint.
- Untrusted peers are **shape-bounded as well as size-bounded**: at most two
  slots per host name or literal address and four per IPv4 /24 or IPv6 /64
  (`p2p.py: peer_bucket`). A single operator that can answer a hundred gossiped
  names from one host therefore cannot hold the whole table, which is the
  eclipse the table exists to make expensive. Operator-named peers are exempt:
  they are the operator's own choice.
- Scoring a peer never needs a free slot. A failure for a URL the table has not
  seen evicts the least recently seen untrusted peer and records it; only a table
  whose every slot is held by a trusted peer gives up (and then returns no
  record, rather than raising). A ban therefore keeps working when the table is
  full, which is exactly when it matters.

Pull-sync asks the peer for `/v1/status`, refuses a peer on another network,
another **rule set** (`rules_hash`) or another **protocol version**, then requests
heights `local_height + 1 .. min(remote_height, local_height +
max_sync_blocks)` in strict order. Both refusals happen before a single block is
asked for: a pull from a peer that validates differently cannot converge, and the
first block at an activation height would be where the node found out. It fetches
them from
`GET /v1/blocks/bodies` in pages of up to 200 (`SYNC_PAGE`), newest first, and
reorders them locally, so catching up 5,000 blocks costs about 25 requests
instead of 5,000; a peer that only serves one block at a time is walked height
by height through the same budget. One sync may spend at most
`max_sync_requests` (16) requests, and the requested range is clipped to what
that budget can cover, so a partial answer is always a contiguous run from
`local_height + 1`. Every block is validated and ingested through the same path
as a gossiped block, so a reorg is adopted only when the peer's branch is
heavier. A malformed document, a wrong height or a ledger error aborts the sync,
penalises the peer and leaves the local chain untouched beyond the blocks
already accepted. A block that cannot be connected (its parent is still
missing) is counted as `orphaned` and retried by a later sync.

`sccp node run --peer URL` runs this once per URL before serving, through
`sccp.node.service.sync_peers`, after adding the URL as a trusted peer. A peer
that cannot be reached at all is recorded as one failure and skipped: startup
must not depend on a peer being up, and the peer table bans an address that keeps
failing. `--peer-file` reads the same URLs from a file (one per line, `#` starts
a comment), which is how a node names several operators' peers without a long
command line. A node started with fewer than two peers prints a warning: one
peer is a single point of failure and can eclipse the node.

### 14.4 Opt-in seed discovery

An operator can pass `--discover` to let the node find peers from a seed list
(`--seed URL`, `--seed-file PATH`, or the bundled `data/seeds.json`) instead of
naming every peer by hand. Discovery is **off by default**, and it is the only
place the node dials a name it did not receive from its operator:

- a seed URL is shape-checked by `validate_peer_url` first, so a literal private
  address never reaches a resolver;
- every address the name resolves to is checked, and **one** non-global answer
  refuses the whole name — a "mostly public" answer is how a rebinding attack
  gets in;
- the connection is **pinned** to a vetted address: the request URL is rewritten
  to that IP, the original host travels in `Host` and in TLS SNI
  (`sni_hostname`), redirects are off and `trust_env` is off, so proxy
  environment variables and a second DNS answer cannot move an established
  request. The name is resolved again for every sync round, not once at startup;
- discovered peers enter the table as **untrusted**: they are dialled for
  pull-sync, never used as a gossip fanout target, and the per-host/per-subnet
  limits above apply to them.

The seed list is a bootstrap, not a directory: it is capped at 32 entries, read
as at most 64 KiB of JSON, and a list whose `network` names another network is
refused. A seed document is
`{"format": 1, "network": "testnet", "publisher": "who wrote it", "updated":
<unix seconds>, "peers": [...]}`, where `publisher` and `updated` are optional
and advisory: they let an operator see whose list named a peer, and nothing is
decided from them (every URL is vetted the same way whoever published it).

`--seed-file` is repeatable, and the files are unioned: an operator who trusts
three publishers more than one names all three, and one list cannot become the
whole answer. `data/seeds.json` is the release's own bootstrap list, published by
this project and *curated by one party* -- on its own it is a single point of
failure, which is why the operator's own list or an independent publisher's is
worth adding. Discovery does not change any consensus rule, and a node that never
passes `--discover` behaves exactly as before: it dials only the URLs it was
given. `docs/operations/PEER_DISCOVERY.md` is the runbook.

### 14.5 Transport security

The API has no transport authentication. Gossip envelopes are signed, and every
gossiped object is revalidated by the ledger, so a man in the middle can read,
drop or delay traffic but cannot forge a block, proof or transaction. What it
*can* do is answer in a node's place during sync, which is why TLS matters for a
peer the operator does not control, and why a bind on a non-loopback interface
without TLS is refused:

- `sccp node run` binds `127.0.0.1` by default;
- a non-loopback `--host` needs `--tls-cert`/`--tls-key` (uvicorn serves HTTPS
  directly) or the explicit `--i-terminate-tls-elsewhere`, which records that a
  reverse proxy in front of this process terminates TLS;
- a peer URL may be `https://`; `HttpPeerClient` verifies certificates with
  httpx's default trust store, so sync to a TLS peer works without extra flags.

Deployments behind a proxy terminate TLS at the edge and set `--trust-proxy` so
the write guard and the faucet see the real client address
(`deploy/explorer/nginx.conf`, `docs/operations/TLS_AND_DNS.md`).

### 14.6 Derived miner ratings (Elo)

`GET /v1/ratings` and `GET /v1/ratings/{address}` expose a Glicko-2 rating for
every address that has settled a game. The rating is **derived, not committed**:

- It is replayed from the proofs on the adopted branch (`block.proofs`) in block
  order, and each proof is one game for both named seats. Only proofs the chain
  already accepted (section 9) contribute.
- Nothing in a block, a transaction or the API accepts a rating from a miner.
  There is no `rating` field, no `rating` transaction and no `POST` route: the
  only way to move a rating is to settle a verified game.
- It is not in `state_root`. A node that has not synced a proof simply has a
  shorter history to replay; two nodes at the same tip replay the same blocks in
  the same order, and the node caches that replay by tip hash.
- Each leaderboard row and detail view also names the miner's current registered
  variant (`standard` or `chess960`, from the account), so a reader can tell
  which discipline the rating belongs to. The Glicko-2 replay itself remains
  global across variants.

The parameters are the paper's: the prior is 1500 with deviation 350 and
volatility 0.06, `tau = 0.5`, and one rating period is one block epoch. Every
game in a period is evaluated against the opponents' pre-period ratings, so the
update is simultaneous; two games against the same opponent in a period are
averaged into one score, which is the paper's prescription. A miner that sits
out a period keeps its rating and its deviation grows by `sigma^2` per period,
which is why an idle miner's rating becomes visibly wider on its page. A rating
is marked `provisional` until it has 10 settled games.

The arithmetic for one period is delegated to the pinned `glicko2` package (an
MIT-licensed reference implementation of the paper). `sccp/ratings.py` owns
everything the paper does not: the replay in block order, the epoch boundary,
the prior, the duplicate-opponent averaging, validation and the presentation. A
library upgrade can therefore move a number on the explorer; it cannot move a
block, and it is a deliberate dependency bump rather than an incidental one.

The package is the reference, with one known quirk: its volatility objective
squares the pre-period rating (`mu^2`) where the paper squares the pre-period
deviation (`phi^2`). It reproduces the paper's worked example, but results for
ratings far from 1500 can differ slightly from a literal transcription. A node
follows this package, and since the value is derived, that difference is a
display detail rather than a consensus one; `sccp/ratings.py` records it.

The distribution is a fixed histogram: `<1000`, 100-wide bands from 1000 to
1999, then `>=2000`. It always covers every rated miner, even when `?limit=`
truncates the leaderboard; fixed bounds keep two polls and two networks
comparable.

Three limits are worth stating plainly:

- A rating measures results, not intent. Two colluding seats can trade wins and
  inflate each other; pairing's identity heuristics make that harder, but no
  number derived from legal games can prove a game was contested.
- The arithmetic is floating point. That is acceptable only because the value is
  never committed: a node on another platform may differ in the last decimal.
- Like `GET /v1/games`, the replay reads proof bodies. This implementation keeps
  every block, including after a snapshot; a future pruning mode would shorten
  the history rather than change a settled game.

### 14.7 Light clients

`sccp.light` is a client that keeps headers and proofs and no ledger. It is
given one trusted value -- the genesis hash of its network, from the static
parameters, not from the node it talks to -- and it verifies every header after
that against the header before it:

- the height is the parent's plus one and `prev_hash` names the parent it
  verified, so a node cannot splice in a header from somewhere else;
- the hash it computed from the fields is what it links the next header to, so a
  flipped bit in any field (root, timestamp, seal, miner) is caught before the
  next header arrives;
- `epoch_of(height)` matches, the timestamp is after the median of the last
  `MTP_WINDOW` timestamps, and `wins_required`/`seal_bits` are the ones
  `next_difficulty` derives from the heights it already holds -- a retarget is
  replayed, not taken on faith. The client keeps
  `max(MTP_WINDOW, retarget_interval)` timestamps for exactly this reason, which
  is the same window a node's ledger keeps, so both sides compute one schedule
  (section 12.1), and the proof-count window the retarget reads is replayed from
  each header's `proofs_settled` -- the weighed count, so a header with a body
  full of a token's extras feeds the schedule exactly what a node's ledger feeds
  it (section 12.2);
- `seal_valid` holds for the claimed miner, which is the whole of the work
  question a header can answer.

The client reads no clock. A header timestamp is judged only against the median
time past of the headers before it, so a client whose host clock is wrong by
minutes -- or is deliberately set backwards -- verifies the same chain it would
otherwise. A full node adds one clock-based rule of its own: a block whose
timestamp is more than `MAX_FUTURE_SECONDS` ahead of the node's clock is refused
(`chain/block.py`). That check is a node's, not the protocol's: an attacker who
answers a light client's requests also chooses what a wall clock would say, so a
client gains nothing from copying it and cannot be wedged by a skewed clock for
skipping it.

What a header cannot answer is how much work it took to *earn* the seal: that is
a property of the body (`wins_required` distinct winning proofs), so
`chain_work` is recorded as the node declared it and never weighed for fork
choice. A light client therefore cannot reorg, rank two branches or decide
between them; it follows the first chain that verifies and defers to full nodes
for the adopted branch. Two more consequences are worth stating: an adversary
who serves a valid but *abandoned* branch is indistinguishable from an honest
one until it diverges from the chain the client already has (which it reports as
a link failure rather than silently following), and a client that has synced to
a height cannot be tricked into accepting a proof at another height, because it
states the height and the block hash its own header gives and compares both.

**The operational rule that follows from the above: point a light client at a node
you trust.** The client's defence stops at the genesis pin and the link between
headers, so the node that serves them decides which *valid* chain exists. On
mainnet that means the worst a hostile server can do is serve an abandoned branch
or lie about its difficulty, both of which the client survives as a liveness
problem -- it re-syncs from an honest node. On a network whose `seal_bits` is `0`
(testnet and devnet: `config.py`), it is stronger than that: with no seal to check,
a hostile server can fabricate a whole chain from genesis with whatever bodies it
likes, and a headers-only client has no way to tell it from the real one. A wallet
pointed at an untrusted testnet node therefore has testnet-grade security, which
is to say the security of that node's operator. This is inherent to a header
client rather than a defect, but it is the one place where the model is weaker
than "verify, don't trust" sounds.

`StateProofView` and `BodyProofView` carry `height`, `block_hash` and the root
they were built against, plus the leaf and its siblings. The client:

1. refuses a document whose `block_hash` is not the hash of its own verified
   header at that height (a node at another tip can answer, and the client says
   so instead of verifying a proof against a root it has not seen);
2. re-canonicalises the value with `canonical_json` and hashes the path itself,
   with `verify_state_path` or `verify_body_path`, against *its* root -- the
   node's claimed root is only ever a cross-check;
3. reads the value only after both hold, so a flipped balance is a refused
   proof rather than a wrong number.

`body_merkle_path` promotes a lone node at a level unchanged instead of hashing
it with itself; the light verifier enforces exactly that rule and the expected
number of levels, so a node cannot substitute the other convention to make a
proof fit.

What this buys: a wallet can ask "what does this address hold, and prove it" and
"is this payment in the chain, and prove it" against any node, including one it
does not trust, at the cost of a few hundred bytes of headers per epoch. What it
does not buy: it cannot see a transaction before it is mined (no mempool), it
cannot validate a block body's games (that needs a ledger), and it must re-sync
from the point of divergence when the network reorgs.

## 15. Devnet parameters and policy

`devnet` is the in-process network used by tests, CI and `sccp devnet up`. It
inherits testnet and changes only what determinism needs:

| Parameter | Devnet value | Reason |
| --- | --- | --- |
| `epoch_length` | 1 | one epoch per block, so a ten-block run exercises several epochs |
| `target_block_seconds` | 1 | no retargeting pressure |
| `retarget_enabled` | false | fixed difficulty |
| `wins_required` | 1 | one proof per block |
| `onboarding_rebate_bps`, `fee_burn_bps` | 0 | devnet leaves the onboarding reserve and fee burn off so fixtures stay stable |
| `genesis_timestamp` | 1700000000 | fixed median-time-past start |
| `genesis_hash` | pinned in `NetworkParams` | one chain for every run |
| `drand_chain` | off (`None`) | a public beacon would make every devnet history depend on it |

Consensus-defined bootstrap lets the first three blocks be empty, which is
exactly the window funding, registration and availability commitments need; the
first matchable epoch is therefore 3. Availability for epoch `e` must be
committed by epoch `e - 2` and revealed in epoch `e - 1`, so a devnet keeps the
epochs rolling by submitting both one block ahead.

A devnet run is deterministic: participant keys come from fixed seeds, engines
are seeded `MockEngine`s with fixed fingerprints, availability nonces are fixed
strings, and the relay's clock and its monotonic millisecond clock are both
pinned to fixed values, so no clock ever runs out and every accepted move costs
zero time. Two runs with the same arguments produce the same tip hash and the
same proof ids. Because two seeded engines can shuffle past the ply ceiling, the
devnet resigns the side to move once a game reaches 60 plies; resignation is a
consensus-valid termination, both seats co-sign it, and the winner's proof is
verified like any other. The same policy is available to a live miner with
`sccp miner run --resign-after-plies 60` (off by default). The deployed testnet
stack passes no such limit: its four seats play to completion, so an epoch's
results are the engines' own rather than a fixed ply count's.

Every network's genesis header also commits `rules_hash =
H("sccp/v1/rules", params)`, a digest over every consensus-relevant
`NetworkParams` field (`src/sccp/config.py:rules_hash`). Deployment and node
policy fields are excluded: `network_id`, `address_hrp`, `genesis_timestamp`,
`genesis_hash`, `snapshot_interval`, `mempool_ttl_blocks` and `reorg_depth`. The
consequence is the property the change-control section relies on: a node whose
parameters differ is on a different chain from height 0, so the disagreement is
reported by `Chain` (and by `sync_from`, which compares the digest a peer
publishes in `/v1/status`) rather than surfacing as a `state_root` mismatch at
an activation height. Changing anything in that digest on a running chain
therefore means a new genesis, which is why activation heights are chosen and
pinned before launch and not edited afterwards.

## 16. Change control

- Adding a header tag, changing a hash payload key, changing result or
  termination semantics, or changing selection all require a protocol version
  bump (`sccp/v2`) and a golden-vector update.
- **0.46.0 changed one transaction payload and one block rule without a `sccp/v2`
  bump**: `swap` gained `deadline_height` and a block now clears every swap for a
  pool at one price (§10.7). The domain prefix stayed `sccp/v1` because the
  payload check is strict per transaction type (`ALLOWED`) and no *other* type,
  hash domain or header field changed. The migration note is blunt: a 0.45.0 node
  rejects a 0.46.0 swap (unknown payload key) and a 0.46.0 node rejects a 0.45.0
  swap (missing `deadline_height`), and the two apply different state transitions
  to the same block, so a running network must upgrade every validating node at
  one height or reset. The testnet resets on deploy; a value-bearing network
  would need an activation height before this change, not after it.
- **0.48.0 added `swap_commit` and an optional `swap.salt` without a `sccp/v2`
  bump**, exactly as 0.46.0 added `deadline_height` (§10.7). The new type is
  additive for readers -- a node that does not know it rejects the block -- so the
  migration rule is the 0.46.0 one: every validating node upgrades at one height
  or the network resets, and the testnet stack resets on deploy. A value-bearing
  network needs an activation height before the change, not after it. The record
  is consensus state (`swap_commit:` leaves in `state_root`), which is why a chain
  that never uses the feature keeps byte-identical roots and a chain that does
  stops agreeing with 0.46.0 at the first commitment.
- **0.50.0 made drand a block-validity rule without a `sccp/v2` bump.** The
  header's two attestation keys (`drand_round`, `drand_signature`) enter the
  preimage only when they are present and are absent from every history built by
  a network with `drand_chain = None`, so those keep byte-identical hashes. What
  changes is validity: on mainnet and testnet the block that opens an epoch must
  carry the derived round and a signature the pinned key accepts, which no 0.49.0
  node requires, so the two disagree at the first epoch boundary and a 0.49.0
  node refuses an attested header as an unknown field. The migration rule is the
  0.46.0 one -- every validating node upgrades at one height, or the network
  resets; the testnet resets on deploy. Round derivation reads the chain's
  `genesis_time` (`drand_genesis_time` in `NetworkParams`), so the parameters
  document changed with it: a document that still carries `drand_round_offset`
  does not load.
- **Finality was added as an optional header field without a `sccp/v2` bump.**
  `BlockHeader.finality` is absent from every header that does not carry
  attestations, and `header_payload` omits the key when the set is absent, so
  every existing block hash and genesis hash is unchanged. A 0.51 node
  rejects a header that carries the field as an unknown key, exactly as it would
  reject any new field; a node that knows finality still validates every header
  without it. A value-bearing network should still activate the rule at a known
  height, because a finalised checkpoint refuses reorgs that older nodes would
  accept.
- The **one-scheme** rule is not a versioned option. These must stay true, and
  each has a test or a grep invariant behind it:
  - `SCHEMES`, `SCHEME_ED25519`, `SigningKey`, `ADDRESS_PQ` and
    `encode_hybrid_address` do not exist;
  - there is exactly one `ADDRESS_VERSION` (value `1`) and one keyfile version
    (`2`, scheme `ed25519-mldsa65`);
  - a transaction signature is always 6748 hex characters, and
    `sccp wallet new --scheme …` exits 2 because the option is gone;
  - `node run`, `miner run`, the relay and `devnet up` refuse to start when
    `pq_available()` is false.
- Golden vectors for the game hash and opening hash live in
  `tests/fixtures/chess_vectors.json`; the crypto/address vectors live in
  `tests/fixtures/crypto_vectors.json` and the web vectors in
  `src/web/src/lib/vectors.json` (generated by `scripts/make_web_vectors.py`).
  Changing them is a deliberate consensus change, never a test fix. Hybrid
  signature *bytes* are hedged (randomized), so the web vectors pin payloads,
  commitments and the deterministic Ed25519-half signatures, and verify the
  hybrid blobs rather than comparing them.
- Genesis documents are generated by `scripts/make_genesis.py` and pinned in
  `NetworkParams`; regenerate both together.
- The gossip envelope fields, the signed payload and the documented HTTP paths
  and response fields are part of this document: adding a field is a compatible
  change only if clients ignore unknown fields, and anything else needs a
  protocol version bump.

